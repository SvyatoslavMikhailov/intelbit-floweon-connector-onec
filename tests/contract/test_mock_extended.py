"""Мок 1С для e2e пресета: JWKS с адреса среды Фловеона, данные extended, служебные эндпоинты.

Запуск: uv run pytest -m contract -v
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mock_onec_server.main import ORG, P1, P2, P3, W1, W2, W3, W4, create_app
from pytest_httpx import HTTPXMock

from intelbit_floweon_connector_onec import OneCApiError, OneCConnector
from intelbit_floweon_connector_onec.models import (
    OrderStatusChanged,
    PricesBulkUpdated,
    StockUpdated,
)
from intelbit_floweon_connector_onec.plugin import OneCPlugin

pytestmark = pytest.mark.contract

JWKS_URL = "http://floweon.test/jwks/intelbit.ut-b24/onec"
RECEIVER = "http://floweon.test/webhooks/intelbit.ut-b24/onec"


def _plugin(config: dict[str, Any], app: Any) -> OneCPlugin:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    return OneCPlugin(config, _transport=httpx.ASGITransport(app=app))


def _service(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://1c.test")


def test_exactly_one_key_source() -> None:
    with pytest.raises(ValueError, match="ровно один"):
        create_app()
    with pytest.raises(ValueError, match="ровно один"):
        create_app({"keys": []}, jwks_url=JWKS_URL)


async def test_token_verified_by_jwks_from_url(
    config: dict[str, Any], httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response(url=JWKS_URL, json=OneCConnector(config).jwks())
    plugin = _plugin(config, create_app(jwks_url=JWKS_URL, extended=True))
    assert [w["id"] for w in await plugin.read("warehouse", {})] == [W1, W2, W3, W4]
    # Ключ закэширован: второй вызов JWKS не перечитывает.
    assert (await plugin.read("organization", {}))[0]["id"] == ORG
    assert len(httpx_mock.get_requests(url=JWKS_URL)) == 1


@pytest.mark.parametrize("response", [{"status_code": 404}, {"json": {"keys": []}}])
async def test_no_jwks_is_401(
    config: dict[str, Any], httpx_mock: HTTPXMock, response: dict[str, Any]
) -> None:
    # Среда Фловеона не публикует ключ (нет capability jwks) — 1С не принимает токен.
    httpx_mock.add_response(url=JWKS_URL, **response)
    plugin = _plugin(config, create_app(jwks_url=JWKS_URL, extended=True))
    with pytest.raises(OneCApiError) as caught:
        await plugin.read("warehouse", {})
    assert caught.value.status_code == 401


async def test_extended_data_and_filters(config: dict[str, Any]) -> None:
    plugin = _plugin(config, create_app(OneCConnector(config).jwks(), extended=True))
    products = {p["id"]: p for p in await plugin.read("product", {})}
    assert products[P3]["vat_rate"] == "none" and products[P2]["unit"]["code"] == "166"
    assert [p["archived"] for p in products.values()] == [False, False, False, True]
    visible = await plugin.read("stock", {"warehouse_ids": f"{W1},{W2},{W3}"})
    assert {(r["product_id"], r["warehouse_id"]) for r in visible} == {
        (P1, W1),
        (P1, W2),
        (P2, W1),
        (P3, W3),
    }
    (negative,) = await plugin.read("stock", {"product_ids": P2})
    assert negative["available"] == "-3"
    prices = await plugin.read(
        "price", {"price_type_id": "0c000000-0000-4000-8000-000000000001", "product_ids": P1}
    )
    assert [p["price"]["amount"] for p in prices] == ["4999000"]


async def test_order_total_discount_and_delta(config: dict[str, Any]) -> None:
    app = create_app(OneCConnector(config).jwks(), extended=True)
    plugin = _plugin(config, app)
    (cp,) = await plugin.read("counterparty", {})

    def order(deal: str) -> dict[str, Any]:
        return {
            "organization_id": ORG,
            "counterparty_id": cp["id"],
            "warehouse_id": W1,
            "currency": "RUB",
            "external_ref": {"system": "bitrix24", "id": deal},
            "lines": [
                {
                    "product_id": P1,
                    "quantity": "2",
                    "unit_price": {"amount": "4999000", "currency": "RUB"},
                    "discount_percent": "10",
                }
            ],
        }

    first = await plugin.write("order", order("1"))
    assert first["order"]["total"]["amount"] == "8998200"
    async with _service(app) as client:
        await client.post("/_control", json={"order_total_delta": 100})
        second = await plugin.write("order", order("2"))
        assert second["order"]["total"]["amount"] == "8998300"
        state = (await client.get("/_state")).json()
    assert [o["external_ref"]["id"] for o in state["orders"]] == ["1", "2"]
    assert ["POST", "/orders"] in state["requests"]


async def test_emit_signed_events(config: dict[str, Any], httpx_mock: HTTPXMock) -> None:
    app = create_app(OneCConnector(config).jwks(), extended=True)
    plugin = _plugin(config, app)
    (cp,) = await plugin.read("counterparty", {})
    created = await plugin.write(
        "order",
        {
            "organization_id": ORG,
            "counterparty_id": cp["id"],
            "currency": "RUB",
            "external_ref": {"system": "bitrix24", "id": "55"},
            "lines": [
                {
                    "product_id": P1,
                    "quantity": "1",
                    "unit_price": {"amount": "100", "currency": "RUB"},
                }
            ],
        },
    )
    received: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(200, json={"accepted": True})

    httpx_mock.add_callback(accept, url=RECEIVER, is_reusable=True)
    secret = config["webhooks"]["webhook_secret"]
    async with _service(app) as client:
        for body in (
            {"event_type": "stock.updated", "product_id": P2, "warehouse_id": W1},
            {"event_type": "price.updated", "product_id": P2, "price": None},
            {"event_type": "product.updated", "product_id": P3},
            {
                "event_type": "order.status_changed",
                "order_id": created["order"]["id"],
                "to_status": "confirmed",
            },
            {"event_type": "prices.bulk_updated"},
        ):
            reply = await client.post(
                "/_emit", json={"target_url": RECEIVER, "secret": secret, **body}
            )
            assert reply.json()["status"] == 200
        state = (await client.get("/_state")).json()
    assert state["orders"][0]["status"] == "confirmed"

    connector = OneCConnector(config)
    events = [await connector.on_webhook(dict(r.headers), r.content) for r in received]
    assert isinstance(events[0], StockUpdated) and str(events[0].data.available) == "-3"
    assert events[1].data.price is None  # type: ignore[union-attr]
    status = events[3]
    assert isinstance(status, OrderStatusChanged)
    assert status.data.status_1c == "Согласован"
    assert status.data.external_ref is not None and status.data.external_ref.id == "55"
    assert json.loads(received[2].content)["data"]["id"] == P3
    bulk = events[4]
    assert isinstance(bulk, PricesBulkUpdated)
    assert bulk.data.effective_at is None


async def test_control_stock_upsert_and_zero_rows(
    config: dict[str, Any], httpx_mock: HTTPXMock
) -> None:
    app = create_app(OneCConnector(config).jwks(), extended=True)
    plugin = _plugin(config, app)
    received: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(200)

    httpx_mock.add_callback(accept, url=RECEIVER)
    zero = {"product_id": P1, "warehouse_id": W2, "on_hand": 0, "reserved": 0, "available": 0}
    changed = {"product_id": P1, "warehouse_id": W1, "on_hand": 4, "reserved": 1, "available": 3}
    async with _service(app) as client:
        await client.post("/_control", json={"stock": [zero, changed]})
        rows = {r["warehouse_id"]: r for r in await plugin.read("stock", {"product_ids": P1})}
        # Нулевая пара не выводится; изменённая — заменена, а не задвоена.
        assert set(rows) == {W1, W4}
        assert rows[W1]["available"] == "3"
        reply = await client.post(
            "/_emit",
            json={
                "target_url": RECEIVER,
                "secret": config["webhooks"]["webhook_secret"],
                "event_type": "stock.updated",
                "product_id": P1,
                "warehouse_id": W2,
            },
        )
    assert reply.json()["status"] == 200
    (event,) = [
        await OneCConnector(config).on_webhook(dict(r.headers), r.content) for r in received
    ]
    assert isinstance(event, StockUpdated) and event.data.on_hand == 0


async def test_auth_scheme_like_platform(config: dict[str, Any]) -> None:
    """``Bearer`` отклоняет «платформа» (401 без тела), остальное доходит до расширения."""
    connector = OneCConnector(config)
    token = connector._signer.get_headers()["Authorization"].partition(" ")[2]
    async with _service(create_app(connector.jwks())) as http:
        for scheme, status in (("bearer", 200), ("BEARER", 200), ("Bearer", 401)):
            headers = {"Authorization": f"{scheme} {token}"}
            response = await http.get("/system/info", headers=headers)
            assert response.status_code == status, scheme
    assert response.content == b""
    assert response.headers["WWW-Authenticate"].startswith("Basic")
