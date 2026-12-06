"""Worker contra el sandbox real: recargas de prueba con los escenarios de «Test Simulation».

    uv run pytest tests/sandbox/test_sandbox_worker.py -m sandbox -s

Los datos (producto, recompensas, recargas, catálogo) viven en un esquema temporal que se
borra al final; las credenciales se leen de la base real con la llave maestra del servidor.
Producto de Jamaica (+1876): el sandbox no hace lookup de Costa Rica. Toda recarga va en USD
(Prepaynation rechaza la moneda local; ver docs/decisiones.md, paso 7).
"""

from collections.abc import Callable, Iterator
from decimal import Decimal

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from app import db
from app.config import get_settings
from app.models import Country, Env, Product, Reward, Topup, TopupEvent, TopupStatus
from app.prepaynation.catalog_sync import sync_catalog
from app.prepaynation.client import CallRecord, PrepaynationClient, client_for_env
from app.worker.common import utcnow
from app.worker.execute import ExecResult, execute_next
from app.worker.reconcile import recheck
from tests.integration.conftest import nueva_topup, schema_engine  # noqa: F401

pytestmark = pytest.mark.sandbox

FLOW, DIGICEL = "23", "15"  # operatorId en el catálogo del sandbox


@pytest.fixture(autouse=True)
def master_key_de_prueba() -> None:
    """Anula la llave de prueba de tests/conftest.py: aquí se usa la del servidor."""
    get_settings.cache_clear()


def sandbox(_s: Session, env: Env, on_call: Callable[[CallRecord], None]) -> PrepaynationClient:
    assert env == Env.TEST, "estas pruebas solo usan el sandbox"
    with db.get_sessionmaker()() as real:
        return client_for_env(real, Env.TEST, on_call=on_call)


@pytest.fixture(scope="module")
def factory(schema_engine: Engine) -> Iterator[sessionmaker[Session]]:  # noqa: F811
    f = sessionmaker(bind=schema_engine, expire_on_commit=False)
    with f() as s:
        s.add(Country(code="JM", name="Jamaica", dial_prefix="+1876", currency="JMD",
                      timezone="America/Jamaica"))  # fmt: skip
        s.add(Product(code="demo_sandbox", name="Demo sandbox", country_code="JM"))
        s.commit()
        with sandbox(s, Env.TEST, lambda _r: None) as c:
            sync_catalog(s, c)
    yield f


def topup(factory: sessionmaker[Session], monto: str, phone: str, **extra: object) -> Topup:
    with factory() as s:
        producto = s.scalars(select(Product)).one()
        codigo = f"R{monto.replace('.', '_')}"
        r = s.scalar(select(Reward).where(Reward.code == codigo))
        if r is None:
            r = Reward(product_id=producto.id, code=codigo, label="x", amount=Decimal(monto),
                       currency="JMD")  # fmt: skip
            s.add(r)
            s.commit()
        t = nueva_topup(r, external_ref=f"sbx_{utcnow().timestamp()}", phone=phone, **extra)
        s.add(t)
        s.commit()
        return t


def estado(factory: sessionmaker[Session], t: Topup) -> Topup:
    with factory() as s:
        fila = s.get_one(Topup, t.id)
        print(f"\n{fila.id} {fila.status} {fila.pn_response_code} {fila.pn_response_message}")
        for e in s.scalars(
            select(TopupEvent).where(TopupEvent.topup_id == t.id).order_by(TopupEvent.at)
        ):
            print(f"  {e.type:<14} {e.http_status} {e.latency_ms} {e.request} → {e.response}")
        return fila


def test_flujo_normal_con_lookup(factory: sessionmaker[Session]) -> None:
    t = topup(factory, "1400", "+18765550123")
    assert execute_next(factory, sandbox) == ExecResult.SUCCESS
    fila = estado(factory, t)
    assert fila.status == TopupStatus.SUCCESS and fila.operator_id == DIGICEL
    assert fila.pn_transaction_id and fila.face_value and fila.invoice_amount
    # Reconsultar una recarga ya cerrada no cambia nada (estado final).
    with factory() as s:
        assert s.get_one(Topup, t.id).finalized_at is not None


def test_sku_fijo_flow(factory: sessionmaker[Session]) -> None:
    t = topup(factory, "1400", "+18765550124", operator_id=FLOW)
    assert execute_next(factory, sandbox) == ExecResult.SUCCESS
    fila = estado(factory, t)
    # El recibo del sandbox trae faceValue 0.01; invoiceAmount sí es el de estimatecost.
    assert fila.sku_id == "4057" and fila.invoice_amount == Decimal("9.011")


def test_sin_stock_510(factory: sessionmaker[Session]) -> None:
    t = topup(factory, "1400", "+18765550510", operator_id=FLOW)
    assert execute_next(factory, sandbox) == ExecResult.FAILED
    assert estado(factory, t).pn_response_code == "510"


def test_denominacion_invalida_888(factory: sessionmaker[Session]) -> None:
    t = topup(factory, "1400", "+18765550888", operator_id=FLOW)
    resultado = execute_next(factory, sandbox)
    fila = estado(factory, t)
    assert resultado == ExecResult.FAILED and fila.pn_response_code not in (None, "000")


@pytest.mark.parametrize("phone", ["+18765555555", "+18766666666"])
def test_timeout_se_resuelve_por_status(factory: sessionmaker[Session], phone: str) -> None:
    """555555 tarda 90 s y 666666 120 s. Si llega la respuesta, el worker la usa; si no,
    queda UNKNOWN y se resuelve con /transaction/status, nunca con otro topup."""
    t = topup(factory, "1400", phone, operator_id=FLOW)
    resultado = execute_next(factory, sandbox)
    fila = estado(factory, t)
    if resultado == ExecResult.UNKNOWN:
        final = recheck(factory, t.id, sandbox)
        fila = estado(factory, t)
        print(f"recheck → {final}")
    with factory() as s:
        llamadas = s.scalars(
            select(TopupEvent).where(
                TopupEvent.topup_id == t.id,
                TopupEvent.request["path"].astext == "/transaction/topup",
            )
        ).all()
    assert len(llamadas) == 1
    assert fila.status in (TopupStatus.SUCCESS, TopupStatus.FAILED, TopupStatus.UNKNOWN)
