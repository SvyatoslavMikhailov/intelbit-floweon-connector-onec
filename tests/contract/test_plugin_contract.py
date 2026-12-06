"""Контрактные тесты плагина ядра: ``OneCPlugin`` read/write ↔ мок интеграционного API 1С.

Запуск: uv run pytest -m contract -v
"""

from __future__ import annotations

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


async def test_pool_closed_after_each_call(plugin: OneCPlugin) -> None:
    # ADR-006 и новый event loop на вызов в PluginRunner: пул не переживает вызов.
    await plugin.read("warehouse", {})
    assert plugin._connector._api._client is None
    with pytest.raises(OneCApiError):
        await plugin.read("product", {"id": "0e000000-0000-4000-8000-0000000000ff"})
    assert plugin._connector._api._client is None
