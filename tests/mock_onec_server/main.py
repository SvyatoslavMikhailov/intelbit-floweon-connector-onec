"""FastAPI-мок интеграционного API 1С по ``contracts/integration/openapi.yaml``.

Мок ведёт себя как ядро ``intelbit_1C`` там, где это видно коннектору:
- проверяет JWT по JWKS коннектора (``typ``, ``kid``, ``iss``, ``aud``, ``exp``, скоп);
- проверяет тела запросов схемами контракта (не по схеме — ``400 invalid_request``);
- хранит ответы мутаций по ``Idempotency-Key`` (тот же ключ с другим телом — ``409 conflict``);
- каждый свой ответ проверяет схемой контракта — мок не может разойтись с контрактом молча.

Состояние — в ``create_app()``: каждый тест получает чистую базу.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import jwt
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from tests.spec import errors, list_errors

ISSUER = "https://floweon.test"
AUDIENCE = "intelbit-1c-integration"

ORG = "0a000000-0000-4000-8000-000000000001"
WAREHOUSE = "0b000000-0000-4000-8000-000000000001"
PRICE_TYPE = "0c000000-0000-4000-8000-000000000001"
PARTNER = "0d000000-0000-4000-8000-000000000001"
PRODUCTS = [f"0e000000-0000-4000-8000-00000000000{i}" for i in range(1, 4)]


def _problem(
    status: int, code: str, title: str, headers: dict[str, str] | None = None, **ext: Any
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"https://errors.intelbit.ru/1c/{code}",
        "title": title,
        "status": status,
        "code": code,
    }
    if ext:
        body["extensions"] = ext
    assert not errors("Problem", body), errors("Problem", body)
    return JSONResponse(
        body, status_code=status, media_type="application/problem+json", headers=headers
    )


def _ok(schema: str | None, body: dict[str, Any], status: int = 200) -> JSONResponse:
    found = list_errors(schema[:-2], body) if schema and schema.endswith("[]") else []
    if schema and not schema.endswith("[]"):
        found = errors(schema, body)
    assert not found, f"мок отдаёт {schema} не по контракту: {found}"
    return JSONResponse(body, status_code=status)


def _money(minor: int) -> dict[str, str]:
    return {"amount": str(minor), "currency": "RUB"}


def create_app(jwks: dict[str, Any]) -> FastAPI:
    app = FastAPI(title="Мок интеграционного API 1С")
    keys = {k["kid"]: jwt.PyJWK(k) for k in jwks["keys"]}

    counterparties: dict[str, dict[str, Any]] = {
        "0f000000-0000-4000-8000-000000000001": {
            "id": "0f000000-0000-4000-8000-000000000001",
            "partner_id": PARTNER,
            "name": "Кибертех",
            "full_name": 'ООО "Кибертех"',
            "legal_form": "legal_entity",
            "tax_identity": {"country": "RU", "tax_id": "7700000001", "kpp": "770001001"},
            "bank_accounts": [],
            "archived": False,
        }
    }
    products = [
        {
            "id": pid,
            "code": f"00-0000000{i}",
            "sku": None,
            "name": f"Товар {i}",
            "kind": "goods",
            "unit": {"id": None, "code": "796", "name": "шт"},
            "vat_rate": "20",
            "group_id": None,
            "archived": False,
        }
        for i, pid in enumerate(PRODUCTS, start=1)
    ]
    orders: dict[str, dict[str, Any]] = {}
    idempotency: dict[str, tuple[bytes, int, dict[str, Any]]] = {}
    app.state.requests = []  # (method, path, headers) — для проверок в тестах
    app.state.fail_next = []  # [(status, retry_after)] — сбои перед обработкой

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        app.state.requests.append((request.method, request.url.path, dict(request.headers)))
        if app.state.fail_next:
            status, retry_after = app.state.fail_next.pop(0)
            headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
            return _problem(status, "upstream_unavailable", "Сбой мока", headers)
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return _problem(401, "unauthenticated", "Нет токена")
        token = auth.removeprefix("Bearer ")
        try:
            header = jwt.get_unverified_header(token)
            if header.get("typ") != "at+jwt" or header.get("kid") not in keys:
                return _problem(401, "unauthenticated", "Неверный заголовок токена")
            claims = jwt.decode(
                token,
                keys[header["kid"]],
                algorithms=["RS256"],
                audience=AUDIENCE,
                issuer=ISSUER,
                options={"require": ["exp", "iss", "aud"]},
                leeway=60,
            )
        except jwt.PyJWTError:
            return _problem(401, "unauthenticated", "Токен не принят")
        if "integration.sync" not in str(claims.get("scope", "")).split():
            return _problem(403, "forbidden", "Нет скопа integration.sync")
        response: Response = await call_next(request)
        return response

    async def _mutation(
        request: Request, schema: str
    ) -> tuple[str, bytes, dict[str, Any]] | JSONResponse:
        key = request.headers.get("idempotency-key", "")
        try:
            uuid.UUID(key)
        except ValueError:
            return _problem(400, "invalid_request", "Нужен Idempotency-Key (UUID)")
        raw = await request.body()
        try:
            body = json.loads(raw)
        except ValueError:
            return _problem(400, "invalid_request", "Тело не JSON")
        if errors(schema, body):
            return _problem(400, "invalid_request", f"Тело не по схеме {schema}")
        return key, raw, body

    def _replay(key: str, raw: bytes) -> JSONResponse | None:
        if key not in idempotency:
            return None
        saved_raw, status, saved = idempotency[key]
        if saved_raw != raw:
            return _problem(409, "conflict", "Idempotency-Key с другим телом")
        return JSONResponse(saved, status_code=status)

    def _page(items: list[dict[str, Any]], request: Request) -> dict[str, Any]:
        limit = int(request.query_params.get("limit", "100"))
        start = int(request.query_params.get("cursor", "0"))
        end = start + limit
        return {"items": items[start:end], "next_cursor": str(end) if end < len(items) else None}

    @app.get("/organizations")
    async def organizations() -> JSONResponse:
        org = {
            "id": ORG,
            "name": "Интелбит",
            "tax_identity": {"country": "RU", "tax_id": "5032330160", "kpp": "503201001"},
        }
        return _ok("Organization[]", {"items": [org]})

    @app.get("/warehouses")
    async def warehouses() -> JSONResponse:
        item = {"id": WAREHOUSE, "code": "001", "name": "Основной", "wholesale": True}
        return _ok("Warehouse[]", {"items": [item]})

    @app.get("/price-types")
    async def price_types() -> JSONResponse:
        item = {
            "id": PRICE_TYPE,
            "name": "Оптовая",
            "currency": "RUB",
            "vat_included": True,
            "base": True,
        }
        return _ok("PriceType[]", {"items": [item]})

    @app.get("/counterparties")
    async def list_counterparties(request: Request) -> JSONResponse:
        q = request.query_params
        items = list(counterparties.values())
        if "tax_id" in q:
            items = [
                c
                for c in items
                if c["tax_identity"]["country"] == q.get("country")
                and c["tax_identity"]["tax_id"] == q["tax_id"]
                and ("kpp" not in q or c["tax_identity"].get("kpp") == q["kpp"])
            ]
        return _ok("CounterpartyPage", _page(items, request))

    @app.post("/counterparties")
    async def create_counterparty(request: Request) -> JSONResponse:
        parsed = await _mutation(request, "CounterpartyCreate")
        if isinstance(parsed, JSONResponse):
            return parsed
        key, raw, body = parsed
        if (replayed := _replay(key, raw)) is not None:
            return replayed
        tax = body["tax_identity"]
        found = [
            c
            for c in counterparties.values()
            if c["tax_identity"]["tax_id"] == tax["tax_id"]
            and c["tax_identity"]["country"] == tax["country"]
        ]
        if len(found) > 1:
            return _problem(
                409,
                "ambiguous_counterparty",
                "Несколько контрагентов",
                candidates=[c["id"] for c in found],
            )
        if found:
            status, result = 200, {"created": False, "counterparty": found[0]}
        else:
            new = {
                "id": str(uuid.uuid4()),
                "partner_id": body.get("partner_id") or str(uuid.uuid4()),
                "name": body["name"],
                "legal_form": body["legal_form"],
                "tax_identity": tax,
                "bank_accounts": body.get("bank_accounts", []),
                "archived": False,
            }
            counterparties[new["id"]] = new
            status, result = 201, {"created": True, "counterparty": new}
        idempotency[key] = (raw, status, result)
        return _ok("CounterpartyResult", result, status)

    @app.get("/counterparties/{cid}")
    async def get_counterparty(cid: str) -> JSONResponse:
        if cid not in counterparties:
            return _problem(404, "not_found", "Контрагента нет")
        return _ok("Counterparty", counterparties[cid])

    @app.get("/products")
    async def list_products(request: Request) -> JSONResponse:
        ids = request.query_params.get("ids")
        if ids:
            wanted = set(ids.split(","))
            page = {"items": [p for p in products if p["id"] in wanted], "next_cursor": None}
            return _ok("ProductPage", page)
        return _ok("ProductPage", _page(products, request))

    @app.get("/products/{pid}")
    async def get_product(pid: str) -> JSONResponse:
        for p in products:
            if p["id"] == pid:
                return _ok("Product", p)
        return _problem(404, "not_found", "Товара нет")

    @app.get("/prices")
    async def list_prices(request: Request) -> JSONResponse:
        if request.query_params.get("price_type_id") != PRICE_TYPE:
            return _problem(404, "not_found", "Вида цен нет")
        rows = [
            {
                "product_id": p["id"],
                "price_type_id": PRICE_TYPE,
                "price": _money(100000 * (i + 1)),
                "effective_at": "2026-12-01T00:00:00+03:00",
            }
            for i, p in enumerate(products)
        ]
        return _ok("PricePage", _page(rows, request))

    @app.get("/stock")
    async def list_stock(request: Request) -> JSONResponse:
        rows = [
            {
                "product_id": p["id"],
                "warehouse_id": WAREHOUSE,
                "on_hand": 10,
                "reserved": 2.5,
                "available": 7.5,
            }
            for p in products
        ]
        return _ok("StockPage", _page(rows, request))

    @app.get("/orders")
    async def find_orders(request: Request) -> JSONResponse:
        q = request.query_params
        if "external_system" not in q or "external_id" not in q:
            return _problem(400, "invalid_request", "Нужны external_system и external_id")
        ref = {"system": q["external_system"], "id": q["external_id"]}
        return _ok("Order[]", {"items": [o for o in orders.values() if o["external_ref"] == ref]})

    @app.post("/orders")
    async def create_order(request: Request) -> JSONResponse:
        parsed = await _mutation(request, "OrderCreate")
        if isinstance(parsed, JSONResponse):
            return parsed
        key, raw, body = parsed
        if (replayed := _replay(key, raw)) is not None:
            return replayed
        for existing in orders.values():
            if existing["external_ref"] == body["external_ref"]:
                return _problem(
                    409,
                    "duplicate_external_ref",
                    "Заказ уже есть",
                    order_id=existing["id"],
                )
        lines = []
        for n, line in enumerate(body["lines"], start=1):
            total = round(int(line["unit_price"]["amount"]) * line["quantity"])
            lines.append(
                {
                    "line_number": n,
                    "product_id": line["product_id"],
                    "quantity": line["quantity"],
                    "unit_price": line["unit_price"],
                    "discount_percent": line.get("discount_percent", 0),
                    "total": _money(total),
                    "vat": _money(total * 20 // 120),
                }
            )
        total = sum(int(line["total"]["amount"]) for line in lines)
        order = {
            "id": str(uuid.uuid4()),
            "number": f"УТ-{len(orders) + 1:08d}",
            "date": "2026-12-06T10:00:00+03:00",
            "posted": False,
            "status": "draft",
            "status_1c": "НеСогласован",
            "organization_id": body["organization_id"],
            "counterparty_id": body["counterparty_id"],
            "partner_id": PARTNER,
            "agreement_id": body.get("agreement_id"),
            "warehouse_id": body.get("warehouse_id"),
            "desired_shipment_date": body.get("desired_shipment_date"),
            "comment": body.get("comment", ""),
            "external_ref": body["external_ref"],
            "total": _money(total),
            "vat_total": _money(total * 20 // 120),
            "lines": lines,
        }
        orders[order["id"]] = order
        idempotency[key] = (raw, 201, order)
        return _ok("Order", order, 201)

    @app.get("/orders/{oid}")
    async def get_order(oid: str) -> JSONResponse:
        if oid not in orders:
            return _problem(404, "not_found", "Заказа нет")
        return _ok("Order", orders[oid])

    return app
