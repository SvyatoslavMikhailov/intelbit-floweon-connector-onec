"""OneCPlugin через мост SDK (PluginEntrypoint): entry point, события, отказы данными."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import time
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from conftest import WEBHOOK_SECRET
from floweon_sdk.entrypoint import PluginEntrypoint
from pytest_httpx import HTTPXMock

from intelbit_floweon_connector_onec import ConfigurationError
from intelbit_floweon_connector_onec.plugin import OneCPlugin, event_name

TARGET = "intelbit_floweon_connector_onec.plugin:OneCPlugin"
EVENTS = Path(__file__).parent / "fixtures" / "events"


def _signed(body: bytes, **extra: str) -> dict[str, Any]:
    t = int(time.time())
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    headers = {"X-Signature": f"t={t},v1={sig}", **extra}
    return {"headers": headers, "body_b64": base64.b64encode(body).decode()}


def _event_payload(name: str) -> dict[str, Any]:
    body = (EVENTS / f"{name}.json").read_bytes()
    data = json.loads(body)
    return _signed(body, **{"X-Event-Id": data["event_id"], "X-Event-Type": data["event_type"]})


def test_entry_point_registered() -> None:
    (ep,) = [
        e for e in entry_points(group="floweon.connectors") if e.name == "intelbit.connector.onec"
    ]
    assert ep.value == TARGET


def test_config_fail_closed(config: dict[str, Any]) -> None:
    broken = copy.deepcopy(config)
    del broken["auth"]["issuer"]
    with pytest.raises(ConfigurationError, match=r"auth\.issuer"):
        OneCPlugin(broken)


class TestSubscribe:
    @pytest.mark.parametrize(
        ("name", "entity", "entity_id"),
        [
            ("product_updated", "product", "11111111-1111-4111-8111-111111111111"),
            ("prices_bulk_updated", "prices", "33333333-3333-4333-8333-333333333331"),
            ("stock_updated", "stock", None),
            ("order_status_changed", "order", None),
        ],
    )
    async def test_canonical_event(
        self, config: dict[str, Any], name: str, entity: str, entity_id: str | None
    ) -> None:
        entry = PluginEntrypoint(TARGET, config)
        result = await entry.subscribe(_event_payload(name))
        assert result["accepted"] is True
        event = result["event"]
        raw = json.loads((EVENTS / f"{name}.json").read_bytes())
        assert event["event"] == event_name(raw["event_type"]) == name
        assert event["idempotency_key"] == raw["event_id"]
        assert event["entity"] == entity
        if entity_id is not None:
            assert event["entity_id"] == entity_id
        assert event["data"]

    async def test_bad_signature_is_401(self, config: dict[str, Any]) -> None:
        payload = _event_payload("product_updated")
        payload["headers"]["X-Signature"] = f"t={int(time.time())},v1=00"
        result = await PluginEntrypoint(TARGET, config).subscribe(payload)
        assert (result["accepted"], result["status"]) == (False, 401)

    async def test_header_mismatch_is_400(self, config: dict[str, Any]) -> None:
        payload = _event_payload("product_updated")
        payload["headers"]["X-Event-Type"] = "stock.updated"
        result = await PluginEntrypoint(TARGET, config).subscribe(payload)
        assert (result["accepted"], result["status"]) == (False, 400)

    async def test_unknown_type_ignored_after_signature(self, config: dict[str, Any]) -> None:
        body = json.dumps({"event_id": "x", "event_type": "payment.received"}).encode()
        result = await PluginEntrypoint(TARGET, config).subscribe(_signed(body))
        assert result == {"accepted": True, "event": {"ignored": True, "event": "payment_received"}}
        # Без подписи неизвестный тип не проходит.
        unsigned = {"headers": {}, "body_b64": base64.b64encode(body).decode()}
        assert (await PluginEntrypoint(TARGET, config).subscribe(unsigned))["status"] == 401

    @pytest.mark.parametrize("event_type", ["", " ", "PRODUCT", "product."])
    async def test_malformed_type_not_ignored(
        self, config: dict[str, Any], event_type: str
    ) -> None:
        # Тип не по форме контракта — ошибка события (400), а не «новый тип» с ответом 200.
        body = json.dumps({"event_id": "x", "event_type": event_type}).encode()
        result = await PluginEntrypoint(TARGET, config).subscribe(_signed(body))
        assert (result["accepted"], result["status"]) == (False, 400)

    async def test_webhooks_disabled(self, config: dict[str, Any]) -> None:
        cfg = copy.deepcopy(config)
        cfg["webhooks"] = {"enabled": False}
        result = await PluginEntrypoint(TARGET, cfg).subscribe(_event_payload("product_updated"))
        assert (result["accepted"], result["status"]) == (False, 401)


class TestErrorsAsData:
    async def test_5xx_is_transient(self, config: dict[str, Any], httpx_mock: HTTPXMock) -> None:
        for _ in range(5):
            httpx_mock.add_response(
                status_code=503,
                json={"type": "about:blank", "title": "x", "status": 503, "code": "internal_error"},
            )
        entry = PluginEntrypoint(TARGET, config)
        entry._connector._connector._api._sleep = _no_sleep  # type: ignore[attr-defined]
        result = await entry.read({"_entity": "warehouse"})
        assert result["_error"]["type"] == "OneCApiError"
        assert result["_error"]["transient"] is True
        assert "internal_error" in result["_error"]["message"]

    async def test_business_refusal_not_transient(
        self, config: dict[str, Any], httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            status_code=422,
            json={"type": "about:blank", "title": "x", "status": 422, "code": "write_not_allowed"},
        )
        data = {
            "name": "Клиент",
            "legal_form": "legal_entity",
            "tax_identity": {"country": "RU", "tax_id": "7700000002"},
        }
        result = await PluginEntrypoint(TARGET, config).write(
            {"_entity": "counterparty", "_data": data}
        )
        assert result["_error"]["transient"] is False
        assert "write_not_allowed" in result["_error"]["message"]

    @pytest.mark.parametrize("limit", ["abc", 0, 501, True, "1.5"])
    async def test_bad_limit(self, config: dict[str, Any], limit: Any) -> None:
        params = {"limit": limit}
        result = await PluginEntrypoint(TARGET, config).read(
            {"_entity": "product", "_params": params}
        )
        assert result["_error"]["type"] == "ValueError"
        assert "limit" in result["_error"]["message"]

    async def test_limit_ignored_for_reference(
        self, config: dict[str, Any], httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json={"items": []})
        entry = PluginEntrypoint(TARGET, config)
        result = await entry.read({"_entity": "warehouse", "_params": {"limit": "abc"}})
        assert result == {"items": []}

    async def test_order_needs_id_or_ref(self, config: dict[str, Any]) -> None:
        result = await PluginEntrypoint(TARGET, config).read({"_entity": "order", "_params": {}})
        assert result["_error"]["type"] == "ValueError"
        assert "external_system" in result["_error"]["message"]

    async def test_unknown_entity(self, config: dict[str, Any]) -> None:
        result = await PluginEntrypoint(TARGET, config).read({"_entity": "invoice"})
        assert result["_error"]["type"] == "ValueError"


async def _no_sleep(_: float) -> None:
    return None
