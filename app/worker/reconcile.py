"""Reconciliación: resuelve UNKNOWN y SUBMITTED viejos con /transaction/status/{correlationId}.

- Revisa las UNKNOWN cuya próxima consulta ya venció y las SUBMITTED con más de 3 minutos
  (un worker que se cayó a mitad de la llamada).
- 000 → SUCCESS. 852 → sigue UNKNOWN. Otro código con HTTP 200 → FAILED.
- 043 («no existe la transacción») → FAILED solo si pasaron NOT_FOUND_GRACE desde el envío;
  antes, sigue UNKNOWN (Prepaynation pudo no haberla registrado todavía).
- Error de red, HTTP 5xx o 4xx sin código (p. ej. 401): el problema es la consulta, no la
  recarga → sigue UNKNOWN.
- Espera creciente entre consultas: 30 s, 1 min, 2 min, 5 min y luego cada 15 min.
- Nunca llama a topup.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Topup, TopupStatus
from app.prepaynation.client import (
    MissingCredentialsError,
    PnPayloadError,
    PnResponse,
    PnTransportError,
)
from app.prepaynation.events import persist_calls
from app.prepaynation.models import OrderReceipt
from app.worker.common import (
    ClientFactory,
    add_event,
    default_client_factory,
    mark_failed,
    mark_success,
    mark_unknown,
    resumen,
    utcnow,
)

logger = logging.getLogger(__name__)

SUBMITTED_STALE: Final = timedelta(minutes=3)
NOT_FOUND: Final = "043"
NOT_FOUND_GRACE: Final = timedelta(minutes=10)
BATCH: Final = 20


class RecheckNotAllowedError(Exception):
    pass


def _pendientes(now: datetime) -> Any:
    return or_(
        and_(Topup.status == TopupStatus.UNKNOWN, Topup.next_check_at <= now),
        and_(Topup.status == TopupStatus.SUBMITTED, Topup.submitted_at <= now - SUBMITTED_STALE),
    )


def check_one(
    factory: sessionmaker[Session], s: Session, t: Topup, client_factory: ClientFactory
) -> TopupStatus:
    """Consulta el estado de una recarga SUBMITTED/UNKNOWN (bloqueada en `s`) y lo aplica."""
    if t.status not in (TopupStatus.SUBMITTED, TopupStatus.UNKNOWN):
        raise RecheckNotAllowedError(f"{t.id} está en {t.status}: no hay nada que consultar")
    r: PnResponse[OrderReceipt] | None = None
    fallo: dict[str, Any] | None = None
    try:
        with client_factory(s, t.env, persist_calls(factory, t.env, topup_id=t.id)) as client:
            r = client.transaction_status(t.correlation_id)
    except (PnTransportError, PnPayloadError, MissingCredentialsError) as e:
        fallo = {"error": str(e)}

    ahora = utcnow()
    t.attempts += 1
    if r is not None and r.ok:
        mark_success(s, t, r, ahora)
    elif r is not None and r.http_status == 200 and r.response_code not in (None, "852"):
        enviado = t.submitted_at or ahora
        if r.response_code == NOT_FOUND and ahora - enviado < NOT_FOUND_GRACE:
            mark_unknown(s, t, ahora, {"source": "status", **resumen(r), "grace": True})
        else:
            mark_failed(s, t, r.response_code, r.response_message, ahora, resumen(r))
    else:
        motivo = resumen(r) if r is not None else (fallo or {})
        mark_unknown(s, t, ahora, {"source": "status", **motivo})
    s.commit()
    logger.info("%s: /transaction/status → %s", t.id, t.status)
    return t.status


def reconcile_due(
    factory: sessionmaker[Session],
    client_factory: ClientFactory = default_client_factory,
    limit: int = BATCH,
) -> int:
    """Revisa hasta `limit` recargas pendientes de consulta. Devuelve cuántas revisó."""
    revisadas = 0
    while revisadas < limit:
        with factory() as s:
            t = s.scalar(
                select(Topup)
                .where(_pendientes(utcnow()))
                .order_by(Topup.next_check_at.asc().nulls_first(), Topup.submitted_at)
                .limit(1)
                .with_for_update(skip_locked=True, key_share=True)
            )
            if t is None:
                return revisadas
            check_one(factory, s, t, client_factory)
            revisadas += 1
    return revisadas


def recheck(
    factory: sessionmaker[Session],
    topup_id: str,
    client_factory: ClientFactory = default_client_factory,
) -> TopupStatus:
    """Consulta ya una recarga (gateway topup recheck), sin esperar su próxima consulta.

    Una SUBMITTED de menos de 3 minutos puede estar esperando la respuesta del worker: no se
    toca, para no adelantarse a esa respuesta.
    """
    with factory() as s:
        t = s.scalar(select(Topup).where(Topup.id == topup_id).with_for_update(key_share=True))
        if t is None:
            raise RecheckNotAllowedError(f"No existe la recarga {topup_id}")
        if t.status == TopupStatus.PENDING:
            raise RecheckNotAllowedError(f"{t.id} sigue en PENDING: aún no se envió")
        if (
            t.status == TopupStatus.SUBMITTED
            and t.submitted_at is not None
            and utcnow() - t.submitted_at < SUBMITTED_STALE
        ):
            raise RecheckNotAllowedError(
                f"{t.id} se envió hace menos de 3 minutos; el worker puede estar esperando "
                "la respuesta. Reintente más tarde."
            )
        add_event(s, t, "recheck", {"by": "cli"})
        return check_one(factory, s, t, client_factory)
