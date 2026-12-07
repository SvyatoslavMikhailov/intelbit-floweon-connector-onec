"""Контрактные тесты плагина ядра: ``OneCPlugin`` read/write ↔ мок интеграционного API 1С.

Запуск: uv run pytest -m contract -v
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import jwt
import pytest
from mock_onec_server.main import ORG, PRICE_TYPE, PRODUCTS, WAREHOUSE, create_app

from intelbit_floweon_connector_onec import OneCApiError, OneCConnector
from intelbit_floweon_connector_onec.plugin import OneCPlugin

pytestmark = pytest.mark.contract

COUNTERPARTY = "0f000000-0000-4000-8000-000000000001"


@pytest.fixture
def plugin(config: dict[str, Any]) -> OneCPlugin:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    app = create_app(OneCConnector(config).jwks())
    return OneCPlugin(config, _transport=httpx.ASGITransport(app=app))


def _order_data(deal: str = "1842") -> dict[str, Any]:
    return {
        "organization_id": ORG,
        "counterparty_id": COUNTERPARTY,
        "warehouse_id": WAREHOUSE,
        "currency": "RUB",
        "external_ref": {"system": "bitrix24", "id": deal},
        "lines": [
            {
                "product_id": PRODUCTS[0],
                "quantity": "2",
                "unit_price": {"amount": "49990", "currency": "RUB"},
            }
        ],
    }


async def test_reference_entities(plugin: OneCPlugin) -> None:
    assert [o["id"] for o in await plugin.read("organization", {})] == [ORG]
    assert (await plugin.read("warehouse", {}))[0]["id"] == WAREHOUSE
    assert (await plugin.read("price_type", {}))[0]["id"] == PRICE_TYPE


async def test_products_prices_stock(plugin: OneCPlugin) -> None:
    assert [p["id"] for p in await plugin.read("product", {"limit": 2})] == PRODUCTS
    assert [p["id"] for p in await plugin.read("product", {"ids": PRODUCTS[1:]})] == PRODUCTS[1:]
    (one,) = await plugin.read("product", {"id": PRODUCTS[0]})
    assert one["unit"]["name"] == "шт"
    prices = await plugin.read("price", {"price_type_id": PRICE_TYPE})
    assert prices[0]["price"] == {"amount": "100000", "currency": "RUB"}
    stock = await plugin.read("stock", {"warehouse_ids": WAREHOUSE})
    assert stock[0]["available"] == "7.5"


async def test_counterparty_and_order_write(plugin: OneCPlugin) -> None:
    found = await plugin.read("counterparty", {"country": "RU", "tax_id": "7700000001"})
    assert [c["id"] for c in found] == [COUNTERPARTY]

    created = await plugin.write(
        "counterparty",
        {
            "name": "Новый клиент",
            "legal_form": "individual_entrepreneur",
            "tax_identity": {"country": "RU", "tax_id": "770000000001"},
        },
    )
    assert created["created"] is True

    first = await plugin.write("order", _order_data())
    assert first["created"] is True
    again = await plugin.write("order", _order_data())
    assert again["order"]["id"] == first["order"]["id"]
    (by_ref,) = await plugin.read("order", {"external_system": "bitrix24", "external_id": "1842"})
    assert by_ref["id"] == first["order"]["id"]


async def test_jwks_entity_verifies_token(plugin: OneCPlugin) -> None:
    (jwks,) = await plugin.read("jwks", {})
    token = plugin._connector._signer.get_headers()["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(
        token,
        jwt.PyJWK(jwks["keys"][0]),
        algorithms=["RS256"],
        audience="intelbit-1c-integration",
    )
    assert claims["scope"] == "integration.sync"


class _SlowPages(httpx.AsyncBaseTransport):
    """Мок с задержкой страниц выгрузки: параллельный короткий вызов успевает закончиться."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner
        self.shared_pool_seen = False
        self.plugin: OneCPlugin | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.params.get("limit") == "1":
            await asyncio.sleep(0.05)
        # Вызов плагина идёт через свою сессию: общий пул коннектора не создаётся вовсе.
        if self.plugin is not None and self.plugin._connector._api._client is not None:
            self.shared_pool_seen = True
        return await self._inner.handle_async_request(request)


async def test_parallel_calls_do_not_share_pool(config: dict[str, Any]) -> None:
    # SDK 0.3: несколько вызовов плагина параллельно в одном event loop. Если бы они делили
    # пул, короткий вызов закрыл бы его под идущей выгрузкой соседнего.
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    app = create_app(OneCConnector(config).jwks())
    transport = _SlowPages(httpx.ASGITransport(app=app))
    plugin = OneCPlugin(config, _transport=transport)
    transport.plugin = plugin
    products, warehouses = await asyncio.gather(
        plugin.read("product", {"limit": 1}), plugin.read("warehouse", {})
    )
    assert [p["id"] for p in products] == PRODUCTS
    assert warehouses[0]["id"] == WAREHOUSE
    assert not transport.shared_pool_seen


async def test_sessions_are_independent(config: dict[str, Any]) -> None:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    app = create_app(OneCConnector(config).jwks())
    connector = OneCConnector(config, _transport=httpx.ASGITransport(app=app))
    async with connector.session() as a, connector.session() as b:
        await a.list_warehouses()
        await b.list_warehouses()
        assert a._api._client is not None and b._api._client is not None
        assert a._api._client is not b._api._client
        await a._api.aclose()
        assert not b._api._client.is_closed
        assert await b.list_warehouses()
    assert b._api._client is None and connector._api._client is None


def test_calls_from_different_event_loops(plugin: OneCPlugin) -> None:
    # Пул не переживает вызов: следующий вызов в другом loop не наследует чужие соединения.
    assert asyncio.run(plugin.read("warehouse", {}))[0]["id"] == WAREHOUSE
    assert asyncio.run(plugin.read("product", {"id": PRODUCTS[0]}))[0]["id"] == PRODUCTS[0]
    with pytest.raises(OneCApiError):
        asyncio.run(plugin.read("product", {"id": "0e000000-0000-4000-8000-0000000000ff"}))


async def test_engine_service_keys_are_dropped(config: dict[str, Any]) -> None:
    # Движок Фловеона кладёт в запись шага служебные ключи (_idempotency_key, _mode): плагин
    # их отбрасывает, а ключ идемпотентности 1С остаётся производным (по external_ref).
    from floweon_sdk.entrypoint import PluginEntrypoint

    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    app = create_app(OneCConnector(config).jwks())
    entry = PluginEntrypoint("intelbit_floweon_connector_onec.plugin:OneCPlugin", config)
    entry._connector = OneCPlugin(config, _transport=httpx.ASGITransport(app=app))
    data = {**_order_data("77"), "_idempotency_key": "instance-1:write-order", "_mode": "create"}
    first = await entry.write({"_entity": "order", "_data": data})
    assert first.get("created") is True, first
    data["_idempotency_key"] = "instance-2:write-order"
    again = await entry.write({"_entity": "order", "_data": data})
    assert again["order"]["id"] == first["order"]["id"]
    keys = {
        h.get("idempotency-key") for m, p, h in app.state.requests if (m, p) == ("POST", "/orders")
    }
    assert len(keys) == 1
