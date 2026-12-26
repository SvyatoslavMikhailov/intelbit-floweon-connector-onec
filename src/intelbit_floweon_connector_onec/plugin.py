"""OneCPlugin — коннектор 1С как плагин ядра Фловеона (``ConnectorPlugin`` из floweon-sdk, ADR-006).

Ядро запускает плагин в отдельном процессе и вызывает ``read`` / ``write`` / ``subscribe``.
Плагин — тонкий слой над ``OneCConnector``: сущности ниже — те же операции интеграционного API.

ADR-006: соединения между вызовами не держим. PluginRunner (SDK 0.3) выполняет до нескольких
вызовов параллельно в одном event loop, поэтому у каждого ``read`` / ``write`` своя сессия
(``OneCConnector.session``): свой пул, закрывается в конце вызова и не обрывает соседний.
Внутри вызова (выгрузка по курсору) пул общий.

Дедуп событий — в ядре по ``idempotency_key`` (= ``event_id`` из тела под подписью).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

import httpx
from floweon_sdk import ConnectorPlugin, PluginManifest, PluginType
from floweon_sdk.connector import PluginContext, PluginHealth
from pydantic import BaseModel

from intelbit_floweon_connector_onec import __version__
from intelbit_floweon_connector_onec.connector import OneCConnector
from intelbit_floweon_connector_onec.exceptions import OneCApiError
from intelbit_floweon_connector_onec.models import (
    CompatibilityStatus,
    CounterpartyCreate,
    ExternalRef,
    IntegrationEvent,
    OrderCreate,
    PricesBulkUpdated,
    PriceUpdated,
    ProductUpdated,
    StockUpdated,
    SystemInfo,
    TaxIdentity,
)
from intelbit_floweon_connector_onec.webhooks import SUPPORTED_EVENTS, WebhookSignatureError

_MANIFEST = PluginManifest(
    id="intelbit.floweon.connector.onec",
    version=__version__,
    plugin_type=PluginType.CONNECTOR,
    name="1C Connector",
    description="Коннектор 1С (интеграционный API расширения intelbit_1C) для Интелбит.Фловеон",
    author="ООО Интелбит",
    license="Apache-2.0",
)

READ_ENTITIES = frozenset(
    {
        "organization",
        "warehouse",
        "price_type",
        "counterparty",
        "product",
        "price",
        "stock",
        "order",
        "jwks",
    }
)
WRITE_ENTITIES = frozenset({"counterparty", "order"})

_T = TypeVar("_T")

# Проверок здоровья подряд без соединения с 1С до ``blocked``: одна — ещё не простой.
_UNREACHABLE_CHECKS = 2

# Форма типа события по контракту (``product.updated``): только такое может быть «новым типом».
_EVENT_TYPE_RE = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")


def event_name(event_type: str) -> str:
    """Имя события для ядра — ``product_updated``: точка недопустима в routing key."""
    return event_type.replace(".", "_")


def _dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _ids(params: dict[str, Any], key: str) -> list[str]:
    value = params.get(key)
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [v for v in value.split(",") if v]
    return [str(v) for v in value]


def _limit(params: dict[str, Any]) -> int:
    """``limit`` из параметров шага: число или строка с числом; диапазон проверит коннектор."""
    value = params.get("limit")
    if value is None or value == "":
        return 100
    if isinstance(value, bool):
        raise ValueError(f"limit: ожидается целое число, получено {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"limit: ожидается целое число, получено {value!r}") from None


async def _collect(items: AsyncIterator[BaseModel]) -> list[dict[str, Any]]:
    return [_dump(item) async for item in items]


class OneCPlugin(ConnectorPlugin):
    """Плагин ядра поверх ``OneCConnector``.

    read: ``organization``, ``warehouse``, ``price_type``; ``counterparty`` (``id`` | ``country`` +
    ``tax_id`` [+ ``kpp``] | полная выгрузка); ``product`` (``id`` | ``ids`` | полная выгрузка);
    ``price`` (``price_type_id`` [+ ``product_ids``]); ``stock`` ([``product_ids``],
    [``warehouse_ids``]); ``order`` (``id`` | ``external_system`` + ``external_id``); ``jwks``.

    write: ``counterparty`` (тело ``CounterpartyCreate``) и ``order`` (тело ``OrderCreate``);
    необязательный ``idempotency_key`` в данных — иначе производный ключ коннектора; служебные
    ключи движка (с ``_``) отбрасываются.
    """

    manifest = _MANIFEST

    def __init__(
        self,
        config: dict[str, Any],
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._transport = _transport
        self._failed_connects = 0
        # Конфиг проверяется сразу (fail-closed): плагин с неполным конфигом не стартует.
        self._connector = OneCConnector(config, _transport=_transport)

    # --- lifecycle (ADR-006) --------------------------------------------- #

    async def init(self, context: PluginContext) -> None:
        await self._connector.aclose()
        self.config = context.config
        self._connector = OneCConnector(self.config, _transport=self._transport)

    async def start(self) -> None:
        """Соединения открываются по требованию внутри вызова — стартовать нечего."""

    async def stop(self) -> None:
        await self._connector.aclose()

    async def health_check(self) -> PluginHealth:
        """Вердикт по ``GET /system/info`` — одна попытка, в бюджете проверки ядра.

        Ответ без вердикта (сбой сети, 401/403, 404, 503 без ``extensions.reason``, тело не по
        контракту) — исключение: SDK отдаёт его ядру как ``health_check_failed``, и ядро не ставит
        и не снимает заслон пресета по догадке.

        Нет соединения с 1С (порт молчит или отказывает) ``_UNREACHABLE_CHECKS`` проверок подряд —
        ``blocked`` с причиной ``upstream_unreachable``: события ждут в очереди ядра и
        обрабатываются, когда 1С вернётся, а не падают по одному с задачами людям.
        """
        try:
            info = await self._call(lambda c: c.get_system_info(retry=False))
        except OneCApiError as exc:
            if isinstance(exc.__cause__, httpx.ConnectError):
                self._failed_connects += 1
                if self._failed_connects >= _UNREACHABLE_CHECKS:
                    return _unreachable(exc)
                raise
            self._failed_connects = 0
            blocked = _not_ready(exc)
            if blocked is None:
                raise
            return blocked
        self._failed_connects = 0
        return _verdict(info)

    # --- read / write (ConnectorPlugin) ---------------------------------- #

    async def read(self, entity: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await self._call(lambda c: _read(c, entity, params or {}))

    async def write(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        return await self._call(lambda c: _write(c, entity, dict(data or {})))

    async def subscribe(self, headers: dict[str, str], body: bytes) -> dict[str, Any]:
        """Входящее событие 1С → каноническое событие ядра.

        Подпись проверяется до разбора тела. Подлинное событие неизвестного типа (1С новее
        коннектора) — ``{"ignored": True}``: отказ 4xx 1С посчитала бы ошибкой события.
        """
        webhooks = self._connector.webhooks
        if webhooks is None:
            raise WebhookSignatureError("Приём webhook выключен (webhooks.enabled=false)")
        webhooks.verify_signature(headers, body)
        event_type = _peek_event_type(body)
        if (
            event_type is not None
            and _EVENT_TYPE_RE.fullmatch(event_type)
            and event_type not in SUPPORTED_EVENTS
        ):
            return {"ignored": True, "event": event_name(event_type)}
        event = webhooks.parse_event(headers, body)
        return _canonical(event)

    # --- реализация ------------------------------------------------------ #

    async def _call(self, operation: Callable[[OneCConnector], Awaitable[_T]]) -> _T:
        async with self._connector.session() as connector:
            return await operation(connector)


_STATUS_LEVEL = {
    CompatibilityStatus.verified: ("ok", ""),
    CompatibilityStatus.newer: ("warning", "compatibility_newer"),
    CompatibilityStatus.unverified: ("warning", "compatibility_unverified"),
    CompatibilityStatus.unsupported: ("blocked", "compatibility_unsupported"),
}
# 503 c extensions.reason: база не готова до действия администратора 1С (Retry-After: 300).
_NOT_READY = {
    "api_disabled": "интеграционный API выключен в настройках расширения",
    "not_configured": "интеграционный API не настроен (issuer, audience, адрес JWKS)",
    "infobase_moved": "база перемещена или скопирована — нужно решение администратора 1С",
}


def _unreachable(exc: OneCApiError) -> PluginHealth:
    message = (
        f"1С недоступна: нет соединения ({exc.title}{f': {exc.detail}' if exc.detail else ''})"
    )
    return PluginHealth(
        healthy=False,
        message=message,
        level="blocked",
        reasons=[{"code": "upstream_unreachable", "message": message}],
    )


def _not_ready(exc: OneCApiError) -> PluginHealth | None:
    """503 с ``extensions.reason`` — ``blocked``; остальные ошибки вердикта не дают."""
    reason = exc.extensions.get("reason") if exc.status == 503 else None
    if not isinstance(reason, str) or not reason:
        return None
    # Перечень причин открытый (контракт): незнакомая — тоже «база не готова».
    code = reason if reason in _NOT_READY else "upstream_not_ready"
    message = _NOT_READY.get(reason) or f"1С: база не готова (reason={reason[:64]!r})"
    return PluginHealth(
        healthy=False,
        message=message,
        level="blocked",
        reasons=[{"code": code, "message": message}],
    )


def _verdict(info: SystemInfo) -> PluginHealth:
    """Сведения о базе → уровень: статус совместимости и состояние базы."""
    reasons: list[dict[str, str]] = []
    try:
        level, code = _STATUS_LEVEL[CompatibilityStatus(info.status)]
    except ValueError:
        # Статус не из контракта (1С новее коннектора) — fail-closed.
        level, code = "blocked", "compatibility_unknown"
    if code:
        reasons.append({"code": code, "message": f"совместимость релиза: {info.status}"})
    if info.infobase_state != "ok":
        level = "blocked"
        reasons.append(
            {
                "code": "infobase_moved",
                "message": f"состояние базы {info.infobase_state}: {_NOT_READY['infobase_moved']}",
            }
        )
    capabilities = {
        cap.name: {
            "available": cap.available and cap.read,
            "reason": "" if cap.available and cap.read else "нет нужных объектов или полей в 1С",
        }
        for cap in info.capabilities
    }
    message = (
        f"{info.configuration.name} {info.configuration.release}, "
        f"intelbit_1C {info.extension_version}, база {info.infobase_id}"
    )
    return PluginHealth(
        healthy=level != "blocked",
        message=message,
        level=level,
        reasons=reasons,
        capabilities=capabilities,
    )


async def _read(c: OneCConnector, entity: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    entity_id = params.get("id")
    if entity == "organization":
        return [_dump(o) for o in await c.list_organizations()]
    if entity == "warehouse":
        return [_dump(w) for w in await c.list_warehouses()]
    if entity == "price_type":
        return [_dump(p) for p in await c.list_price_types()]
    if entity == "counterparty":
        if entity_id is not None:
            return [_dump(await c.get_counterparty(str(entity_id)))]
        if params.get("tax_id"):
            tax = TaxIdentity.model_validate(
                {k: params[k] for k in ("country", "tax_id", "kpp") if params.get(k)}
            )
            return [_dump(x) for x in await c.find_counterparties(tax)]
        return await _collect(c.iter_counterparties(_limit(params)))
    if entity == "product":
        if entity_id is not None:
            return [_dump(await c.get_product(str(entity_id)))]
        ids = _ids(params, "ids")
        if ids:
            return [_dump(p) for p in await c.get_products(ids)]
        return await _collect(c.iter_products(_limit(params)))
    if entity == "price":
        return await _collect(
            c.iter_prices(
                str(params.get("price_type_id") or ""), _ids(params, "product_ids"), _limit(params)
            )
        )
    if entity == "stock":
        return await _collect(
            c.iter_stock(_ids(params, "product_ids"), _ids(params, "warehouse_ids"), _limit(params))
        )
    if entity == "order":
        if entity_id is not None:
            return [_dump(await c.get_order(str(entity_id)))]
        system, external_id = params.get("external_system"), params.get("external_id")
        if not system or not external_id:
            raise ValueError("read order: нужен id или пара external_system + external_id")
        ref = ExternalRef.model_validate({"system": system, "id": external_id})
        return [_dump(o) for o in await c.find_orders(ref)]
    if entity == "jwks":
        return [c.jwks()]
    raise ValueError(f"Неизвестная сущность для read: {entity!r}")


async def _write(c: OneCConnector, entity: str, data: dict[str, Any]) -> dict[str, Any]:
    # Служебные ключи движка Фловеона (`_idempotency_key`, `_mode`, …) — не поля тела 1С.
    # Ключ движка (instance:step) не переносим: производный ключ коннектора (по
    # external_ref / налоговой идентификации) не зависит от instance и переживает повтор.
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    key = data.pop("idempotency_key", None)
    key = str(key) if key else None
    if entity == "counterparty":
        result = await c.find_or_create_counterparty(CounterpartyCreate.model_validate(data), key)
        return _dump(result)
    if entity == "order":
        created = await c.create_order(OrderCreate.model_validate(data), key)
        return _dump(created)
    raise ValueError(f"Неизвестная сущность для write: {entity!r}")


def _peek_event_type(body: bytes) -> str | None:
    """``event_type`` из тела без проверки по контракту; не JSON — решит ``parse_event``."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    value = data.get("event_type") if isinstance(data, dict) else None
    return value if isinstance(value, str) else None


def _entity_id(event: IntegrationEvent) -> str:
    if isinstance(event, ProductUpdated):
        return event.data.id
    if isinstance(event, PriceUpdated):
        return f"{event.data.product_id}:{event.data.price_type_id}"
    if isinstance(event, PricesBulkUpdated):
        return event.data.price_type_id
    if isinstance(event, StockUpdated):
        return f"{event.data.product_id}:{event.data.warehouse_id}"
    return event.data.order_id


def _canonical(event: IntegrationEvent) -> dict[str, Any]:
    entity = event.event_type.split(".", 1)[0]
    return {
        "event": event_name(event.event_type),
        "idempotency_key": event.event_id,
        "entity": entity,
        "entity_id": _entity_id(event),
        "occurred_at": event.occurred_at,
        "source": _dump(event.source),
        "data": _dump(event.data),
    }
