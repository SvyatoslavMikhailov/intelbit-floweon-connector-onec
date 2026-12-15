"""Контрактные тесты: коннектор ↔ мок интеграционного API 1С.

Мок проверяет токен и тела запросов коннектора схемами ``contracts/integration/openapi.yaml``
и свои ответы — теми же схемами. Тест проходит, только если обе стороны говорят по контракту.

Запуск: uv run pytest -m contract -v
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from mock_onec_server.main import ORG, PRICE_TYPE, PRODUCTS, WAREHOUSE, create_app

from intelbit_floweon_connector_onec import (
    CounterpartyCreate,
    ExternalRef,
    Money,
    OneCApiError,
    OneCConnector,
    OrderCreate,
    OrderLineCreate,
    TaxIdentity,
)
from intelbit_floweon_connector_onec.connector import order_idempotency_key
from intelbit_floweon_connector_onec.models import LegalForm

pytestmark = pytest.mark.contract

ROOT = Path(__file__).parent.parent.parent


@pytest.fixture
async def setup(config: dict[str, Any]) -> AsyncIterator[tuple[OneCConnector, Any]]:
    # Мок отвечает от корня: путь публикации 1С (/hs/…/v1) задаёт администратор, не контракт.
    config["api"]["base_url"] = "http://1c.test"
    config["api"]["allow_insecure_http"] = True
    probe = OneCConnector(config)
    app = create_app(probe.jwks())
    async with OneCConnector(config, _transport=httpx.ASGITransport(app=app)) as connector:
        yield connector, app


def _order(deal: str = "1842", qty: str = "2") -> OrderCreate:
    return OrderCreate(
        organization_id=ORG,
        counterparty_id="0f000000-0000-4000-8000-000000000001",
        warehouse_id=WAREHOUSE,
        currency="RUB",
        external_ref=ExternalRef(system="bitrix24", id=deal),
        lines=[
            OrderLineCreate(
                product_id=PRODUCTS[0],
                quantity=Decimal(qty),
                unit_price=Money.from_decimal(Decimal("499.90"), "RUB"),
            )
        ],
    )


async def test_reference_data(setup: tuple[OneCConnector, Any]) -> None:
    connector, _ = setup
    assert [o.id for o in await connector.list_organizations()] == [ORG]
    assert (await connector.list_warehouses())[0].wholesale is True
    assert (await connector.list_price_types())[0].currency == "RUB"


async def test_products_full_export_by_cursor(setup: tuple[OneCConnector, Any]) -> None:
    connector, app = setup
    ids = [p.id async for p in connector.iter_products(limit=2)]
    assert ids == PRODUCTS
    pages = [r for r in app.state.requests if r[1] == "/products"]
    assert len(pages) == 2, "три товара при limit=2 — две страницы"


async def test_products_by_ids_and_one(setup: tuple[OneCConnector, Any]) -> None:
    connector, _ = setup
    assert [p.id for p in await connector.get_products(PRODUCTS[1:])] == PRODUCTS[1:]
    assert (await connector.get_product(PRODUCTS[0])).unit.name == "шт"
    with pytest.raises(OneCApiError) as info:
        await connector.get_product("0e000000-0000-4000-8000-0000000000ff")
    assert info.value.code == "not_found"


async def test_prices_and_stock(setup: tuple[OneCConnector, Any]) -> None:
    connector, _ = setup
    prices = [p async for p in connector.iter_prices(PRICE_TYPE)]
    assert prices[0].price.to_decimal() == Decimal("1000.00")
    stock = [s async for s in connector.iter_stock(warehouse_ids=[WAREHOUSE])]
    assert stock[0].available == Decimal("7.5")


async def test_counterparty_found_or_created(setup: tuple[OneCConnector, Any]) -> None:
    connector, _ = setup
    existing = CounterpartyCreate(
        name="Кибертех",
        legal_form=LegalForm.legal_entity,
        tax_identity=TaxIdentity(country="RU", tax_id="7700000001", kpp="770001001"),
    )
    assert (await connector.find_or_create_counterparty(existing)).created is False
    new = CounterpartyCreate(
        name="Новый клиент",
        legal_form=LegalForm.individual_entrepreneur,
        tax_identity=TaxIdentity(country="RU", tax_id="770000000001"),
    )
    created = await connector.find_or_create_counterparty(new)
    assert created.created is True
    found = await connector.find_counterparties(new.tax_identity)
    assert [c.id for c in found] == [created.counterparty.id]
    # Повтор того же шага (тот же производный ключ, то же тело) — сохранённый ответ, без дубля.
    again = await connector.find_or_create_counterparty(new)
    assert (again.created, again.counterparty.id) == (True, created.counterparty.id)


async def test_order_created_once(setup: tuple[OneCConnector, Any]) -> None:
    connector, app = setup
    first = await connector.create_order(_order())
    assert first.created is True
    assert first.order.status.value == "draft"
    assert first.order.total.to_decimal() == Decimal("999.80")
    post = next(r for r in app.state.requests if r[0] == "POST")
    assert post[2]["idempotency-key"] == order_idempotency_key(_order())

    # Повтор шага с тем же телом — тот же заказ из хранилища идемпотентности.
    replay = await connector.create_order(_order())
    assert replay.order.id == first.order.id

    # Сделку изменили и шаг повторили: тело другое — ключ новый → duplicate_external_ref,
    # коннектор отдаёт существующий заказ, второй документ не создаётся.
    changed = await connector.create_order(_order(qty="3"))
    assert (changed.created, changed.order.id) == (False, first.order.id)

    # Явный ключ вызывающего с другим телом — 1С отвергает (conflict), коннектор не маскирует.
    with pytest.raises(OneCApiError) as info:
        await connector.create_order(
            _order(qty="5"), idempotency_key=order_idempotency_key(_order())
        )
    assert info.value.code == "conflict"

    assert [o.id for o in await connector.find_orders(_order().external_ref)] == [first.order.id]


async def test_retry_after_short_outage(setup: tuple[OneCConnector, Any]) -> None:
    connector, app = setup
    connector._api._sleep = _no_sleep  # type: ignore[method-assign]
    app.state.fail_next = [(503, 1)]
    assert await connector.list_warehouses()


async def test_api_disabled_is_reported(setup: tuple[OneCConnector, Any]) -> None:
    connector, app = setup
    app.state.fail_next = [(503, 300)]
    with pytest.raises(OneCApiError) as info:
        await connector.list_warehouses()
    assert (info.value.code, info.value.retry_after) == ("upstream_unavailable", 300)


async def test_foreign_token_rejected(config: dict[str, Any]) -> None:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    app = create_app(OneCConnector(config).jwks())
    other = {**config, "auth": {**config["auth"], "issuer": "https://portal.test"}}
    async with OneCConnector(other, _transport=httpx.ASGITransport(app=app)) as connector:
        with pytest.raises(OneCApiError) as info:
            await connector.list_warehouses()
    assert info.value.code == "unauthenticated"


def test_vendored_contract_matches_source() -> None:
    """Копия контракта не правится руками: хеш совпадает с записанным в SOURCE.md."""
    source = (ROOT / "contracts" / "integration" / "SOURCE.md").read_text(encoding="utf-8")
    match = re.search(r"sha256: `([0-9a-f]{64})`", source)
    assert match, "в SOURCE.md нет sha256"
    actual = hashlib.sha256((ROOT / "contracts" / "integration" / "openapi.yaml").read_bytes())
    assert actual.hexdigest() == match.group(1)


async def _no_sleep(_: float) -> None:
    return None


def test_spec_validator_is_not_vacuous() -> None:
    """Проверка схемами реально ловит расхождения — иначе зелёные тесты ничего не значат."""
    from spec import errors

    assert errors("Order", {})
    assert errors("Money", {"amount": "1.5", "currency": "RUB"})
    assert errors("Problem", {"type": "x", "title": "t", "status": 409, "code": "duplicate"})
    assert not errors("Money", {"amount": "150", "currency": "RUB"})


async def test_request_off_contract_rejected(setup: tuple[OneCConnector, Any]) -> None:
    connector, _ = setup
    with pytest.raises(OneCApiError) as info:
        await connector._api.post("/orders", {"lines": []}, order_idempotency_key(_order()))
    assert (info.value.status, info.value.code) == (400, "invalid_request")
