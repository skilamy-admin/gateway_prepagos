from decimal import Decimal

from app.domain.pricing import candidates, quote_for, round_up, within_tolerance
from app.models import Env, PnCatalogSku


def sku(sku_id: str, fv: tuple[str, str], entregado: tuple[str, str], tasa: str | None,
        decimales: bool | None = True) -> PnCatalogSku:  # fmt: skip
    return PnCatalogSku(
        env=Env.TEST, sku_id=sku_id, face_value_currency="USD",
        min_amount=Decimal(fv[0]), max_amount=Decimal(fv[1]),
        delivery_currency="JMD",
        min_delivered=Decimal(entregado[0]), max_delivered=Decimal(entregado[1]),
        exchange_rate=None if tasa is None else Decimal(tasa), allow_decimal=decimales,
    )  # fmt: skip


RANGO = sku("193", ("5.25", "232"), ("838.61", "37058.40"), "159.73")
FIJO = sku("4057", ("10", "10"), ("1599.20", "1599.20"), "159.92")


def test_tolerancia_nunca_menos_hasta_1_por_ciento() -> None:
    assert within_tolerance(Decimal("1000"), Decimal("1000"))
    assert within_tolerance(Decimal("1010"), Decimal("1000"))
    assert not within_tolerance(Decimal("999.99"), Decimal("1000"))
    assert not within_tolerance(Decimal("1010.01"), Decimal("1000"))


def test_redondeo_hacia_arriba() -> None:
    assert round_up(Decimal("6.2601"), True) == Decimal("6.27")
    assert round_up(Decimal("6.20"), True) == Decimal("6.20")
    assert round_up(Decimal("6.01"), False) == Decimal("7")


def test_cotizacion_fijo_y_rango() -> None:
    q = quote_for(FIJO, Decimal("1599.20"))
    assert q is not None and (q.amount, q.currency) == (Decimal("10"), "USD")
    q = quote_for(RANGO, Decimal("1000"))
    assert q is not None and q.amount == Decimal("6.27")
    q = quote_for(RANGO, Decimal("1000"), rate=Decimal("150"))
    assert q is not None and q.amount == Decimal("6.67")


def test_cotizacion_respeta_limites_del_sku() -> None:
    # Por debajo del mínimo se sube al mínimo; por encima del máximo no hay cotización.
    q = quote_for(RANGO, Decimal("100"))
    assert q is not None and q.amount == Decimal("5.25")
    assert quote_for(RANGO, Decimal("40000")) is None
    assert quote_for(sku("1", ("5", "50"), ("800", "8000"), None), Decimal("1000")) is None
    assert quote_for(sku("1", ("5", "50"), ("800", "8000"), "0"), Decimal("1000")) is None


def test_candidatos_primero_los_fijos() -> None:
    otro_rango = sku("100", ("5", "50"), ("800", "8000"), "160")
    assert [s.sku_id for s in candidates([RANGO, otro_rango, FIJO], Decimal("1599.20"), "JMD")] \
        == ["4057", "100", "193"]  # fmt: skip
    assert candidates([FIJO], Decimal("1599.20"), "CRC") == []
