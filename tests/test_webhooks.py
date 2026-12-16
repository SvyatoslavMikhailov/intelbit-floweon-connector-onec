"""OneCWebhookReceiver: HMAC, окно времени, dedup, конверт событий интеграционного API."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path

import fakeredis
import pytest
from conftest import WEBHOOK_SECRET as SECRET
from spec import assert_valid

from intelbit_floweon_connector_onec import ConfigurationError
from intelbit_floweon_connector_onec.models import (
    OrderStatusChanged,
    PricesBulkUpdated,
    PriceUpdated,
    ProductUpdated,
    StockUpdated,
)
from intelbit_floweon_connector_onec.webhooks import (
    OneCWebhookReceiver,
    WebhookPayloadError,
    WebhookSignatureError,
)

EVENTS = Path(__file__).parent / "fixtures" / "events"
SCHEMAS = {
    "product.updated": "EventProductUpdated",
    "price.updated": "EventPriceUpdated",
    "prices.bulk_updated": "EventPricesBulkUpdated",
    "stock.updated": "EventStockUpdated",
    "order.status_changed": "EventOrderStatusChanged",
}


def _make_receiver(**kwargs: object) -> OneCWebhookReceiver:
    config: dict[str, object] = {"webhook_secret": SECRET, "replay_window_sec": 300}
    config.update(kwargs)
    return OneCWebhookReceiver(config)


def _make_signature(body: bytes, timestamp: int | None = None) -> str:
    t = timestamp if timestamp is not None else int(time.time())
    payload = f"{t}.".encode() + body
    sig = hmac.new(SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def _event(name: str) -> tuple[bytes, dict[str, str]]:
    body = (EVENTS / f"{name}.json").read_bytes()
    data = json.loads(body)
    return body, {"X-Event-Id": data["event_id"], "X-Event-Type": data["event_type"]}


class TestVerifySignature:
    def test_valid_signature_passes(self) -> None:
        body = b'{"event_type": "stock.updated"}'
        _make_receiver().verify_signature({"X-Signature": _make_signature(body)}, body)

    def test_missing_header_raises(self) -> None:
        with pytest.raises(WebhookSignatureError, match="отсутствует"):
            _make_receiver().verify_signature({}, b"body")

    def test_wrong_hash_raises(self) -> None:
        t = int(time.time())
        with pytest.raises(WebhookSignatureError, match="HMAC"):
            _make_receiver().verify_signature({"X-Signature": f"t={t},v1=badhash"}, b"{}")

    @pytest.mark.parametrize("shift", [-600, 600])
    def test_outside_window(self, shift: int) -> None:
        body = b"{}"
        sig = _make_signature(body, timestamp=int(time.time()) + shift)
        with pytest.raises(WebhookSignatureError, match="Replay"):
            _make_receiver().verify_signature({"X-Signature": sig}, body)

    def test_lowercase_header_key_works(self) -> None:
        body = b"{}"
        _make_receiver().verify_signature({"x-signature": _make_signature(body)}, body)

    def test_non_ascii_signature_is_401_not_500(self) -> None:
        headers = {"X-Signature": f"t={int(time.time())},v1=ж"}
        with pytest.raises(WebhookSignatureError, match="HMAC"):
            _make_receiver().verify_signature(headers, b"{}")

    def test_invalid_timestamp_raises(self) -> None:
        with pytest.raises(WebhookSignatureError, match="целым"):
            _make_receiver().verify_signature({"X-Signature": "t=notanumber,v1=abc"}, b"body")


class TestSecret:
    @pytest.mark.parametrize("secret", [None, "   ", "short"])
    def test_bad_secret(self, secret: str | None) -> None:
        with pytest.raises(ConfigurationError, match="webhook_secret"):
            OneCWebhookReceiver({"webhook_secret": secret})


class TestDeduplicate:
    @pytest.mark.parametrize("redis_cls", [fakeredis.FakeRedis, fakeredis.FakeAsyncRedis])
    async def test_first_then_duplicate(self, redis_cls: type) -> None:
        redis = redis_cls()
        receiver = _make_receiver()
        assert await receiver.claim("evt-1", redis) is True
        assert await receiver.claim("evt-1", redis) is False
        assert await receiver.claim("evt-2", redis) is True

    @pytest.mark.parametrize("redis_cls", [fakeredis.FakeRedis, fakeredis.FakeAsyncRedis])
    async def test_release_lets_redelivery_through(self, redis_cls: type) -> None:
        redis = redis_cls()
        receiver = _make_receiver()
        assert await receiver.claim("evt-1", redis) is True
        await receiver.release("evt-1", redis)  # обработка упала
        assert await receiver.claim("evt-1", redis) is True

    async def test_empty_event_id(self) -> None:
        with pytest.raises(ValueError):
            await _make_receiver().claim("", fakeredis.FakeRedis())


class TestParseEvent:
    @pytest.mark.parametrize(
        ("name", "model"),
        [
            ("product_updated", ProductUpdated),
            ("price_updated", PriceUpdated),
            ("price_removed", PriceUpdated),
            ("prices_bulk_updated", PricesBulkUpdated),
            ("stock_updated", StockUpdated),
            ("order_status_changed", OrderStatusChanged),
        ],
    )
    def test_fixture_matches_contract_and_parses(self, name: str, model: type) -> None:
        body, headers = _event(name)
        data = json.loads(body)
        assert_valid(SCHEMAS[data["event_type"]], data)
        event = _make_receiver().parse_event(headers, body)
        assert isinstance(event, model)
        assert event.source.infobase_id == data["source"]["infobase_id"]

    def test_price_removed_is_none(self) -> None:
        body, headers = _event("price_removed")
        event = _make_receiver().parse_event(headers, body)
        assert isinstance(event, PriceUpdated)
        assert event.data.price is None

    def test_bulk_effective_at_required(self) -> None:
        """``effective_at`` обязателен ключом (null — уже действует): без него — не по контракту."""
        body, headers = _event("prices_bulk_updated")
        data = json.loads(body)
        del data["data"]["effective_at"]
        with pytest.raises(WebhookPayloadError, match="не по контракту"):
            _make_receiver().parse_event(headers, json.dumps(data).encode())

    def test_header_id_mismatch(self) -> None:
        body, headers = _event("stock_updated")
        headers["X-Event-Id"] = "bbbbbbbb-0000-4000-8000-000000000000"
        with pytest.raises(WebhookPayloadError, match="X-Event-Id"):
            _make_receiver().parse_event(headers, body)

    def test_header_type_mismatch(self) -> None:
        body, headers = _event("stock_updated")
        headers["X-Event-Type"] = "price.updated"
        with pytest.raises(WebhookPayloadError, match="X-Event-Type"):
            _make_receiver().parse_event(headers, body)

    def test_unknown_event_type(self) -> None:
        body, headers = _event("stock_updated")
        data = json.loads(body)
        data["event_type"] = "catalog.updated"
        with pytest.raises(WebhookPayloadError, match="не по контракту"):
            _make_receiver().parse_event(headers, json.dumps(data).encode())

    def test_invalid_json(self) -> None:
        with pytest.raises(WebhookPayloadError):
            _make_receiver().parse_event({}, b"not json {{{")
