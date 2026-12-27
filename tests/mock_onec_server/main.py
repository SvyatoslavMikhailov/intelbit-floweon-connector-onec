"""FastAPI-мок интеграционного API 1С по ``contracts/integration/openapi.yaml``.

Мок ведёт себя как ядро ``intelbit_1C`` там, где это видно коннектору:
- проверяет JWT по JWKS коннектора (``typ``, ``kid``, ``iss``, ``aud``, ``exp``, скоп);
- проверяет тела запросов схемами контракта (не по схеме — ``400 invalid_request``);
- хранит ответы мутаций по ``Idempotency-Key`` (тот же ключ с другим телом — ``409 conflict``);
- каждый свой ответ проверяет схемой контракта — мок не может разойтись с контрактом молча.

Состояние — в ``create_app()``: каждый тест получает чистую базу.

Мок для e2e пресета Фловеона (отдельный процесс)::

    import sys; sys.path.insert(0, "<корень репозитория коннектора>")
    import uvicorn
    from tests.mock_onec_server.main import create_app
    app = create_app(jwks_url="http://127.0.0.1:8080/jwks/<preset>/onec", extended=True)
    uvicorn.run(app, host="127.0.0.1", port=8091)

- ``jwks_url`` — JWKS берётся HTTP GET с адреса среды Фловеона (лениво, кэш; неизвестный
  ``kid`` — перечитать, не чаще раза в 5 с после успешного чтения). Адрес недоступен или ключей
  нет — ``401``: так проверяется вся цепочка доверия, а не словарь ключей теста.
- ``extended=True`` — данные пресета (четыре склада, четыре товара, отрицательный остаток,
  архивный товар) и служебные эндпоинты без JWT: ``GET /_state``, ``POST /_control``,
  ``POST /_emit`` (подписанное событие в приёмник Фловеона).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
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

# Данные extended-режима (e2e пресета): склады W1…W4 и товары P1…P4.
WAREHOUSES_EXT = {
    f"0b000000-0000-4000-8000-00000000000{i}": name
    for i, name in enumerate(["Основной", "Второй", "Транзит", "Брак"], start=1)
}
W1, W2, W3, W4 = WAREHOUSES_EXT
P1, P2, P3, P4 = (f"0e000000-0000-4000-8000-00000000000{i}" for i in range(1, 5))
INFOBASE_ID = "1b000000-0000-4000-8000-000000000001"
EXTENSION_VERSION = "0.6.0+ut-ka-erp"
JWKS_REFRESH_SEC = 5.0

# Человекочитаемый статус заказа 1С (status_1c) по статусу контракта.
STATUS_1C = {
    "draft": "Не согласован",
    "submitted": "На согласовании",
    "confirmed": "Согласован",
    "shipping": "К отгрузке",
    "delivered": "Закрыт",
    "cancelled": "Отменён",
}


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


def _extended_products() -> list[dict[str, Any]]:
    def product(pid: str, n: int, name: str, unit: dict[str, Any], vat: str) -> dict[str, Any]:
        return {
            "id": pid,
            "code": f"00-0000000{n}",
            "sku": f"ART-{n}",
            "name": name,
            "full_name": name,
            "kind": "goods",
            "unit": unit,
            "vat_rate": vat,
            "group_id": None,
            "archived": False,
        }

    archived = product(P4, 4, "Снятый товар", {"id": None, "code": "796", "name": "шт"}, "20")
    archived["archived"] = True
    return [
        product(P1, 1, "Кабель", {"id": None, "code": "796", "name": "шт"}, "20"),
        product(P2, 2, "Краска", {"id": None, "code": "166", "name": "кг"}, "10"),
        product(P3, 3, "Плёнка", {"id": None, "code": "778", "name": "упак"}, "none"),
        archived,
    ]


def _stock_row(pid: str, wid: str, on_hand: str, reserved: str, available: str) -> dict[str, Any]:
    # Числа JSON (не строки): в контракте number; дробные — как дала бы 1С.
    def num(v: str) -> int | float:
        d = Decimal(v)
        return int(d) if d == d.to_integral_value() else float(d)

    return {
        "product_id": pid,
        "warehouse_id": wid,
        "on_hand": num(on_hand),
        "reserved": num(reserved),
        "available": num(available),
    }


class _RemoteJwks:
    """JWKS с адреса среды Фловеона: лениво, кэш, перечитывание при неизвестном kid."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = 0.0

    async def get(self, kid: str) -> jwt.PyJWK | None:
        if kid not in self._keys and time.monotonic() - self._fetched_at >= JWKS_REFRESH_SEC:
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    response = await client.get(self._url)
                if response.status_code == 200:
                    self._keys = {k["kid"]: jwt.PyJWK(k) for k in response.json().get("keys", [])}
                    # Окно перечитывания — только после успешного чтения: неудача (ядро ещё не
                    # отдаёт JWKS, например проверка здоровья при старте) не держит ключи пустыми.
                    self._fetched_at = time.monotonic()
                else:
                    self._keys = {}
            except (httpx.HTTPError, ValueError, KeyError, jwt.PyJWTError):
                self._keys = {}
        return self._keys.get(kid)


def _sign(secret: str, body: bytes) -> str:
    t = str(int(time.time()))
    v1 = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={v1}"


def _line_total(unit_minor: int, quantity: Any, discount: Any) -> int:
    """Сумма строки в копейках после ручной скидки — как посчитала бы 1С."""
    value = Decimal(unit_minor) * Decimal(str(quantity))
    value *= 1 - Decimal(str(discount or 0)) / 100
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def create_app(
    jwks: dict[str, Any] | None = None,
    *,
    jwks_url: str | None = None,
    issuer: str = ISSUER,
    audience: str = AUDIENCE,
    extended: bool = False,
) -> FastAPI:
    if (jwks is None) == (jwks_url is None):
        raise ValueError("create_app: нужен ровно один из jwks / jwks_url")
    app = FastAPI(title="Мок интеграционного API 1С")
    static_keys = {k["kid"]: jwt.PyJWK(k) for k in jwks["keys"]} if jwks is not None else {}
    remote = _RemoteJwks(jwks_url) if jwks_url is not None else None

    async def signing_key(kid: str) -> jwt.PyJWK | None:
        return await remote.get(kid) if remote is not None else static_keys.get(kid)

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
    warehouses = (
        [
            {"id": wid, "code": f"00{i}", "name": name, "wholesale": True}
            for i, (wid, name) in enumerate(WAREHOUSES_EXT.items(), start=1)
        ]
        if extended
        else [{"id": WAREHOUSE, "code": "001", "name": "Основной", "wholesale": True}]
    )
    prices: dict[str, int] = (
        {P1: 4999000, P2: 125050, P3: 30000}
        if extended
        else {pid: 100000 * (i + 1) for i, pid in enumerate(PRODUCTS)}
    )
    if extended:
        products = _extended_products()
        stock = [
            _stock_row(P1, W1, "10", "2.5", "7.5"),
            _stock_row(P1, W2, "3", "0", "3"),
            _stock_row(P2, W1, "5", "8", "-3"),
            _stock_row(P3, W3, "4", "1", "3"),
            _stock_row(P1, W4, "100", "0", "100"),
        ]
    else:
        stock = [
            {
                "product_id": p["id"],
                "warehouse_id": WAREHOUSE,
                "on_hand": 10,
                "reserved": 2.5,
                "available": 7.5,
            }
            for p in products
        ]
    control: dict[str, Any] = {"order_total_delta": 0}
    orders: dict[str, dict[str, Any]] = {}
    idempotency: dict[str, tuple[bytes, int, dict[str, Any]]] = {}
    app.state.requests = []  # (method, path, headers) — для проверок в тестах
    app.state.fail_next = []  # [(status, retry_after)] — сбои перед обработкой
    # Состояние базы для /system/info и 503 с extensions.reason (меняется тестом или /_control):
    # api — ok | api_disabled | not_configured; status — статус совместимости; infobase_state.
    app.state.system = {"api": "ok", "status": "проверено", "infobase_state": "ok"}

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        if extended and request.url.path.startswith("/_"):
            # Служебные эндпоинты e2e — без токена и без записи в журнал запросов.
            service: Response = await call_next(request)
            return service
        app.state.requests.append((request.method, request.url.path, dict(request.headers)))
        if app.state.fail_next:
            status, retry_after = app.state.fail_next.pop(0)
            headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
            return _problem(status, "upstream_unavailable", "Сбой мока", headers)
        if app.state.system["api"] != "ok":
            # Выключенный или не настроенный API — до чтения тела и проверки токена.
            return _problem(
                503,
                "upstream_unavailable",
                "Интеграционный API недоступен",
                {"Retry-After": "300"},
                reason=app.state.system["api"],
            )
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            # Как платформа 1С с паролем у пользователя публикации: отказ до кода расширения.
            basic = {"WWW-Authenticate": 'Basic realm="1C:Enterprise 8.3"'}
            return Response(status_code=401, headers=basic)
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "bearer":
            return _problem(401, "unauthenticated", "Нет токена")
        try:
            header = jwt.get_unverified_header(token)
            key = await signing_key(str(header.get("kid", "")))
            if header.get("typ") != "at+jwt" or key is None:
                return _problem(401, "unauthenticated", "Неверный заголовок токена")
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=audience,
                issuer=issuer,
                options={"require": ["exp", "iss", "aud"]},
                leeway=60,
            )
        except jwt.PyJWTError:
            return _problem(401, "unauthenticated", "Токен не принят")
        if "integration.sync" not in str(claims.get("scope", "")).split():
            return _problem(403, "forbidden", "Нет скопа integration.sync")
        if app.state.system["infobase_state"] != "ok" and request.url.path != "/system/info":
            return _problem(
                503,
                "upstream_unavailable",
                "База перемещена или скопирована",
                {"Retry-After": "300"},
                reason="infobase_moved",
            )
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

    @app.get("/system/info")
    async def system_info() -> JSONResponse:
        caps = ["ЗаписьЗаказа", "ЗаказИнтеграции", "СозданиеКонтрагента", "ПрайсЛисты"]
        return _ok(
            "SystemInfo",
            {
                "configuration": {
                    "name": "УправлениеТорговлей",
                    "synonym": "Управление торговлей, редакция 11",
                    "release": "11.5.27.88",
                },
                "platform": "8.3.27.2342",
                "profile": "ut-ka-erp",
                "extension_version": EXTENSION_VERSION,
                "status": app.state.system["status"],
                "capabilities": [
                    {"name": name, "available": True, "read": True, "write": True} for name in caps
                ],
                "apis": {"portal": False, "integration": True},
                "infobase_id": INFOBASE_ID,
                "infobase_state": app.state.system["infobase_state"],
            },
        )

    @app.get("/organizations")
    async def organizations() -> JSONResponse:
        org = {
            "id": ORG,
            "name": "Интелбит",
            "tax_identity": {"country": "RU", "tax_id": "5032330160", "kpp": "503201001"},
        }
        return _ok("Organization[]", {"items": [org]})

    @app.get("/warehouses")
    async def list_warehouses() -> JSONResponse:
        return _ok("Warehouse[]", {"items": warehouses})

    @app.get("/price-types")
    async def price_types() -> JSONResponse:
        item = {
            "id": PRICE_TYPE,
            "name": "Оптовая",
            "currency": "RUB",
            "vat_included": True,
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
            if extended:
                # Всё, что прислал коннектор, — видно в /_state (проверки e2e).
                new["full_name"] = body.get("full_name") or ""
                for field in ("ogrn", "legal_address"):
                    if body.get(field):
                        new[field] = body[field]
                if body.get("external_ref"):
                    new["external_ref"] = body["external_ref"]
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
        wanted = _csv_param(request, "product_ids")
        rows = [
            {
                "product_id": pid,
                "price_type_id": PRICE_TYPE,
                "price": _money(minor),
                "effective_at": "2026-12-01T00:00:00+03:00",
            }
            for pid, minor in prices.items()
            if not wanted or pid in wanted
        ]
        return _ok("PricePage", _page(rows, request))

    @app.get("/stock")
    async def list_stock(request: Request) -> JSONResponse:
        by_product = _csv_param(request, "product_ids")
        by_warehouse = _csv_param(request, "warehouse_ids")
        # По контракту пары с нулём во всех полях не выводятся.
        rows = [
            r
            for r in stock
            if (not by_product or r["product_id"] in by_product)
            and (not by_warehouse or r["warehouse_id"] in by_warehouse)
            and any(r[f] != 0 for f in ("on_hand", "reserved", "available"))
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
            total = _line_total(
                int(line["unit_price"]["amount"]), line["quantity"], line.get("discount_percent")
            )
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
        total += int(control["order_total_delta"])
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

    if extended:
        _service_endpoints(app, counterparties, orders, products, prices, stock, control)
    return app


def _csv_param(request: Request, name: str) -> set[str]:
    return {v for v in request.query_params.get(name, "").split(",") if v}


def _service_endpoints(
    app: FastAPI,
    counterparties: dict[str, dict[str, Any]],
    orders: dict[str, dict[str, Any]],
    products: list[dict[str, Any]],
    prices: dict[str, int],
    stock: list[dict[str, Any]],
    control: dict[str, Any],
) -> None:
    """Служебные эндпоинты e2e: состояние, управление сбоями, отправка событий."""

    @app.get("/_state")
    async def state() -> JSONResponse:
        return JSONResponse(
            {
                "counterparties": list(counterparties.values()),
                "orders": list(orders.values()),
                "requests": [[m, p] for m, p, _ in app.state.requests],
            }
        )

    @app.post("/_control")
    async def control_(request: Request) -> JSONResponse:
        """Управление: ``fail_next``, ``order_total_delta``, ``reset_requests``, ``system_api``,
        ``system_status``, ``system_infobase_state`` (состояние базы), ``stock``
        (upsert строк остатка ``{product_id, warehouse_id, on_hand, reserved, available}``)."""
        body = await request.json()
        if "fail_next" in body:
            app.state.fail_next = [tuple(x) for x in body["fail_next"]]
        if "order_total_delta" in body:
            control["order_total_delta"] = int(body["order_total_delta"])
        for row in body.get("stock") or []:
            # Upsert строки остатка; нулевая хранится (её отдаст /_emit), /stock её скрывает.
            new = _stock_row(
                str(row["product_id"]),
                str(row["warehouse_id"]),
                *(str(row[f]) for f in ("on_hand", "reserved", "available")),
            )
            key = (new["product_id"], new["warehouse_id"])
            stock[:] = [r for r in stock if (r["product_id"], r["warehouse_id"]) != key] + [new]
        for key in ("api", "status", "infobase_state"):
            if f"system_{key}" in body:
                app.state.system[key] = str(body[f"system_{key}"])
        if body.get("reset_requests"):
            app.state.requests = []
        return JSONResponse({"ok": True})

    def event_data(body: dict[str, Any]) -> dict[str, Any]:
        event_type = body["event_type"]
        if "data" in body:
            return dict(body["data"])
        if event_type == "product.updated":
            return next(p for p in products if p["id"] == body["product_id"])
        if event_type == "price.updated":
            pid = body["product_id"]
            price = body["price"] if "price" in body else _money(prices[pid])
            return {
                "product_id": pid,
                "price_type_id": PRICE_TYPE,
                "price": price,
                "effective_at": datetime.now(UTC).isoformat(),
            }
        if event_type == "prices.bulk_updated":
            return {"price_type_id": PRICE_TYPE, "effective_at": body.get("effective_at")}
        if event_type == "stock.updated":
            return next(
                r
                for r in stock
                if r["product_id"] == body["product_id"]
                and r["warehouse_id"] == body["warehouse_id"]
            )
        if event_type == "order.status_changed":
            order = orders[body["order_id"]]
            from_status, to_status = order["status"], body.get("to_status", "confirmed")
            order["status"], order["status_1c"] = to_status, STATUS_1C[to_status]
            return {
                "order_id": order["id"],
                "number": order["number"],
                "from_status": from_status,
                "to_status": to_status,
                "status_1c": order["status_1c"],
                "external_ref": order["external_ref"],
                "total": order["total"],
            }
        raise ValueError(f"_emit: неизвестный event_type {event_type!r}")

    @app.post("/_emit")
    async def emit(request: Request) -> JSONResponse:
        body = await request.json()
        now = datetime.now(UTC).isoformat()
        event = {
            "event_id": str(uuid.uuid4()),
            "event_type": body["event_type"],
            "occurred_at": now,
            "committed_at": now,
            "source": {"infobase_id": INFOBASE_ID, "extension_version": EXTENSION_VERSION},
            "data": event_data(body),
        }
        schema = {
            "product.updated": "EventProductUpdated",
            "price.updated": "EventPriceUpdated",
            "prices.bulk_updated": "EventPricesBulkUpdated",
            "stock.updated": "EventStockUpdated",
            "order.status_changed": "EventOrderStatusChanged",
        }[event["event_type"]]
        found = errors(schema, event)
        assert not found, f"мок шлёт {schema} не по контракту: {found}"
        raw = json.dumps(event, ensure_ascii=False).encode()
        headers = {
            "Content-Type": "application/json",
            "X-Signature": _sign(str(body["secret"]), raw),
            "X-Event-Id": event["event_id"],
            "X-Event-Type": event["event_type"],
        }
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(str(body["target_url"]), content=raw, headers=headers)
        return JSONResponse({"status": response.status_code, "event_id": event["event_id"]})
