"""Приём событий 1С: HMAC-SHA256 подписи, окно времени, разбор конверта, dedup через Redis."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import time
from collections.abc import Mapping
from typing import Any

from pydantic import TypeAdapter, ValidationError

from intelbit_floweon_connector_onec.exceptions import ConfigurationError
from intelbit_floweon_connector_onec.models import IntegrationEvent

# Минимальная длина общего секрета HMAC: короче — подбирается/угадывается.
MIN_SECRET_LENGTH = 16

SUPPORTED_EVENTS = frozenset(
    [
        "product.updated",
        "price.updated",
        "prices.bulk_updated",
        "stock.updated",
        "order.status_changed",
    ]
)

_EVENT_ADAPTER: TypeAdapter[IntegrationEvent] = TypeAdapter(IntegrationEvent)


class WebhookSignatureError(ValueError):
    """Неверная подпись или окно времени — приёмник отвечает 401."""


class WebhookPayloadError(ValueError):
    """Тело или заголовки события не по контракту — приёмник отвечает 400."""


def _dedup_key(event_id: str) -> str:
    if not event_id:
        raise ValueError("Пустой event_id")
    return f"webhook:dedup:{event_id}"


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _header(headers: Mapping[str, str], name: str) -> str:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return ""


class OneCWebhookReceiver:
    """Проверка и разбор входящих событий интеграционного API 1С."""

    def __init__(self, config: dict[str, Any]) -> None:
        secret = config.get("webhook_secret")
        if not isinstance(secret, str) or not secret.strip():
            raise ConfigurationError(
                "Не задан webhooks.webhook_secret (обязателен при webhooks.enabled=true)"
            )
        if len(secret) < MIN_SECRET_LENGTH:
            # Длину называем, значение — никогда.
            raise ConfigurationError(f"webhooks.webhook_secret короче {MIN_SECRET_LENGTH} символов")
        self._secret: str = secret
        self._replay_window: int = int(config.get("replay_window_sec", 300))

    def verify_signature(self, headers: Mapping[str, str], body: bytes) -> None:
        """Проверить X-Signature: t=<unix>,v1=<hex>.

        Поднимает WebhookSignatureError при неверной подписи или replay-атаке.
        """
        sig_header = _header(headers, "X-Signature")
        if not sig_header:
            raise WebhookSignatureError("Заголовок X-Signature отсутствует")

        parts: dict[str, str] = {}
        for chunk in sig_header.split(","):
            k, _, v = chunk.partition("=")
            parts[k.strip()] = v.strip()

        timestamp_str = parts.get("t", "")
        v1 = parts.get("v1", "")
        if not timestamp_str or not v1:
            raise WebhookSignatureError("X-Signature: отсутствует t или v1")

        try:
            timestamp = int(timestamp_str)
        except ValueError as exc:
            raise WebhookSignatureError("X-Signature: t не является целым числом") from exc

        now = int(time.time())
        if abs(now - timestamp) > self._replay_window:
            raise WebhookSignatureError(
                f"Replay-атака: разница времени {abs(now - timestamp)}s > {self._replay_window}s"
            )

        payload = f"{timestamp_str}.".encode() + body
        expected = hmac.new(self._secret.encode(), payload, hashlib.sha256).hexdigest()
        # Байты, не str: compare_digest на не-ASCII строке падает TypeError (500 вместо 401).
        if not hmac.compare_digest(expected.encode(), v1.encode()):
            raise WebhookSignatureError("X-Signature: неверный HMAC-SHA256")

    async def claim(self, event_id: str, redis_client: Any) -> bool:
        """Занять событие через Redis SET NX: True — новое, False — дубликат.

        Ключ — ``event_id`` из тела (оно под подписью, заголовки — нет). Клиент Redis — синхронный
        или ``redis.asyncio``. Обработка упала — вызвать ``release``, иначе повтор доставки из 1С
        отсечётся как дубликат и событие потеряется.
        """
        result = await _maybe_await(redis_client.set(_dedup_key(event_id), "1", nx=True, ex=86400))
        return bool(result)

    async def release(self, event_id: str, redis_client: Any) -> None:
        """Снять отметку события после неудачной обработки: 1С повторит доставку."""
        await _maybe_await(redis_client.delete(_dedup_key(event_id)))

    def parse_event(self, headers: Mapping[str, str], body: bytes) -> IntegrationEvent:
        """Разобрать конверт события; ``X-Event-Id`` и ``X-Event-Type`` должны совпасть с телом."""
        try:
            event = _EVENT_ADAPTER.validate_json(body)
        except ValidationError as exc:
            raise WebhookPayloadError(
                f"Событие не по контракту: {exc.error_count()} ошибок"
            ) from exc
        if _header(headers, "X-Event-Id") != event.event_id:
            raise WebhookPayloadError("X-Event-Id не совпадает с event_id тела")
        if _header(headers, "X-Event-Type") != event.event_type:
            raise WebhookPayloadError("X-Event-Type не совпадает с event_type тела")
        return event
