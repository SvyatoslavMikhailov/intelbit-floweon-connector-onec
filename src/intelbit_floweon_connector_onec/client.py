"""HTTP-клиент интеграционного API 1С (контракт ``contracts/integration/openapi.yaml``).

- Токен — на каждую попытку (``JwtSigner`` перевыпускает его сам), ключ идемпотентности —
  один на логическую операцию: его передаёт вызывающий, повторы идут с тем же ключом.
- Повтор — только сбой транспорта, 408, 429 и 5xx. ``Retry-After`` не больше
  ``max_retry_after_sec`` выжидается, больше — ошибка с ``retry_after`` вызывающему.
- Соединение ждём отдельно и недолго (``connect_timeout``): порт выключенной 1С может молчать, и
  полный ``timeout`` на каждую попытку не уложился бы в предел вызова плагина у ядра (30 с).
- Тело мутации сериализуется детерминированно: тот же ключ с другими байтами 1С отвергает (409).
- Одно HTTP-соединение (пул ``httpx.AsyncClient``) на клиента; закрывать — ``aclose()``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import ssl
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import httpx

from intelbit_floweon_connector_onec.auth import JwtSigner
from intelbit_floweon_connector_onec.exceptions import (
    ConfigurationError,
    OneCApiError,
    config_flag,
)

_USER_AGENT = "intelbit-floweon-connector-onec/0.6.0"
_MAX_ATTEMPTS = 5
# Порт молчит: столько ожиданий соединения на вызов (отказ соединения быстрый — ``_MAX_ATTEMPTS``).
_MAX_CONNECT_TIMEOUTS = 2
_BACKOFF_MAX_SEC = 8.0


def dumps_body(body: Mapping[str, Any]) -> bytes:
    """Детерминированный JSON: ключи по порядку, без пробелов, Decimal — числом."""
    return json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_json_default
    ).encode()


def _json_default(value: object) -> object:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("NaN и бесконечность не передаются числом JSON")
        if value == value.to_integral_value():
            return int(value)
        # Дробь уходит числом JSON через float: только если float передаёт её точно.
        as_float = float(value)
        if Decimal(repr(as_float)) != value:
            raise ValueError(f"Число {value} не передаётся числом JSON без потери точности")
        return as_float
    raise TypeError(f"Не сериализуется в JSON: {type(value).__name__}")


class IntegrationApiClient:
    """Async-клиент интеграционного API 1С: JWT, mTLS, повторы, разбор Problem."""

    def __init__(
        self,
        config: dict[str, Any],
        signer: JwtSigner,
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        base_url = str(config.get("base_url") or "").strip()
        if not base_url:
            raise ConfigurationError("Не задан обязательный ключ api.base_url")
        scheme = httpx.URL(base_url).scheme
        insecure_ok = config_flag(
            config.get("allow_insecure_http"), False, "api.allow_insecure_http"
        )
        if scheme != "https" and not (scheme == "http" and insecure_ok):
            # Токен по http уходит открытым текстом: http — только явно, для стенда и мока.
            raise ConfigurationError(
                "api.base_url должен быть https:// (http — только с api.allow_insecure_http)"
            )
        self._base_url = base_url.rstrip("/")
        self._timeout = httpx.Timeout(
            float(config.get("timeout", 30.0)), connect=float(config.get("connect_timeout", 5.0))
        )
        self._max_retry_after = float(config.get("max_retry_after_sec", 30))
        self._signer = signer
        self._transport = _transport
        cert, key = config.get("client_cert_path"), config.get("client_key_path")
        if bool(cert) != bool(key):
            raise ConfigurationError(
                "mTLS: api.client_cert_path и api.client_key_path задаются вместе"
            )
        ca = config.get("ca_bundle_path")
        try:
            self._ssl = ssl.create_default_context(cafile=str(ca) if ca else None)
            if cert and key:
                self._ssl.load_cert_chain(str(cert), str(key))
        except (OSError, ssl.SSLError) as exc:
            # Путь называем по ключу конфига, содержимое файлов — никогда.
            raise ConfigurationError(
                "mTLS: не читаются api.client_cert_path / api.client_key_path / api.ca_bundle_path"
            ) from exc
        self._sleep = asyncio.sleep
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport, verify=self._ssl
            )
        return self._client

    def fork(self) -> IntegrationApiClient:
        """Тот же конфиг, токен и TLS, но свой пул соединений — для параллельного вызова."""
        clone = copy.copy(self)
        clone._client = None
        return clone

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def get(
        self, path: str, params: Mapping[str, str] | None = None, *, retry: bool = True
    ) -> dict[str, Any]:
        """GET; ``retry=False`` — одна попытка (проверка здоровья укладывается в бюджет ядра)."""
        _, data = await self._request_with_status(
            "GET", path, params=params, attempts=_MAX_ATTEMPTS if retry else 1
        )
        return data

    async def post(
        self, path: str, body: Mapping[str, Any], idempotency_key: str
    ) -> tuple[int, dict[str, Any]]:
        """POST мутации; возвращает (статус, тело) — 200 и 201 у «найти или создать» различаются."""
        status, data = await self._request_with_status(
            "POST", path, content=dumps_body(body), idempotency_key=idempotency_key
        )
        return status, data

    async def _request_with_status(
        self,
        method: str,
        path: str,
        params: Mapping[str, str] | None = None,
        content: bytes | None = None,
        idempotency_key: str | None = None,
        attempts: int = _MAX_ATTEMPTS,
    ) -> tuple[int, dict[str, Any]]:
        last_error: OneCApiError | None = None
        connect_timeouts = 0
        for attempt in range(attempts):
            if attempt:
                delay = min(2.0 ** (attempt - 1), _BACKOFF_MAX_SEC)
                if last_error is not None and last_error.retry_after is not None:
                    delay = float(last_error.retry_after)
                await self._sleep(delay)
            headers = self._signer.get_headers()
            headers["Accept"] = "application/json"
            headers["User-Agent"] = _USER_AGENT
            if content is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            if idempotency_key is not None:
                headers["Idempotency-Key"] = idempotency_key
            try:
                response = await self._http().request(
                    method,
                    f"{self._base_url}{path}",
                    params=params,
                    content=content,
                    headers=headers,
                )
            except httpx.ConnectTimeout as exc:
                last_error = OneCApiError(0, "transport_error", type(exc).__name__, str(exc))
                # Соединения не было — запрос не отправлен. SDK считает повтор записи безопасным
                # по причине ConnectError, а любой таймаут — «результат неизвестен».
                last_error.__cause__ = httpx.ConnectError(str(exc))
                connect_timeouts += 1
                if connect_timeouts >= _MAX_CONNECT_TIMEOUTS:
                    raise last_error from last_error.__cause__
                continue
            except httpx.TransportError as exc:
                last_error = OneCApiError(0, "transport_error", type(exc).__name__, str(exc))
                # Причина видна SDK: ConnectError — запрос заведомо не дошёл до 1С.
                last_error.__cause__ = exc
                continue
            if response.status_code < 400:
                return response.status_code, _json_object(response)
            last_error = _problem(response)
            if not last_error.retryable:
                raise last_error
            if (
                last_error.retry_after is not None
                and last_error.retry_after > self._max_retry_after
            ):
                raise last_error
        assert last_error is not None
        raise last_error


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise OneCApiError(response.status_code, "bad_response", "Тело ответа не JSON") from exc
    if not isinstance(data, dict):
        raise OneCApiError(response.status_code, "bad_response", "Тело ответа не объект JSON")
    return data


def _problem(response: httpx.Response) -> OneCApiError:
    retry_after = _retry_after(response.headers.get("Retry-After"))
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("code"), str):
        return OneCApiError(
            response.status_code,
            "bad_response",
            f"HTTP {response.status_code} без Problem",
            retry_after=retry_after,
        )
    extensions = body.get("extensions")
    return OneCApiError(
        response.status_code,
        body["code"],
        str(body.get("title", "")),
        str(body.get("detail", "")),
        extensions if isinstance(extensions, dict) else None,
        retry_after,
    )


def _retry_after(value: str | None) -> int | None:
    # Контракт задаёт Retry-After секундами; HTTP-дату 1С не присылает.
    if value is None or not value.strip().isdigit():
        return None
    return int(value)
