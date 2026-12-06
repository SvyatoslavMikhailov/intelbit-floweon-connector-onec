"""Исключения коннектора 1С."""

from __future__ import annotations

from typing import Any


def config_flag(value: Any, default: bool) -> bool:
    """Булево из конфига: после подстановки ``${ENV}`` в пресете значения приходят строками."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)


class ConfigurationError(ValueError):
    """Конфигурация коннектора неполна или небезопасна (fail-closed при инициализации).

    Сообщение содержит только имена ключей — значения секретов в него не попадают.
    """


class OneCApiError(Exception):
    """Ошибка интеграционного API 1С: ответ Problem (RFC 7807) или сбой транспорта.

    ``code`` — код из контракта (``invalid_request``, ``conflict``, …); для сбоя без ответа
    1С — ``transport_error`` (``status = 0``), для тела не по контракту — ``bad_response``.
    ``retry_after`` — секунды из ``Retry-After``, если 1С его прислала: повторять операцию
    позже решает вызывающий (шаг workflow), коннектор так долго не ждёт.
    """

    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        detail: str = "",
        extensions: dict[str, Any] | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(f"1C API {status} [{code}]: {title}" + (f" — {detail}" if detail else ""))
        self.status = status
        self.code = code
        self.title = title
        self.detail = detail
        self.extensions: dict[str, Any] = extensions or {}
        self.retry_after = retry_after

    @property
    def status_code(self) -> int:
        """HTTP-статус под именем, по которому PluginEntrypoint SDK узнаёт 5xx и 429."""
        return self.status

    @property
    def retryable(self) -> bool:
        """Повтор той же операции (с тем же ключом идемпотентности) имеет смысл."""
        return self.status == 0 or self.status in (408, 429) or self.status >= 500
