"""Исключения коннектора 1С."""

from __future__ import annotations

from typing import Any

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def config_flag(value: Any, default: bool, name: str = "флаг") -> bool:
    """Булево из конфига: после подстановки ``${ENV}`` в пресете значения приходят строками.

    Незнакомая строка (опечатка, «нет») — ``ConfigurationError``: молча считать её истиной
    небезопасно (``allow_insecure_http``), ложью — тоже (``webhooks.enabled``).
    """
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ConfigurationError(f"{name}: ожидается true/false, получено {value!r}")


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
