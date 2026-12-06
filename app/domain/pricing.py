"""Monto de la recompensa (moneda local) → monto a enviar en la moneda del face value (USD).

Prepaynation rechaza transactionCurrencyCode en moneda local («Product does not support
transaction in JMD/CRC», verificado en sandbox el 2026-12-06): solo acepta la moneda del face
value del SKU. Decisión de Skilamy (docs/decisiones.md, paso 7):

- las recompensas y los topes siguen en moneda local;
- el usuario nunca recibe menos que la recompensa, y como mucho 1 % más;
- se prefiere un SKU fijo que entregue exactamente el monto; si no, uno de rango, con el monto
  en USD redondeado hacia arriba al centavo (a la unidad si el SKU no admite decimales);
- antes de enviar, estimatecost confirma la moneda local que llegaría.
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Final

from app.domain.rewards import sku_covers
from app.models import PnCatalogSku

MAX_OVER: Final = Decimal("0.01")  # hasta +1 % sobre la recompensa
CENT: Final = Decimal("0.01")
UNIT: Final = Decimal("1")


@dataclass(frozen=True)
class Quote:
    """SKU elegido y monto a enviar en la moneda del face value."""

    sku: PnCatalogSku
    amount: Decimal  # en sku.face_value_currency
    currency: str


def within_tolerance(delivered: Decimal, reward_amount: Decimal) -> bool:
    return reward_amount <= delivered <= reward_amount * (1 + MAX_OVER)


def round_up(valor: Decimal, allow_decimal: bool | None) -> Decimal:
    paso = CENT if allow_decimal is not False else UNIT
    return valor.quantize(paso, rounding=ROUND_CEILING)


def _es_fijo(sku: PnCatalogSku) -> bool:
    return sku.min_amount is not None and sku.min_amount == sku.max_amount


def quote_for(sku: PnCatalogSku, amount: Decimal, rate: Decimal | None = None) -> Quote | None:
    """Monto en face value para que el SKU entregue al menos `amount` en moneda local.

    `rate` (moneda local por unidad de face value) reemplaza la tasa del catálogo cuando
    estimatecost mostró una más reciente.
    """
    if sku.face_value_currency is None or sku.min_amount is None or sku.max_amount is None:
        return None
    if _es_fijo(sku):
        return Quote(sku, sku.min_amount, sku.face_value_currency)
    tasa = rate if rate is not None else sku.exchange_rate
    if tasa is None or tasa <= 0:
        return None
    enviar = max(round_up(amount / tasa, sku.allow_decimal), sku.min_amount)
    if enviar > sku.max_amount:
        return None
    return Quote(sku, enviar, sku.face_value_currency)


def candidates(skus: list[PnCatalogSku], amount: Decimal, currency: str) -> list[PnCatalogSku]:
    """SKUs de saldo que cubren el monto: primero los fijos exactos, luego los de rango."""
    cubren = [s for s in skus if sku_covers(s, amount, currency)]
    return sorted(cubren, key=lambda s: (not _es_fijo(s), int(s.sku_id)))
