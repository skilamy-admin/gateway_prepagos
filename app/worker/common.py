"""Piezas compartidas por la ejecución y la reconciliación: transiciones y eventos.

Las transiciones válidas las impone también el trigger topups_guard de la base:
PENDING → SUBMITTED | FAILED, SUBMITTED → SUCCESS | FAILED | UNKNOWN, UNKNOWN → SUCCESS | FAILED.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy.orm import Session

from app.models import Env, Topup, TopupEvent, TopupStatus
from app.prepaynation.client import CallRecord, PnResponse, PrepaynationClient, client_for_env
from app.prepaynation.models import OrderReceipt

type ClientFactory = Callable[[Session, Env, Callable[[CallRecord], None]], PrepaynationClient]

# Espera entre consultas a /transaction/status según cuántas se hicieron (brief, punto 5).
STATUS_BACKOFF: Final = (
    timedelta(seconds=30),
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=5),
    timedelta(minutes=15),
)


def default_client_factory(
    session: Session, env: Env, on_call: Callable[[CallRecord], None]
) -> PrepaynationClient:
    return client_for_env(session, env, on_call=on_call)


def utcnow() -> datetime:
    return datetime.now(UTC)


def next_status_check(attempts: int, now: datetime) -> datetime:
    return now + STATUS_BACKOFF[min(attempts, len(STATUS_BACKOFF) - 1)]


def add_event(
    s: Session,
    t: Topup,
    type_: str,
    response: dict[str, Any] | None = None,
    request: dict[str, Any] | None = None,
) -> None:
    # Hora real, no now() de PostgreSQL: now() es el inicio de la transacción, que en el
    # worker empieza antes de las llamadas a Prepaynation y desordenaría la línea de tiempo.
    s.add(
        TopupEvent(
            topup_id=t.id, env=t.env, at=utcnow(), type=type_, request=request, response=response
        )
    )


def resumen(r: PnResponse[Any]) -> dict[str, Any]:
    """Lo esencial de una respuesta para el evento de la transición (la completa va en pn_call)."""
    return {
        "http_status": r.http_status,
        "responseCode": r.response_code,
        "responseMessage": r.response_message,
    }


def ambiguous(r: PnResponse[Any]) -> bool:
    """Respuesta que no dice si la operación se hizo: 852, HTTP 5xx o HTTP 200 sin código."""
    return (
        r.in_progress or r.http_status >= 500 or (r.response_code is None and r.http_status == 200)
    )


def mark_success(s: Session, t: Topup, r: PnResponse[OrderReceipt], now: datetime) -> None:
    recibo = r.payload
    t.status = TopupStatus.SUCCESS
    t.pn_response_code = r.response_code
    t.pn_response_message = r.response_message
    if recibo is not None:
        t.pn_transaction_id = None if recibo.transactionId is None else str(recibo.transactionId)
        t.face_value = recibo.faceValue
        t.invoice_amount = recibo.invoiceAmount
        t.fee = recibo.fee
        t.discount = recibo.discount
    t.finalized_at = now
    t.next_check_at = None
    add_event(s, t, "success", resumen(r))


def mark_failed(
    s: Session, t: Topup, code: str | None, message: str | None, now: datetime,
    detail: dict[str, Any] | None = None,
) -> None:  # fmt: skip
    t.status = TopupStatus.FAILED
    t.pn_response_code = None if code is None else code[:10]
    t.pn_response_message = message
    t.finalized_at = now
    t.next_check_at = None
    add_event(s, t, "failed", {"code": code, "message": message, **(detail or {})})


def mark_unknown(
    s: Session, t: Topup, now: datetime, motivo: dict[str, Any], code: str | None = None
) -> None:
    """SUBMITTED → UNKNOWN, o UNKNOWN que sigue sin resolverse: programa la próxima consulta."""
    t.status = TopupStatus.UNKNOWN
    if code is not None:
        t.pn_response_code = code[:10]
    t.next_check_at = next_status_check(t.attempts, now)
    add_event(s, t, "unknown", {**motivo, "next_check_at": t.next_check_at.isoformat()})
