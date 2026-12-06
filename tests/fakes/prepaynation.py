"""Prepaynation simulado con httpx.MockTransport, con datos con la forma de la API v2.

Los SKUs imitan Product_Catalog.xlsx: Jamaica (Digicel de rango, Flow fijo) y Costa Rica.
"""

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx


def ok(payload: Any) -> dict[str, Any]:
    return {"responseCode": "000", "responseMessage": "Success", "payLoad": payload}


def sku(
    sku_id: int, product_id: int, operator_id: int, operator: str, country: str,
    fv: tuple[float, float], delivered: tuple[float, float], delivery_ccy: str,
    rate: float, benefit: str = "Talktime", fv_ccy: str = "USD",
) -> dict[str, Any]:  # fmt: skip
    def extremo(i: int) -> dict[str, Any]:
        return {
            "faceValue": fv[i], "faceValueCurrency": fv_ccy,
            "deliveredAmount": delivered[i], "deliveryCurrencyCode": delivery_ccy,
            "faceValueInWalletCurrency": fv[i],
        }  # fmt: skip

    return {
        "skuId": sku_id, "skuName": f"{operator} {country} {sku_id}", "productId": product_id,
        "productName": f"{operator} {country}", "category": "RTR", "countryCode": country,
        "operatorId": operator_id, "operatorName": operator, "benefitType": benefit,
        "exchangeRate": rate, "min": extremo(0), "max": extremo(1),
        "allowDecimal": fv[0] != fv[1], "fee": 0, "deliveryAmountType": "estimated",
    }  # fmt: skip


PRODUCTS = [
    {"productId": 57, "category": "RTR", "productName": "Digicel Jamaica", "countryCode": "JM",
     "operatorId": 1, "operatorName": "Digicel"},
    {"productId": 923, "category": "RTR", "productName": "Flow-Jamaica", "countryCode": "JM",
     "operatorId": 2, "operatorName": "Flow"},
    {"productId": 784, "category": "RTR", "productName": "kolbi", "countryCode": "CR",
     "operatorId": 10, "operatorName": "Kolbi"},
    {"productId": 411, "category": "RTR", "productName": "Claro Costa Rica", "countryCode": "CR",
     "operatorId": 11, "operatorName": "Claro"},
]  # fmt: skip

SKUS = [
    sku(193, 57, 1, "Digicel", "JM", (5.25, 232.0), (838.61, 37058.40), "JMD", 159.73),
    sku(4056, 923, 2, "Flow", "JM", (5.0, 5.0), (799.60, 799.60), "JMD", 159.92),
    sku(4057, 923, 2, "Flow", "JM", (10.0, 10.0), (1599.20, 1599.20), "JMD", 159.92),
    sku(3390, 784, 10, "Kolbi", "CR", (3.0, 50.0), (1512.0, 25200.0), "CRC", 504.0),
    sku(1886, 411, 11, "Claro", "CR", (7.0, 35.0), (3474.73, 17373.65), "CRC", 496.39),
    # Un SKU de PIN (otro producto, no RTR): no debe entrar en la caché.
    sku(9999, 5000, 99, "Pin", "US", (10.0, 10.0), (10.0, 10.0), "USD", 1.0),
]

ERRORS = [
    {"errorCode": "501", "errorDescription": "Invalid mobile number"},
    {"errorCode": "510", "errorDescription": "Out of stock"},
    {"errorCode": "852", "errorDescription": "Transaction in progress"},
]


Handler = Callable[[httpx.Request], httpx.Response]


def catalog_handler(
    *, products: Any = None, skus: Any = None, errors: Any = None, status: int = 200
) -> Handler:
    rutas = {
        "/api/v2/catalog/getproducts": ok(PRODUCTS) if products is None else products,
        "/api/v2/catalog/skus": ok(SKUS) if skus is None else skus,
        "/api/v2/catalog/errors": ok(ERRORS) if errors is None else errors,
        "/api/v2/account/balance": ok({"balance": -1234.56}),  # forma real del sandbox
    }

    def handler(request: httpx.Request) -> httpx.Response:
        cuerpo = rutas.get(request.url.path)
        if cuerpo is None:
            return httpx.Response(404, json={"title": "Not Found"})
        return httpx.Response(status, content=json.dumps(cuerpo).encode())

    return handler


def basic_auth_of(request: httpx.Request) -> tuple[str, str]:
    valor = request.headers["Authorization"].removeprefix("Basic ")
    usuario, _, password = base64.b64decode(valor).decode().partition(":")
    return usuario, password


class FakePrepaynation:
    """Prepaynation con estado para probar el worker: topup, status, estimatecost y lookup.

    - `topup_mode`: "ok", "timeout" (la recarga se hizo pero no llega la respuesta),
      "lost" (timeout y Prepaynation nunca la recibió), "852", "500" o un código de error.
    - `status`: lo que responde /transaction/status por correlationId (por defecto, 043).
    - `rates`: tasa por SKU para estimatecost (por defecto, la del catálogo).
    - `on_topup`: se llama al recibir un topup, antes de responder.
    """

    def __init__(self) -> None:
        self.topup_mode = "ok"
        self.status: dict[str, dict[str, Any]] = {}
        self.rates: dict[int, float] = {int(s["skuId"]): s["exchangeRate"] for s in SKUS}
        self.lookup: list[dict[str, Any]] = [{"productId": 923, "operatorId": 2}]
        self.lookup_response: dict[str, Any] | None = None
        self.estimate_status = 200
        self.on_topup: Callable[[dict[str, Any]], None] | None = None
        self.topups: list[dict[str, Any]] = []
        self.estimates: list[dict[str, Any]] = []
        self.status_checks: list[str] = []
        self._catalogo = catalog_handler()

    @staticmethod
    def receipt(body: dict[str, Any]) -> dict[str, Any]:
        return {
            "transactionId": 900000 + len(body["correlationId"]),
            "transactionDate": "2026-12-06T12:00:00",
            "invoiceAmount": round(body["amount"] * 0.9, 3),
            "faceValue": body["amount"],
            "discount": round(body["amount"] * 0.1, 3),
            "fee": 0,
            "product": {"skuId": body["skuId"], "productName": "x", "faceValue": body["amount"]},
        }

    def _json(self, cuerpo: Any, status: int = 200) -> httpx.Response:
        return httpx.Response(status, content=json.dumps(cuerpo).encode())

    def handler(self, request: httpx.Request) -> httpx.Response:
        ruta = request.url.path.removeprefix("/api/v2")
        if ruta == "/transaction/topup":
            body = json.loads(request.content)
            self.topups.append(body)
            if self.on_topup is not None:
                self.on_topup(body)
            cid, modo = body["correlationId"], self.topup_mode
            if modo == "ok":
                self.status[cid] = ok(self.receipt(body))
                return self._json(ok(self.receipt(body)))
            if modo == "timeout":
                self.status[cid] = ok(self.receipt(body))
                raise httpx.ReadTimeout("timeout", request=request)
            if modo == "lost":
                raise httpx.ReadTimeout("timeout", request=request)
            if modo == "852":
                self.status[cid] = {"responseCode": "852", "responseMessage": "In progress"}
                return self._json(self.status[cid])
            if modo == "500":
                return self._json({"title": "Internal Server Error"}, 500)
            return self._json({"responseCode": modo, "responseMessage": f"Error {modo}"})
        if ruta.startswith("/transaction/status/"):
            cid = ruta.rsplit("/", 1)[1]
            self.status_checks.append(cid)
            return self._json(
                self.status.get(cid)
                or {"responseCode": "043", "responseMessage": f"{cid} does not exist"}
            )
        if ruta == "/transaction/estimatecost":
            body = json.loads(request.content)
            self.estimates.append(body)
            if self.estimate_status != 200:
                return self._json({"title": "Error"}, self.estimate_status)
            if body["transactionCurrencyCode"] != "USD":
                msg = f"Product does not support transaction in {body['transactionCurrencyCode']}"
                return self._json({"responseCode": "-1", "responseMessage": msg}, 500)
            tasa = self.rates[body["skuId"]]
            destino = next(s for s in SKUS if s["skuId"] == body["skuId"])["min"]
            return self._json(ok({
                "invoiceAmount": round(body["amount"] * 0.9, 3),
                "faceValue": body["amount"], "faceValueCurrency": "USD",
                "localCurrencyAmount": round(body["amount"] * tasa, 2),
                "destinationCurrency": destino["deliveryCurrencyCode"],
            }))  # fmt: skip
        if ruta.startswith("/lookup/mobile/"):
            return self._json(self.lookup_response or ok(self.lookup))
        return self._catalogo(request)
