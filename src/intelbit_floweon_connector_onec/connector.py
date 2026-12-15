"""OneCConnector — коннектор 1С для Интелбит.Фловеон через интеграционный API ``intelbit_1C``.

Контракт — ``contracts/integration/openapi.yaml`` (копия из ``intelbit-1c-extension``).
Потоки пресета ``ut-b24``: K — контрагенты, N — номенклатура и цены, O — остатки, Z — заказ.
"""

from __future__ import annotations

import copy
import hashlib
import re
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from intelbit_floweon_connector_onec.auth import JwtSigner
from intelbit_floweon_connector_onec.client import IntegrationApiClient, dumps_body
from intelbit_floweon_connector_onec.exceptions import OneCApiError, config_flag
from intelbit_floweon_connector_onec.models import (
    Counterparty,
    CounterpartyCreate,
    CounterpartyResult,
    ExternalRef,
    IntegrationEvent,
    Order,
    OrderCreate,
    OrderResult,
    Organization,
    PriceRow,
    PriceType,
    Product,
    StockRow,
    SystemInfo,
    TaxIdentity,
    Warehouse,
    request_body,
)
from intelbit_floweon_connector_onec.webhooks import OneCWebhookReceiver, WebhookSignatureError

# Пространство имён производных ключей идемпотентности коннектора (UUID v5). Не менять:
# иначе повтор операции после обновления коннектора получит другой ключ.
IDEMPOTENCY_NAMESPACE = uuid.UUID("5f0c7e7a-3b8e-5b6c-9a51-6d1c0f1e2a17")

_M = TypeVar("_M", bound=BaseModel)

# Идентификаторы 1С — UUID ссылок. Другое значение в путь и списки не пускаем: `/`, `?`, `#`, `..`
# или запятая увели бы запрос с токеном на другой ресурс или в другой фильтр.
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _derived_key(kind: str, natural_id: str, body: BaseModel) -> str:
    # В ключ входит хеш тела: изменённое тело — новая операция с новым ключом. Иначе 1С
    # 24 часа отдавала бы сохранённый ответ (в т. ч. отказ) или 409 conflict на исправленный запрос.
    digest = hashlib.sha256(dumps_body(request_body(body))).hexdigest()
    return str(uuid.uuid5(IDEMPOTENCY_NAMESPACE, f"{kind}:{natural_id}:{digest}"))


def order_idempotency_key(order: OrderCreate) -> str:
    """Ключ создания заказа: сделка (``external_ref``) и тело запроса."""
    ref = order.external_ref
    return _derived_key("order", f"{ref.system.value}:{ref.id}", order)


def counterparty_idempotency_key(body: CounterpartyCreate) -> str:
    """Ключ «найти или создать» контрагента: налоговая идентификация и тело запроса."""
    tax = body.tax_identity
    return _derived_key("counterparty", f"{tax.country}:{tax.tax_id}:{tax.kpp or ''}", body)


def _uuid(value: str, name: str) -> str:
    if not isinstance(value, str) or not _UUID_RE.fullmatch(value):
        raise ValueError(f"{name}: ожидается UUID 1С")
    return value


MAX_PAGE_LIMIT = 500


def _limit(limit: int) -> int:
    """Размер страницы по контракту: 1…500."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_LIMIT:
        raise ValueError(f"limit: ожидается целое 1…{MAX_PAGE_LIMIT}, получено {limit!r}")
    return limit


def _csv(ids: Sequence[str], name: str) -> str:
    if len(ids) > 200:
        raise ValueError(f"Не больше 200 идентификаторов за запрос, передано {len(ids)}")
    return ",".join(_uuid(i, name) for i in ids)


class OneCConnector:
    """Коннектор 1С (УТ 11.5, КА 2.5, ERP 2.5) через интеграционный API ``intelbit_1C``."""

    def __init__(
        self,
        config: dict[str, Any],
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._signer = JwtSigner(config.get("auth") or {})
        self._api = IntegrationApiClient(config.get("api") or {}, self._signer, _transport)
        webhooks_config: dict[str, Any] = config.get("webhooks") or {}
        self._webhooks: OneCWebhookReceiver | None = None
        if config_flag(webhooks_config.get("enabled"), True, "webhooks.enabled"):
            # Секрет проверяет сам OneCWebhookReceiver (непустой, ≥16 символов).
            self._webhooks = OneCWebhookReceiver(webhooks_config)

    async def aclose(self) -> None:
        """Закрыть HTTP-соединения с 1С."""
        await self._api.aclose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[OneCConnector]:
        """Коннектор со своим пулом соединений на время блока; ключ и конфиг — общие.

        Для параллельных вызовов в одном event loop: закрытие пула одного вызова не обрывает
        запросы другого.
        """
        clone = copy.copy(self)
        clone._api = self._api.fork()
        try:
            yield clone
        finally:
            await clone._api.aclose()

    async def __aenter__(self) -> OneCConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def jwks(self) -> dict[str, Any]:
        """JWKS для 1С: среда Фловеона отдаёт его по адресу из настроек доверия 1С."""
        return self._signer.jwks()

    # --- Сведения о базе ---------------------------------------------------------------

    async def get_system_info(self, *, retry: bool = True) -> SystemInfo:
        """Совместимость, возможности, идентификатор и состояние базы (``GET /system/info``).

        Отвечает 200 и у перемещённой или скопированной базы; выключенный или не настроенный API
        — ``OneCApiError`` 503 с ``extensions.reason``.
        """
        return SystemInfo.model_validate(await self._api.get("/system/info", retry=retry))

    # --- Справочные данные -------------------------------------------------------------

    async def list_organizations(self) -> list[Organization]:
        return await self._items("/organizations", Organization)

    async def list_warehouses(self) -> list[Warehouse]:
        return await self._items("/warehouses", Warehouse)

    async def list_price_types(self) -> list[PriceType]:
        return await self._items("/price-types", PriceType)

    # --- Поток K: контрагенты ----------------------------------------------------------

    def iter_counterparties(self, limit: int = 100) -> AsyncIterator[Counterparty]:
        return self._pages("/counterparties", Counterparty, {}, _limit(limit))

    async def find_counterparties(self, tax: TaxIdentity) -> list[Counterparty]:
        params = {"country": tax.country, "tax_id": tax.tax_id}
        if tax.kpp:
            params["kpp"] = tax.kpp
        return [item async for item in self._pages("/counterparties", Counterparty, params, 100)]

    async def get_counterparty(self, counterparty_id: str) -> Counterparty:
        return Counterparty.model_validate(
            await self._api.get(f"/counterparties/{_uuid(counterparty_id, 'counterparty_id')}")
        )

    async def find_or_create_counterparty(
        self, body: CounterpartyCreate, idempotency_key: str | None = None
    ) -> CounterpartyResult:
        """Найти по налоговой идентификации или создать. Несколько найденных — ``OneCApiError``
        с кодом ``ambiguous_counterparty`` и ``extensions.candidates``."""
        key = idempotency_key or counterparty_idempotency_key(body)
        _, data = await self._api.post("/counterparties", request_body(body), key)
        return CounterpartyResult.model_validate(data)

    # --- Поток N: номенклатура и цены --------------------------------------------------

    def iter_products(self, limit: int = 100) -> AsyncIterator[Product]:
        """Полная выгрузка по курсору — первичная загрузка и сверка после потерянных событий."""
        return self._pages("/products", Product, {}, _limit(limit))

    async def get_products(self, ids: Sequence[str]) -> list[Product]:
        if not ids:
            return []
        return await self._items("/products", Product, {"ids": _csv(ids, "ids")})

    async def get_product(self, product_id: str) -> Product:
        return Product.model_validate(
            await self._api.get(f"/products/{_uuid(product_id, 'product_id')}")
        )

    def iter_prices(
        self, price_type_id: str, product_ids: Sequence[str] = (), limit: int = 100
    ) -> AsyncIterator[PriceRow]:
        params = {"price_type_id": _uuid(price_type_id, "price_type_id")}
        if product_ids:
            params["product_ids"] = _csv(product_ids, "product_ids")
        return self._pages("/prices", PriceRow, params, _limit(limit))

    # --- Поток O: остатки --------------------------------------------------------------

    def iter_stock(
        self,
        product_ids: Sequence[str] = (),
        warehouse_ids: Sequence[str] = (),
        limit: int = 100,
    ) -> AsyncIterator[StockRow]:
        params: dict[str, str] = {}
        if product_ids:
            params["product_ids"] = _csv(product_ids, "product_ids")
        if warehouse_ids:
            params["warehouse_ids"] = _csv(warehouse_ids, "warehouse_ids")
        return self._pages("/stock", StockRow, params, _limit(limit))

    # --- Поток Z: заказ клиента --------------------------------------------------------

    async def find_orders(self, ref: ExternalRef) -> list[Order]:
        params = {"external_system": ref.system.value, "external_id": ref.id}
        return await self._items("/orders", Order, params)

    async def get_order(self, order_id: str) -> Order:
        return Order.model_validate(await self._api.get(f"/orders/{_uuid(order_id, 'order_id')}"))

    async def create_order(
        self, order: OrderCreate, idempotency_key: str | None = None
    ) -> OrderResult:
        """Создать заказ клиента. Заказ по этому ``external_ref`` уже есть — вернуть его
        (``created=False``), второй документ не создаётся.

        Ключ по умолчанию — производный от ``external_ref`` и тела: повтор шага после сбоя идёт с
        тем же ключом, изменённая сделка — с новым и получает существующий заказ.
        """
        key = idempotency_key or order_idempotency_key(order)
        try:
            _, data = await self._api.post("/orders", request_body(order), key)
        except OneCApiError as exc:
            if exc.code != "duplicate_external_ref":
                raise
            order_id = exc.extensions.get("order_id")
            if not isinstance(order_id, str) or not _UUID_RE.fullmatch(order_id):
                raise OneCApiError(
                    exc.status,
                    "bad_response",
                    "duplicate_external_ref без корректного extensions.order_id",
                ) from exc
            try:
                existing = await self.get_order(order_id)
            except OneCApiError as lookup:
                if lookup.status != 404:
                    raise
                # 0.5.0: заказ есть, но выведен из интеграции (валюта без кода ISO 4217) — ссылка
                # занята, новый заказ 1С не создаст; разбирается в 1С.
                raise OneCApiError(
                    exc.status,
                    "duplicate_external_ref",
                    exc.title,
                    "Заказ по external_ref есть в 1С, но выведен из интеграции — разобрать в 1С",
                    exc.extensions,
                ) from lookup
            return OrderResult(created=False, order=existing)
        return OrderResult(created=True, order=Order.model_validate(data))

    # --- События 1С --------------------------------------------------------------------

    async def on_webhook(self, headers: Mapping[str, str], body: bytes) -> IntegrationEvent:
        """Проверить подпись и разобрать событие. Подпись — ``WebhookSignatureError`` (401),
        тело — ``WebhookPayloadError`` (400). Дедуп — ``webhooks.claim`` / ``webhooks.release``."""
        if self._webhooks is None:
            # Приём выключен (webhooks.enabled=false) — любой запрос отклоняется.
            raise WebhookSignatureError("Приём webhook выключен (webhooks.enabled=false)")
        self._webhooks.verify_signature(headers, body)
        return self._webhooks.parse_event(headers, body)

    @property
    def webhooks(self) -> OneCWebhookReceiver | None:
        return self._webhooks

    # --- Служебное ---------------------------------------------------------------------

    async def _items(
        self, path: str, model: type[_M], params: Mapping[str, str] | None = None
    ) -> list[_M]:
        data = await self._api.get(path, params)
        return [model.model_validate(item) for item in _list(data, "items")]

    async def _pages(
        self, path: str, model: type[_M], params: Mapping[str, str], limit: int
    ) -> AsyncIterator[_M]:
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            page_params = {**params, "limit": str(limit)}
            if cursor is not None:
                page_params["cursor"] = cursor
            data = await self._api.get(path, page_params)
            for item in _list(data, "items"):
                yield model.model_validate(item)
            next_cursor = data.get("next_cursor")
            if next_cursor is None:
                return
            if not isinstance(next_cursor, str) or next_cursor in seen:
                raise OneCApiError(200, "bad_response", "next_cursor не строка или уже встречался")
            seen.add(next_cursor)
            cursor = next_cursor


def _list(data: dict[str, Any], key: str) -> list[Any]:
    value = data.get(key)
    if not isinstance(value, list):
        raise OneCApiError(200, "bad_response", f"В ответе нет массива {key}")
    return value
