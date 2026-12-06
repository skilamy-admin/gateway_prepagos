"""Worker de ejecución y reconciliación contra un Prepaynation simulado.

La regla que se prueba en todos los casos: una recarga que llegó a SUBMITTED nunca vuelve a
llamar a topup.
"""

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    Env,
    OperatorSource,
    Product,
    ProductStatus,
    Reward,
    Setting,
    Topup,
    TopupEvent,
    TopupStatus,
)
from app.prepaynation.catalog_sync import sync_catalog
from app.prepaynation.client import CallRecord, PrepaynationClient
from app.worker.common import utcnow
from app.worker.execute import (
    GW_AMOUNT,
    GW_NO_SKU,
    GW_RETRIES,
    MAX_PREPARE_ATTEMPTS,
    ExecResult,
    execute_next,
)
from app.worker.main import Worker
from app.worker.reconcile import RecheckNotAllowedError, recheck, reconcile_due
from tests.fakes.prepaynation import FakePrepaynation
from tests.integration.conftest import nueva_topup

type Factory = Callable[[Session, Env, Callable[[CallRecord], None]], PrepaynationClient]

FLOW, DIGICEL = "2", "1"  # operatorId en el catálogo simulado


@pytest.fixture
def pn() -> FakePrepaynation:
    return FakePrepaynation()


@pytest.fixture
def clientes(pn: FakePrepaynation) -> Factory:
    def crear(_s: Session, env: Env, on_call: Callable[[CallRecord], None]) -> PrepaynationClient:
        return PrepaynationClient(
            env, "u", "p", on_call=on_call, transport=httpx.MockTransport(pn.handler)
        )

    return crear


@pytest.fixture
def catalogo(session: Session, pn: FakePrepaynation) -> None:
    with PrepaynationClient(Env.TEST, "u", "p", transport=httpx.MockTransport(pn.handler)) as c:
        sync_catalog(session, c)


def recompensa(session: Session, reward: Reward, monto: str) -> Reward:
    r = Reward(product_id=reward.product_id, code=f"R{monto.replace('.', '_')}", label="x",
               amount=Decimal(monto), currency="JMD")  # fmt: skip
    session.add(r)
    session.commit()
    return r


def crear(session: Session, reward: Reward, monto: str, **extra: Any) -> Topup:
    r = recompensa(session, reward, monto)
    t = nueva_topup(r, external_ref=f"ref_{monto}_{len(extra)}", **extra)
    session.add(t)
    session.commit()
    return t


def recargar(session: Session, t: Topup) -> Topup:
    session.expire_all()
    return session.get_one(Topup, t.id)


def tipos(session: Session, t: Topup) -> list[str]:
    return list(
        session.scalars(
            select(TopupEvent.type)
            .where(TopupEvent.topup_id == t.id)
            .order_by(TopupEvent.at, TopupEvent.id)
        )
    )


def vencer(session: Session, t: Topup, minutos: int = 0) -> None:
    """Simula el paso del tiempo: la próxima consulta (y el envío) quedan en el pasado."""
    hace = utcnow() - timedelta(minutes=minutos, seconds=1)
    session.execute(update(Topup).where(Topup.id == t.id).values(next_check_at=hace))
    session.commit()


def adelantar(monkeypatch: pytest.MonkeyPatch, cuanto: timedelta) -> None:
    """Adelanta el reloj de la reconciliación (submitted_at no se puede cambiar: trigger)."""
    import app.worker.reconcile as reconcile

    real = reconcile.utcnow
    monkeypatch.setattr(reconcile, "utcnow", lambda: real() + cuanto)


# --- Ejecución ------------------------------------------------------------------------------


def test_sku_fijo_exacto_success(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    t = crear(session, reward, "1599.20", operator_id=FLOW, operator_source=OperatorSource.USER)
    assert execute_next(session_factory, clientes) == ExecResult.SUCCESS

    t = recargar(session, t)
    assert t.status == TopupStatus.SUCCESS and t.pn_response_code == "000"
    assert t.sku_id == "4057" and t.pn_transaction_id is not None
    assert (t.face_value, t.invoice_amount) == (Decimal("10.0000"), Decimal("9.0000"))
    assert t.finalized_at is not None and t.submitted_at is not None
    # Siempre en USD (la moneda del face value): Prepaynation rechaza la moneda local.
    assert pn.topups == [{
        "skuId": 4057, "amount": 10.0, "mobile": "18765550123",
        "correlationId": t.correlation_id, "transactionCurrencyCode": "USD",
    }]  # fmt: skip
    assert tipos(session, t) == ["pn_call", "submitted", "pn_call", "success"]


def test_sku_de_rango_redondea_hacia_arriba(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    t = crear(session, reward, "1000", operator_id=DIGICEL)
    assert execute_next(session_factory, clientes) == ExecResult.SUCCESS
    # 1000 / 159.73 = 6.2605… → 6.27 USD, que entrega 1001.51 JMD (nunca menos de 1000).
    assert pn.topups[0]["amount"] == 6.27 and pn.topups[0]["skuId"] == 193
    assert recargar(session, t).sku_id == "193"


def test_tasa_distinta_a_la_del_catalogo_se_recalcula(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.rates[193] = 150.0  # Prepaynation paga menos que la tasa del catálogo
    crear(session, reward, "1000", operator_id=DIGICEL)
    assert execute_next(session_factory, clientes) == ExecResult.SUCCESS
    assert [e["amount"] for e in pn.estimates] == [6.27, 6.67]  # 6.27 x 150 = 940.5 < 1000
    assert pn.topups[0]["amount"] == 6.67


def test_sin_sku_que_entregue_el_monto_falla_sin_llamar_a_topup(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    t = crear(session, reward, "1000", operator_id=FLOW)  # Flow solo tiene fijos
    assert execute_next(session_factory, clientes) == ExecResult.FAILED
    t = recargar(session, t)
    assert t.status == TopupStatus.FAILED and t.pn_response_code == GW_NO_SKU
    assert t.submitted_at is None and pn.topups == []


def test_fuera_de_tolerancia_falla_sin_llamar_a_topup(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.rates[4057] = 165.0  # 10 USD entregarían 1650 JMD: más de +1 % sobre 1599.20
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    assert execute_next(session_factory, clientes) == ExecResult.FAILED
    assert recargar(session, t).pn_response_code == GW_AMOUNT
    assert pn.topups == []


def test_operador_por_lookup(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    t = crear(session, reward, "1599.20")
    assert execute_next(session_factory, clientes) == ExecResult.SUCCESS
    t = recargar(session, t)
    assert (t.operator_id, t.operator_source) == (FLOW, OperatorSource.LOOKUP)


def test_lookup_con_numero_invalido_falla(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.lookup_response = {"responseCode": "501", "responseMessage": "Invalid mobile number"}
    t = crear(session, reward, "1599.20")
    assert execute_next(session_factory, clientes) == ExecResult.FAILED
    assert recargar(session, t).pn_response_code == "501" and pn.topups == []


def test_codigo_de_error_de_topup_es_failed(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = "510"
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    assert execute_next(session_factory, clientes) == ExecResult.FAILED
    t = recargar(session, t)
    assert (t.status, t.pn_response_code) == (TopupStatus.FAILED, "510")
    assert t.submitted_at is not None


@pytest.mark.parametrize("modo", ["timeout", "852", "500"])
def test_respuesta_ambigua_es_unknown(
    modo: str, session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = modo
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    antes = utcnow()
    assert execute_next(session_factory, clientes) == ExecResult.UNKNOWN
    t = recargar(session, t)
    assert t.status == TopupStatus.UNKNOWN and t.next_check_at is not None
    assert timedelta(seconds=29) < t.next_check_at - antes < timedelta(seconds=40)


def test_estimatecost_caido_difiere_y_luego_falla(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.estimate_status = 503
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    assert execute_next(session_factory, clientes) == ExecResult.DEFERRED
    t = recargar(session, t)
    assert t.status == TopupStatus.PENDING and t.attempts == 1
    # Mientras no venza la espera, no se toma.
    assert execute_next(session_factory, clientes) == ExecResult.IDLE
    for _ in range(MAX_PREPARE_ATTEMPTS - 1):
        vencer(session, t)
        execute_next(session_factory, clientes)
    t = recargar(session, t)
    assert (t.status, t.pn_response_code) == (TopupStatus.FAILED, GW_RETRIES)
    assert pn.topups == []


def test_sin_credenciales_difiere(
    session: Session, session_factory: sessionmaker[Session], reward: Reward, catalogo: None
) -> None:
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    # Cliente real: no hay credenciales cargadas en la tabla settings.
    assert execute_next(session_factory) == ExecResult.DEFERRED
    assert recargar(session, t).status == TopupStatus.PENDING


def test_producto_suspendido_o_live_sin_permiso_no_se_ejecuta(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    crear(session, reward, "1599.20", operator_id=FLOW, env=Env.LIVE)  # producto en test
    assert execute_next(session_factory, clientes) == ExecResult.IDLE
    producto = session.get_one(Product, reward.product_id)
    producto.status = ProductStatus.SUSPENDED
    session.commit()
    crear(session, reward, "2", operator_id=FLOW)
    assert execute_next(session_factory, clientes) == ExecResult.IDLE
    assert pn.topups == [] and pn.estimates == []


def test_respuesta_tardia_no_pisa_la_reconciliacion(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    t = crear(session, reward, "1599.20", operator_id=FLOW)

    def reconciliada_mientras_tanto(_body: dict[str, Any]) -> None:
        with session_factory() as otra:
            fila = otra.get_one(Topup, t.id)
            fila.status = TopupStatus.UNKNOWN
            otra.commit()

    pn.on_topup = reconciliada_mientras_tanto
    assert execute_next(session_factory, clientes) == ExecResult.LATE
    t = recargar(session, t)
    assert t.status == TopupStatus.UNKNOWN and tipos(session, t)[-1] == "late_response"


# --- Reconciliación -------------------------------------------------------------------------


def test_timeout_se_resuelve_por_status_sin_reenviar(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = "timeout"
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    execute_next(session_factory, clientes)
    assert reconcile_due(session_factory, clientes) == 0  # aún no vence la espera de 30 s
    vencer(session, t)
    assert reconcile_due(session_factory, clientes) == 1
    t = recargar(session, t)
    assert t.status == TopupStatus.SUCCESS and t.attempts == 1
    assert t.pn_transaction_id is not None and t.invoice_amount == Decimal("9.0000")
    assert len(pn.topups) == 1 and pn.status_checks == [t.correlation_id]


def test_852_sigue_unknown_con_espera_creciente(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = "852"
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    execute_next(session_factory, clientes)
    esperas = []
    for _ in range(5):
        vencer(session, t)
        antes = utcnow()
        reconcile_due(session_factory, clientes)
        t = recargar(session, t)
        assert t.status == TopupStatus.UNKNOWN and t.next_check_at is not None
        esperas.append(round((t.next_check_at - antes).total_seconds() / 60, 1))
    assert esperas == [1.0, 2.0, 5.0, 15.0, 15.0]
    assert len(pn.topups) == 1


def test_043_respeta_el_margen_antes_de_fallar(
    monkeypatch: pytest.MonkeyPatch,
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = "lost"  # Prepaynation nunca la recibió
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    execute_next(session_factory, clientes)
    vencer(session, t)
    reconcile_due(session_factory, clientes)
    assert recargar(session, t).status == TopupStatus.UNKNOWN  # 043 recién enviada
    adelantar(monkeypatch, timedelta(minutes=11))
    reconcile_due(session_factory, clientes)
    t = recargar(session, t)
    assert (t.status, t.pn_response_code) == (TopupStatus.FAILED, "043")
    assert len(pn.topups) == 1


def test_worker_caido_despues_de_submitted(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    session_factory: sessionmaker[Session],
    reward: Reward,
    catalogo: None,
    clientes: Factory,
    pn: FakePrepaynation,
) -> None:
    """Fila en SUBMITTED sin respuesta registrada: se resuelve por status, nunca con topup."""
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    session.execute(
        update(Topup)
        .where(Topup.id == t.id)
        .values(status=TopupStatus.SUBMITTED, submitted_at=utcnow(), sku_id="4057")
    )
    session.commit()
    recibo = FakePrepaynation.receipt(
        {"correlationId": t.correlation_id, "amount": 10.0, "skuId": 4057}
    )
    pn.status[t.correlation_id] = {"responseCode": "000", "payLoad": recibo}
    # Con menos de 3 minutos, el worker puede estar esperando la respuesta: no se toca.
    assert reconcile_due(session_factory, clientes) == 0
    with pytest.raises(RecheckNotAllowedError, match="menos de 3 minutos"):
        recheck(session_factory, t.id, clientes)
    adelantar(monkeypatch, timedelta(minutes=4))
    assert execute_next(session_factory, clientes) == ExecResult.IDLE  # no es PENDING
    assert reconcile_due(session_factory, clientes) == 1
    assert recargar(session, t).status == TopupStatus.SUCCESS
    assert pn.topups == []


def test_recheck_manual(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = "timeout"
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    execute_next(session_factory, clientes)
    # No espera los 30 s: consulta ya.
    assert recheck(session_factory, t.id, clientes) == TopupStatus.SUCCESS
    with pytest.raises(RecheckNotAllowedError, match="SUCCESS"):
        recheck(session_factory, t.id, clientes)
    with pytest.raises(RecheckNotAllowedError, match="No existe"):
        recheck(session_factory, "tp_nada", clientes)
    assert "recheck" in tipos(session, t) and len(pn.topups) == 1


def test_status_con_error_de_consulta_no_falla_la_recarga(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    catalogo: None, clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    pn.topup_mode = "timeout"
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    execute_next(session_factory, clientes)
    pn.status[t.correlation_id] = {"title": "Unauthorized", "status": 401}
    vencer(session, t)
    reconcile_due(session_factory, clientes)
    t = recargar(session, t)
    assert t.status == TopupStatus.UNKNOWN and t.attempts == 1


# --- Bucle del worker -----------------------------------------------------------------------


def test_tick_sincroniza_catalogo_y_ejecuta(
    session: Session, session_factory: sessionmaker[Session], reward: Reward,
    clientes: Factory, pn: FakePrepaynation,
) -> None:  # fmt: skip
    session.add(Setting(env=Env.TEST, pn_user_id="u", pn_password_enc=b"x"))
    session.commit()
    t = crear(session, reward, "1599.20", operator_id=FLOW)
    w = Worker(session_factory, clientes)
    assert w.tick() is True  # sincroniza el catálogo y ejecuta la recarga
    assert recargar(session, t).status == TopupStatus.SUCCESS
    assert w.next_catalog > utcnow() + timedelta(hours=23)
    assert w.tick() is False  # nada más que hacer
