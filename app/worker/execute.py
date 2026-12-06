"""Ejecución: toma una recarga PENDING y la envía a Prepaynation.

1. Toma la fila con SELECT … FOR UPDATE SKIP LOCKED (varias instancias no chocan).
2. Antes de enviar (la fila sigue en PENDING y bloqueada): resuelve el operador (campo del
   producto o /lookup/mobile), elige el SKU, convierte el monto a USD y lo confirma con
   /transaction/estimatecost (app/domain/pricing.py).
3. Pasa a SUBMITTED y hace commit ANTES de llamar a topup.
4. 000 → SUCCESS. Otro código con HTTP < 500 → FAILED. Timeout, error de red, 852, HTTP 5xx
   o respuesta ilegible → UNKNOWN: lo resuelve reconcile.py con /transaction/status.
   Un topup nunca se reenvía.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.domain.pricing import Quote, candidates, quote_for, within_tolerance
from app.domain.rewards import talktime_skus
from app.models import (
    Env,
    OperatorSource,
    Product,
    ProductStatus,
    Topup,
    TopupStatus,
)
from app.prepaynation.client import (
    MissingCredentialsError,
    PnPayloadError,
    PnResponse,
    PnTransportError,
    PrepaynationClient,
)
from app.prepaynation.events import persist_calls
from app.worker.common import (
    ClientFactory,
    add_event,
    ambiguous,
    default_client_factory,
    mark_failed,
    mark_success,
    mark_unknown,
    resumen,
    utcnow,
)

logger = logging.getLogger(__name__)

# Fallos transitorios antes de enviar (red, HTTP 5xx en lookup o estimatecost): nada se cobró,
# así que se reintenta más tarde. Tras MAX_PREPARE_ATTEMPTS la recarga termina en FAILED.
PREPARE_RETRY: Final = timedelta(seconds=60)
MAX_PREPARE_ATTEMPTS: Final = 5
# estimatecost puede mostrar una tasa distinta a la del catálogo: se recalcula una vez.
MAX_QUOTES: Final = 2

# Códigos propios del gateway (FAILED antes de llamar a topup). Caben en pn_response_code.
GW_NO_OPERATOR: Final = "gw_oper"
GW_NO_SKU: Final = "gw_no_sku"
GW_AMOUNT: Final = "gw_amount"
GW_RETRIES: Final = "gw_retry"


class ExecResult(StrEnum):
    IDLE = "idle"  # no había nada que hacer
    DEFERRED = "deferred"  # sigue PENDING, se reintenta después
    FAILED = "failed"
    SUCCESS = "success"
    UNKNOWN = "unknown"
    LATE = "late"  # la respuesta llegó cuando la fila ya no estaba en SUBMITTED


class _Reject(Exception):
    """Fallo definitivo antes de enviar: la recarga termina en FAILED sin llamar a topup."""

    def __init__(self, code: str | None, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


class _Retry(Exception):
    """Fallo transitorio antes de enviar: sigue PENDING."""


@dataclass(frozen=True)
class _Plan:
    operator_id: str
    operator_source: OperatorSource
    quote: Quote
    delivered: Decimal  # moneda local que llegaría, según estimatecost


def claim_next(s: Session, now: Any) -> Topup | None:
    """La recarga PENDING más antigua lista para ejecutar, bloqueada para este worker.

    FOR NO KEY UPDATE (key_share=True) y no FOR UPDATE: las llamadas se registran en
    topup_events desde otra conexión, y su llave foránea necesita un KEY SHARE sobre esta fila;
    con FOR UPDATE ese insert esperaría al bloqueo y el worker se quedaría trabado.

    No toma recargas de productos suspendidos ni de live si el producto no está en live:
    quedan en PENDING hasta que el producto se reactive.
    """
    return s.scalar(
        select(Topup)
        .join(Product, Product.id == Topup.product_id)
        .where(
            Topup.status == TopupStatus.PENDING,
            or_(Topup.next_check_at.is_(None), Topup.next_check_at <= now),
            Product.status != ProductStatus.SUSPENDED,
            or_(Topup.env == Env.TEST, Product.status == ProductStatus.LIVE),
        )
        .order_by(Topup.created_at)
        .limit(1)
        .with_for_update(of=Topup, skip_locked=True, key_share=True)
    )


def _rechazo_pn(paso: str, r: PnResponse[Any]) -> Exception:
    """Respuesta no exitosa antes de enviar: 5xx es transitorio; lo demás, definitivo."""
    if ambiguous(r):
        return _Retry(f"{paso}: {r.describe()}")
    return _Reject(r.response_code or f"http_{r.http_status}", f"{paso}: {r.describe()}")


def _operador(s: Session, t: Topup, client: PrepaynationClient) -> tuple[str, OperatorSource]:
    if t.operator_id is not None:
        return t.operator_id, t.operator_source or OperatorSource.USER
    r = client.lookup_mobile(t.phone)
    if not r.ok:
        raise _rechazo_pn("lookup", r)
    pais = s.get_one(Product, t.product_id).country_code
    con_saldo = {k.operator_id for k in talktime_skus(s, t.env, pais)}
    for p in r.payload or []:
        if p.operatorId is not None and str(p.operatorId) in con_saldo:
            return str(p.operatorId), OperatorSource.LOOKUP
    raise _Reject(
        GW_NO_OPERATOR,
        "El lookup no devolvió un operador con recargas de saldo en el catálogo",
        {"lookup": [p.operatorId for p in r.payload or []]},
    )


def _cotizar(
    s: Session, t: Topup, operator_id: str, client: PrepaynationClient
) -> tuple[Quote, Decimal]:
    """SKU y monto en USD con los que el usuario recibe entre el 100 % y el 101 % del monto."""
    pais = s.get_one(Product, t.product_id).country_code
    skus = [k for k in talktime_skus(s, t.env, pais) if k.operator_id == operator_id]
    opciones = candidates(skus, t.amount, t.currency)
    if not opciones:
        raise _Reject(
            GW_NO_SKU,
            f"Ningún SKU de saldo del operador {operator_id} entrega {t.amount} {t.currency}",
        )
    intentos: list[dict[str, Any]] = []
    for sku in opciones:
        tasa: Decimal | None = None
        for _ in range(MAX_QUOTES):
            q = quote_for(sku, t.amount, tasa)
            if q is None:
                break
            r = client.estimate_cost(sku_id=int(sku.sku_id), amount=q.amount, currency=q.currency)
            if not r.ok or r.payload is None:
                raise _rechazo_pn("estimatecost", r)
            local = r.payload.localCurrencyAmount
            destino = r.payload.destinationCurrency
            intentos.append(
                {"sku": sku.sku_id, "amount": str(q.amount), "local": str(local), "ccy": destino}
            )
            if local is None or (destino is not None and destino != t.currency):
                break
            if within_tolerance(local, t.amount):
                return q, local
            if local <= 0:
                break
            tasa = local / q.amount  # tasa vigente según Prepaynation
    raise _Reject(
        GW_AMOUNT,
        f"Ningún SKU entrega entre {t.amount} y {t.amount * Decimal('1.01')} {t.currency}",
        {"estimates": intentos},
    )


def _preparar(s: Session, t: Topup, client: PrepaynationClient) -> _Plan:
    operator_id, fuente = _operador(s, t, client)
    quote, local = _cotizar(s, t, operator_id, client)
    return _Plan(operator_id, fuente, quote, local)


def _diferir(s: Session, t: Topup, motivo: str) -> ExecResult:
    ahora = utcnow()
    t.attempts += 1
    if t.attempts >= MAX_PREPARE_ATTEMPTS:
        mark_failed(s, t, GW_RETRIES, f"Sin respuesta útil tras {t.attempts} intentos: {motivo}",
                    ahora)  # fmt: skip
        s.commit()
        return ExecResult.FAILED
    t.next_check_at = ahora + PREPARE_RETRY
    add_event(s, t, "deferred", {"reason": motivo, "attempt": t.attempts})
    s.commit()
    return ExecResult.DEFERRED


def execute_next(
    factory: sessionmaker[Session], client_factory: ClientFactory = default_client_factory
) -> ExecResult:
    """Ejecuta la siguiente recarga PENDING, si hay. Devuelve qué pasó con ella."""
    with factory() as s:
        t = claim_next(s, utcnow())
        if t is None:
            s.rollback()
            return ExecResult.IDLE
        log = logger.getChild(t.id)
        try:
            client = client_factory(s, t.env, persist_calls(factory, t.env, topup_id=t.id))
        except MissingCredentialsError as e:
            log.error("%s", e)
            return _diferir(s, t, str(e))

        with client:
            # --- Antes de enviar: la fila sigue PENDING y bloqueada ----------------------
            try:
                plan = _preparar(s, t, client)
            except _Reject as e:
                mark_failed(s, t, e.code, e.message, utcnow(), e.detail)
                s.commit()
                log.info("FAILED antes de enviar: %s", e.message)
                return ExecResult.FAILED
            except (_Retry, PnTransportError, PnPayloadError) as e:
                log.warning("Se reintenta más tarde: %s", e)
                return _diferir(s, t, str(e))

            # --- SUBMITTED + commit ANTES de llamar a topup --------------------------------
            q = plan.quote
            t.operator_id = plan.operator_id
            t.operator_source = plan.operator_source
            t.sku_id = q.sku.sku_id
            t.status = TopupStatus.SUBMITTED
            t.submitted_at = utcnow()
            t.attempts = 0
            t.next_check_at = None
            add_event(
                s, t, "submitted",
                request={"skuId": q.sku.sku_id, "amount": str(q.amount), "currency": q.currency},
                response={"expected_local": str(plan.delivered), "local_currency": t.currency},
            )  # fmt: skip
            s.commit()
            topup_id, correlation_id, phone = t.id, t.correlation_id, t.phone

            # --- La llamada: nunca se repite ---------------------------------------------
            r: PnResponse[Any] | None = None
            fallo: dict[str, Any] | None = None
            try:
                r = client.topup(
                    sku_id=int(q.sku.sku_id), amount=q.amount, currency=q.currency,
                    e164=phone, correlation_id=correlation_id,
                )  # fmt: skip
            except PnTransportError as e:
                fallo = {"error": str(e), "timeout": e.timeout}
            except PnPayloadError as e:
                fallo = {"error": str(e)}

        return _registrar_resultado(s, topup_id, r, fallo, log)


def _registrar_resultado(
    s: Session,
    topup_id: str,
    r: PnResponse[Any] | None,
    fallo: dict[str, Any] | None,
    log: logging.Logger,
) -> ExecResult:
    # populate_existing: releer de la base. Sin esto, SQLAlchemy devuelve el objeto que ya
    # tiene en memoria (SUBMITTED) y no vería que la reconciliación lo cambió mientras tanto.
    t = s.scalar(
        select(Topup)
        .where(Topup.id == topup_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if t is None:  # pragma: no cover - las recargas no se borran
        raise RuntimeError(f"la recarga {topup_id} desapareció")
    ahora = utcnow()
    if t.status != TopupStatus.SUBMITTED:
        # La reconciliación ya la resolvió (respuesta de más de 3 minutos): no se toca.
        add_event(
            s, t, "late_response",
            {**(resumen(r) if r else {}), **(fallo or {}), "status_at_arrival": t.status},
        )  # fmt: skip
        s.commit()
        log.error("Respuesta de topup tardía; la fila ya estaba en %s", t.status)
        return ExecResult.LATE

    if r is None:
        mark_unknown(s, t, ahora, {"source": "topup", **(fallo or {})})
        resultado = ExecResult.UNKNOWN
    elif r.ok:
        mark_success(s, t, r, ahora)
        resultado = ExecResult.SUCCESS
    elif (
        r.in_progress or r.http_status >= 500 or (r.response_code is None and r.http_status == 200)
    ):
        mark_unknown(s, t, ahora, {"source": "topup", **resumen(r)}, r.response_code)
        resultado = ExecResult.UNKNOWN
    else:
        mark_failed(s, t, r.response_code or f"http_{r.http_status}", r.response_message, ahora,
                    resumen(r))  # fmt: skip
        resultado = ExecResult.FAILED
    s.commit()
    log.info("topup → %s", t.status)
    return resultado
