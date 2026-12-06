"""OneCConnector: производные ключи идемпотентности, fail-closed конфига, модели тела."""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError
from pytest_httpx import HTTPXMock

from intelbit_floweon_connector_onec import (
    ConfigurationError,
    CounterpartyCreate,
    ExternalRef,
    Money,
    OneCApiError,
    OneCConnector,
    OrderCreate,
    OrderLineCreate,
    TaxIdentity,
    WebhookSignatureError,
)
from intelbit_floweon_connector_onec.connector import (
    counterparty_idempotency_key,
    order_idempotency_key,
)


def _order(deal: str = "1842", qty: str = "2") -> OrderCreate:
    return OrderCreate(
        organization_id="0a000000-0000-4000-8000-000000000001",
        counterparty_id="0f000000-0000-4000-8000-000000000001",
        currency="RUB",
        external_ref=ExternalRef(system="bitrix24", id=deal),
        lines=[
            OrderLineCreate(
                product_id="0e000000-0000-4000-8000-000000000001",
                quantity=Decimal(qty),
                unit_price=Money(amount="49990", currency="RUB"),
            )
        ],
    )


def _counterparty(name: str = "Кибертех", kpp: str = "770001001") -> CounterpartyCreate:
    return CounterpartyCreate(
        name=name,
        legal_form="legal_entity",
        tax_identity=TaxIdentity(country="RU", tax_id="7700000001", kpp=kpp),
    )


class TestIdempotencyKeys:
    def test_order_key_stable(self) -> None:
        assert order_idempotency_key(_order()) == order_idempotency_key(_order())

    def test_order_key_changes_with_deal_and_body(self) -> None:
        base = order_idempotency_key(_order())
        assert base != order_idempotency_key(_order(deal="1843"))
        assert base != order_idempotency_key(_order(qty="3"))

    def test_order_key_fixed_value(self) -> None:
        # Значение закреплено: смена пространства имён UUID v5 или сериализации тела сломала бы
        # повторы операций, начатых до обновления коннектора.
        assert order_idempotency_key(_order()) == "348f5d67-ccef-562a-9957-817c8a0ff453"

    def test_counterparty_key_changes_with_kpp_and_body(self) -> None:
        base = counterparty_idempotency_key(_counterparty())
        assert base == counterparty_idempotency_key(_counterparty())
        assert base != counterparty_idempotency_key(_counterparty(kpp="770002001"))
        assert base != counterparty_idempotency_key(_counterparty(name="Кибертех-2"))


class TestConfig:
    def test_full_config_ok(self, config: dict[str, Any]) -> None:
        assert OneCConnector(config).jwks()["keys"]

    @pytest.mark.parametrize("section", ["api", "auth"])
    def test_section_required(self, config: dict[str, Any], section: str) -> None:
        broken = copy.deepcopy(config)
        del broken[section]
        with pytest.raises(ConfigurationError):
            OneCConnector(broken)

    def test_webhooks_secret_required(self, config: dict[str, Any]) -> None:
        broken = copy.deepcopy(config)
        broken["webhooks"] = {}
        with pytest.raises(ConfigurationError, match="webhook_secret"):
            OneCConnector(broken)

    @pytest.mark.parametrize("flag", [False, "false"])
    async def test_webhooks_disabled_rejects(self, config: dict[str, Any], flag: object) -> None:
        cfg = copy.deepcopy(config)
        cfg["webhooks"] = {"enabled": flag}
        with pytest.raises(WebhookSignatureError, match="выключен"):
            await OneCConnector(cfg).on_webhook({}, b"{}")


BASE = "https://1c.test/hs/intelbit-1c-integration/v1"


class TestIds:
    @pytest.mark.parametrize("bad", ["x?limit=1", "../counterparties", "a/b", "", "{0e000000}"])
    async def test_path_id_must_be_uuid(
        self, config: dict[str, Any], bad: str, httpx_mock: HTTPXMock
    ) -> None:
        async with OneCConnector(config) as connector:
            for call in (connector.get_order, connector.get_product, connector.get_counterparty):
                with pytest.raises(ValueError, match="UUID"):
                    await call(bad)
            with pytest.raises(ValueError, match="UUID"):
                await connector.get_products(["0e000000-0000-4000-8000-000000000001", "a,b"])
        assert httpx_mock.get_requests() == []

    async def test_duplicate_with_bad_order_id(
        self, config: dict[str, Any], httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            status_code=409,
            json={
                "type": "about:blank",
                "title": "duplicate",
                "status": 409,
                "code": "duplicate_external_ref",
                "extensions": {"order_id": "../counterparties"},
            },
        )
        async with OneCConnector(config) as connector:
            with pytest.raises(OneCApiError) as info:
                await connector.create_order(_order())
        assert info.value.code == "bad_response"
        assert len(httpx_mock.get_requests()) == 1


class TestPages:
    async def test_cursor_cycle_detected(
        self, config: dict[str, Any], httpx_mock: HTTPXMock
    ) -> None:
        for cursor in ("A", "B", "A"):
            httpx_mock.add_response(json={"items": [], "next_cursor": cursor})
        async with OneCConnector(config) as connector:
            with pytest.raises(OneCApiError, match="next_cursor"):
                _ = [p async for p in connector.iter_products()]
        assert len(httpx_mock.get_requests()) == 3


class TestMoney:
    @pytest.mark.parametrize("value", ["Infinity", "-Infinity", "NaN"])
    def test_not_finite(self, value: str) -> None:
        with pytest.raises(ValueError, match="конечным"):
            Money.from_decimal(Decimal(value), "RUB")

    def test_from_decimal(self) -> None:
        assert Money.from_decimal(Decimal("499.90"), "RUB").amount == "49990"
        assert Money(amount="-150", currency="RUB").to_decimal() == Decimal("-1.50")

    def test_no_silent_rounding(self) -> None:
        with pytest.raises(ValueError, match="минорные"):
            Money.from_decimal(Decimal("0.001"), "RUB")

    def test_amount_pattern(self) -> None:
        with pytest.raises(ValidationError):
            Money(amount="1.5", currency="RUB")
