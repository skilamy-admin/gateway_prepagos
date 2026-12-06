from collections.abc import Iterator

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from app import db
from app.cli import app
from app.models import ApiKey, AuditLog, Env, Product, ProductStatus, Reward, Setting
from app.security import decrypt_secret, hash_api_key

runner = CliRunner()


@pytest.fixture(autouse=True)
def cli_en_esquema_de_prueba(
    monkeypatch: pytest.MonkeyPatch, session_factory: sessionmaker[Session]
) -> Iterator[None]:
    monkeypatch.setattr(db, "get_sessionmaker", lambda: session_factory)
    yield


def gw(*args: str, input: str | None = None, ok: bool = True) -> str:
    r = runner.invoke(app, list(args), input=input)
    assert (r.exit_code == 0) == ok, r.output
    return r.output


@pytest.fixture
def jamaica() -> None:
    gw("country", "add", "JM", "--name", "Jamaica", "--dial-prefix", "+1876", "--currency", "JMD",
       "--timezone", "America/Jamaica")  # fmt: skip


@pytest.fixture
def producto(jamaica: None) -> str:
    gw("product", "add", "demo", "--name", "Demo Jamaica", "--country", "JM")
    return "demo"


def test_country_add_valida_prefijo() -> None:
    gw("country", "add", "CR", "--name", "Costa Rica", "--dial-prefix", "+1876",
       "--currency", "CRC", ok=False)  # fmt: skip
    gw("country", "add", "XX", "--name", "X", "--dial-prefix", "+1", "--currency", "XXX", ok=False)
    gw("country", "add", "CR", "--name", "Costa Rica", "--dial-prefix", "+506", "--currency", "CRC")
    assert "CR" in gw("country", "list")


def test_country_duplicado(jamaica: None) -> None:
    out = gw("country", "add", "JM", "--name", "J", "--dial-prefix", "+1876", "--currency", "JMD",
             "--timezone", "America/Jamaica",
             ok=False)  # fmt: skip
    assert "ya existe" in out


def test_product_empieza_en_test(producto: str, session: Session) -> None:
    p = session.scalar(select(Product).where(Product.code == producto))
    assert p is not None and p.status == ProductStatus.TEST
    assert "demo" in gw("product", "list")


def test_product_pais_inexistente() -> None:
    gw("product", "add", "x", "--name", "X", "--country", "CR", ok=False)


def test_paso_a_live_pide_confirmacion(producto: str, session: Session) -> None:
    gw("product", "set-status", producto, "live", input="n\n", ok=False)
    assert session.scalar(select(Product.status)) == ProductStatus.TEST
    gw("product", "set-status", producto, "live", input="y\n")
    gw("product", "set-status", producto, "suspended")
    assert session.scalar(select(Product.status)) == ProductStatus.SUSPENDED


def test_key_create_muestra_la_llave_una_vez_y_guarda_solo_hash(
    producto: str, session: Session
) -> None:
    out = gw("key", "create", "--product", producto, "--env", "test")
    llave = next(p for p in out.split() if p.startswith("sk_test_"))
    k = session.scalars(select(ApiKey)).one()
    assert k.key_hash == hash_api_key(llave)
    assert k.prefix == llave[:12]
    assert llave not in gw("key", "list", "--product", producto)
    # La llave no queda en la auditoría.
    for fila in session.scalars(select(AuditLog)):
        assert llave not in str(fila.details)


def test_key_live_en_producto_test_avisa(producto: str) -> None:
    assert "product_suspended" in gw("key", "create", "--product", producto, "--env", "live")


def test_key_revoke(producto: str, session: Session) -> None:
    gw("key", "create", "--product", producto, "--env", "test")
    key_id = str(session.scalars(select(ApiKey.id)).one())
    gw("key", "revoke", key_id, "--yes")
    assert session.scalars(select(ApiKey)).one().revoked_at is not None
    assert "REVOCADA" in gw("key", "list", "--product", producto)


def test_reward_add_usa_moneda_del_pais(producto: str, session: Session) -> None:
    gw("reward", "add", "--product", producto, "--code", "CURSO_FINALIZADO",
       "--label", "Curso finalizado", "--amount", "1600")  # fmt: skip
    r = session.scalars(select(Reward)).one()
    assert (r.amount, r.currency, r.active) == (1600, "JMD", True)


@pytest.mark.parametrize(
    ("codigo", "monto"),
    [
        ("minusculas", "100"),
        ("OK", "0"),
        ("OK", "-5"),
        ("OK", "1.234"),
        ("OK", "abc"),
        ("OK", "NaN"),
    ],
)
def test_reward_add_invalida(producto: str, codigo: str, monto: str) -> None:
    gw("reward", "add", "--product", producto, "--code", codigo, "--label", "x",
       "--amount", monto, ok=False)  # fmt: skip


def test_reward_duplicada_y_disable(producto: str, session: Session) -> None:
    args = ["reward", "add", "--product", producto, "--code", "A", "--label", "a", "--amount", "5"]
    gw(*args)
    gw(*args, ok=False)
    gw("reward", "disable", "--product", producto, "--code", "A")
    assert session.scalars(select(Reward.active)).one() is False
    assert "A" not in gw("reward", "list", "--product", producto).split()
    assert "A" in gw("reward", "list", "--product", producto, "--all").split()


def test_credentials_set_cifra_el_password(session: Session) -> None:
    out = gw("credentials", "set", "--env", "sandbox", input="usuario1\nS3creta!\nS3creta!\n")
    assert "S3creta!" not in out
    fila = session.get_one(Setting, Env.TEST)
    assert fila.pn_user_id == "usuario1"
    assert fila.pn_password_enc is not None
    assert b"S3creta!" not in fila.pn_password_enc
    assert decrypt_secret(fila.pn_password_enc) == "S3creta!"
    show = gw("credentials", "show")
    assert "usuario1" in show and "cargado" in show and "S3creta!" not in show
    for a in session.scalars(select(AuditLog)):
        assert "S3creta!" not in str(a.details)


def test_credentials_production_pide_confirmacion(session: Session) -> None:
    gw("credentials", "set", "--env", "production", input="u\nn\n", ok=False)
    assert session.get(Setting, Env.LIVE) is None


def test_auditoria(producto: str, session: Session) -> None:
    acciones = [a.action for a in session.scalars(select(AuditLog).order_by(AuditLog.id))]
    assert acciones == ["country.add", "product.add"]
    assert all(a.actor.startswith("cli:") for a in session.scalars(select(AuditLog)))


# --- Catálogo, saldo y validación de recompensas (paso 5) -------------------------------------


@pytest.fixture
def pn_simulado(monkeypatch: pytest.MonkeyPatch) -> None:
    """La CLI habla con un Prepaynation simulado en lugar del sandbox."""
    import httpx

    import app.cli as cli
    from app.prepaynation import client as pn
    from tests.fakes.prepaynation import catalog_handler

    original = pn.client_for_env

    def falso(session: Session, env: Env, **kw: object) -> pn.PrepaynationClient:
        kw["transport"] = httpx.MockTransport(catalog_handler())
        return original(session, env, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "client_for_env", falso)
    # topup recheck usa el cliente del worker: también al simulado, nunca al sandbox real.
    import app.worker.common as worker_common

    monkeypatch.setattr(worker_common, "client_for_env", falso)
    gw("credentials", "set", "--env", "sandbox", input="u\np\np\n")


def test_catalog_sync_show_y_balance(pn_simulado: None, session: Session) -> None:
    assert "5 SKUs" in gw("catalog", "sync", "--env", "sandbox")
    show = gw("catalog", "show", "--country", "CR")
    assert "Kolbi" in show and "1512-25200 CRC" in show and "3-50 USD" in show
    # El simulado devuelve -1234.56: en cuentas prepagas eso son 1234.56 disponibles.
    assert "disponible (sandbox): 1234.56" in gw("balance", "--env", "sandbox")


def test_catalog_sync_sin_credenciales() -> None:
    assert "Faltan credenciales" in gw("catalog", "sync", "--env", "production", ok=False)


@pytest.fixture
def producto_cr(pn_simulado: None) -> str:
    gw("country", "add", "CR", "--name", "Costa Rica", "--dial-prefix", "+506", "--currency", "CRC")
    gw("product", "add", "bot", "--name", "Bot", "--country", "CR")
    gw("catalog", "sync", "--env", "sandbox")
    return "bot"


def _reward(producto: str, monto: str, *extra: str, ok: bool = True) -> str:
    return gw("reward", "add", "--product", producto, "--code", "R" + monto.replace(".", "_"),
              "--label", "x", "--amount", monto, *extra, ok=ok)  # fmt: skip


def test_reward_valida_contra_catalogo(producto_cr: str, session: Session) -> None:
    out = _reward(producto_cr, "5000")
    assert "✓ Claro" in out and "✓ Kolbi" in out
    assert "Ningún operador" in _reward(producto_cr, "1000", ok=False)
    parcial = _reward(producto_cr, "2000", ok=False)
    assert "Sin SKU para: Claro" in parcial
    _reward(producto_cr, "2000", "--allow-partial")
    assert sorted(r.code for r in session.scalars(select(Reward))) == ["R2000", "R5000"]


def test_product_set_ips_y_rate_limit(producto: str, session: Session) -> None:
    gw("product", "set-ips", producto, "--ip", "203.0.113.10", "--ip", "198.51.100.0/24")
    ips = session.scalars(select(Product.allowed_ips)).one()
    assert [str(r) for r in ips or []] == ["203.0.113.10/32", "198.51.100.0/24"]
    gw("product", "set-ips", producto, "--ip", "999.1.1.1", ok=False)
    gw("product", "set-ips", producto, "--ip", "198.51.100.7/24", ok=False)  # bits de host
    gw("product", "set-ips", producto, ok=False)
    gw("product", "set-rate-limit", producto, "20")
    gw("product", "set-rate-limit", producto, "0", ok=False)
    show = gw("product", "show", producto)
    assert "203.0.113.10/32" in show and "20" in show
    gw("product", "set-ips", producto, "--clear")
    session.expire_all()
    assert session.scalars(select(Product.allowed_ips)).one() is None
    assert "cualquiera" in gw("product", "show", producto)
    acciones = [a.action for a in session.scalars(select(AuditLog))]
    assert acciones.count("product.set_ips") == 2 and "product.set_rate_limit" in acciones


def test_country_zona_horaria(session: Session) -> None:
    # Costa Rica tiene una sola zona: se deduce. Jamaica comparte +1: hay que indicarla.
    assert "America/Costa_Rica" in gw(
        "country", "add", "CR", "--name", "Costa Rica", "--dial-prefix", "+506", "--currency", "CRC"
    )
    gw("country", "add", "JM", "--name", "J", "--dial-prefix", "+1876", "--currency", "JMD",
       ok=False)  # fmt: skip
    gw("country", "add", "JM", "--name", "J", "--dial-prefix", "+1876", "--currency", "JMD",
       "--timezone", "Marte/Olympus", ok=False)  # fmt: skip


def test_product_set_caps_y_phone_limit(producto: str, session: Session) -> None:
    gw("product", "set-caps", producto, "--daily", "50000", "--monthly", "500000")
    gw("product", "set-caps", producto, "--daily", "600000", ok=False)  # diario > mensual
    gw("product", "set-caps", producto, ok=False)
    gw("product", "set-phone-limit", producto, "--max", "1", "--days", "30")
    gw("product", "set-phone-limit", producto, "--max", "0", ok=False)
    session.expire_all()
    p = session.scalars(select(Product)).one()
    assert (p.daily_cap, p.monthly_cap, p.max_per_phone, p.per_phone_window_days) == (
        50000, 500000, 1, 30,
    )  # fmt: skip
    show = gw("product", "show", producto)
    assert "50000" in show and "1 cada 30" in show and "usado" in show
    gw("product", "set-caps", producto, "--clear")
    gw("product", "set-phone-limit", producto, "--clear")
    session.expire_all()
    p = session.scalars(select(Product)).one()
    assert (p.daily_cap, p.monthly_cap, p.max_per_phone) == (None, None, None)


def test_topup_show_y_recheck(pn_simulado: None, session: Session, reward: object) -> None:
    from datetime import UTC, datetime

    from app.models import Reward, Topup, TopupEvent, TopupStatus
    from tests.integration.conftest import nueva_topup

    assert isinstance(reward, Reward)
    t = nueva_topup(reward)
    session.add(t)
    session.commit()
    session.add(TopupEvent(topup_id=t.id, env=t.env, type="pn_call",
                           request={"method": "POST", "path": "/transaction/topup",
                                    "body": {"skuId": 4057}},
                           response={"responseCode": "510", "responseMessage": "Out of stock"},
                           http_status=200, latency_ms=12))  # fmt: skip
    session.commit()
    for ref in (t.id, t.correlation_id, t.external_ref):
        out = gw("topup", "show", ref)
        assert t.id in out and "PENDING" in out
        assert "POST /transaction/topup" in out and "510 Out of stock" in out and "(12 ms)" in out
    assert "No hay recargas" in gw("topup", "show", "nada", ok=False)
    assert "aún no se envió" in gw("topup", "recheck", t.id, ok=False)

    # UNKNOWN: recheck consulta /transaction/status. El simulado de catálogo no conoce esa
    # ruta (404 sin código): la consulta falla y la recarga sigue UNKNOWN, sin reenviar.
    session.execute(
        update(Topup).where(Topup.id == t.id)
        .values(status=TopupStatus.SUBMITTED, submitted_at=datetime.now(UTC), sku_id="4057")
    )  # fmt: skip
    session.execute(update(Topup).where(Topup.id == t.id).values(status=TopupStatus.UNKNOWN))
    session.commit()
    assert f"{t.id}: UNKNOWN" in gw("topup", "recheck", t.id)
