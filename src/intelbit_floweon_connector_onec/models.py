"""Модели интеграционного API 1С — по схемам ``contracts/integration/openapi.yaml``.

Ответы 1С разбираются с ``extra="ignore"`` (новые поля минорной версии контракта не ломают
коннектор), тела запросов — с ``extra="forbid"``.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


Uuid = Annotated[str, Field(pattern=r"^[0-9a-fA-F-]{36}$")]
Currency = Annotated[str, Field(min_length=3, max_length=3)]


class Money(BaseModel):
    """Сумма в минорных единицах строкой (копейки) и валюта ISO 4217."""

    model_config = ConfigDict(extra="ignore")

    amount: Annotated[str, Field(pattern=r"^-?[0-9]+$")]
    currency: Currency

    @classmethod
    def from_decimal(cls, value: Decimal, currency: str, minor_units: int = 2) -> Money:
        """Из суммы в основных единицах; дробь мельче минорной единицы — ошибка, не округление."""
        if not value.is_finite():
            raise ValueError("Сумма должна быть конечным числом")
        minor = value.scaleb(minor_units)
        if minor != minor.to_integral_value():
            raise ValueError(f"Сумма {value} не делится на минорные единицы ({minor_units} знака)")
        return cls(amount=str(int(minor)), currency=currency)

    def to_decimal(self, minor_units: int = 2) -> Decimal:
        return Decimal(self.amount).scaleb(-minor_units)


class TaxIdentity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    country: Annotated[str, Field(min_length=2, max_length=2)]
    tax_id: str
    kpp: Annotated[str, Field(pattern=r"^[0-9]{4}[0-9A-Z]{2}[0-9]{3}$")] | None = None


class ExternalSystem(StrEnum):
    bitrix24 = "bitrix24"


class ExternalRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    system: ExternalSystem
    id: Annotated[str, Field(min_length=1, max_length=64)]


class Organization(_Response):
    id: Uuid
    name: str
    tax_identity: TaxIdentity


class Warehouse(_Response):
    id: Uuid
    code: str = ""
    name: str
    wholesale: bool


class PriceType(_Response):
    id: Uuid
    name: str
    currency: Currency
    vat_included: bool | None = None


class BankAccount(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bik: Annotated[str, Field(pattern=r"^[0-9]{9}$")]
    account: Annotated[str, Field(pattern=r"^[0-9]{20}$")]
    correspondent_account: Annotated[str, Field(pattern=r"^[0-9]{20}$")] | None = None
    bank_name: str | None = None
    currency: Currency = "RUB"


class LegalForm(StrEnum):
    legal_entity = "legal_entity"
    individual_entrepreneur = "individual_entrepreneur"
    individual = "individual"
    foreign = "foreign"


class Counterparty(_Response):
    id: Uuid
    partner_id: Uuid
    name: str
    full_name: str = ""
    legal_form: LegalForm
    # null (0.5.0): в 1С нет налоговой идентификации — такого контрагента поиск не находит.
    tax_identity: TaxIdentity | None
    ogrn: str | None = None
    legal_address: str | None = None
    bank_accounts: list[BankAccount] = Field(default_factory=list)
    archived: bool


class CounterpartyCreate(_Request):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    full_name: Annotated[str, Field(max_length=1000)] | None = None
    legal_form: LegalForm
    tax_identity: TaxIdentity
    ogrn: Annotated[str, Field(pattern=r"^([0-9]{13}|[0-9]{15})$")] | None = None
    legal_address: Annotated[str, Field(max_length=1000)] | None = None
    actual_address: Annotated[str, Field(max_length=1000)] | None = None
    phone: Annotated[str, Field(max_length=100)] | None = None
    email: str | None = None
    bank_accounts: Annotated[list[BankAccount], Field(max_length=20)] | None = None
    partner_id: Uuid | None = None
    external_ref: ExternalRef | None = None


class CounterpartyResult(_Response):
    created: bool
    counterparty: Counterparty


class Unit(_Response):
    id: Uuid | None = None
    code: str | None = None
    name: str


class ProductKind(StrEnum):
    goods = "goods"
    service = "service"
    work = "work"


class Product(_Response):
    id: Uuid
    code: str = ""
    sku: str | None = None
    name: str
    full_name: str = ""
    kind: ProductKind
    unit: Unit
    vat_rate: str | None = None
    group_id: Uuid | None = None
    archived: bool


class PriceRow(_Response):
    product_id: Uuid
    price_type_id: Uuid
    price: Money
    effective_at: str


class StockRow(_Response):
    product_id: Uuid
    warehouse_id: Uuid
    on_hand: Decimal
    reserved: Decimal
    available: Decimal


class OrderStatus(StrEnum):
    draft = "draft"
    submitted = "submitted"
    confirmed = "confirmed"
    shipping = "shipping"
    delivered = "delivered"
    cancelled = "cancelled"


class OrderLineCreate(_Request):
    product_id: Uuid
    quantity: Annotated[Decimal, Field(gt=0)]
    unit_price: Money
    discount_percent: Annotated[Decimal, Field(ge=0, le=100)] | None = None


class OrderCreate(_Request):
    organization_id: Uuid
    counterparty_id: Uuid
    agreement_id: Uuid | None = None
    warehouse_id: Uuid | None = None
    currency: Currency
    desired_shipment_date: str | None = None
    comment: Annotated[str, Field(max_length=1000)] | None = None
    external_ref: ExternalRef
    lines: Annotated[list[OrderLineCreate], Field(min_length=1, max_length=500)]


class OrderLine(_Response):
    line_number: int
    # null (0.5.0): номенклатура не заполнена в заказе из интерфейса 1С.
    product_id: Uuid | None
    quantity: Decimal
    unit_price: Money
    discount_percent: Decimal
    total: Money
    vat: Money
    cancelled: bool = False


class Order(_Response):
    id: Uuid
    number: str
    date: str
    posted: bool = False
    status: OrderStatus
    status_1c: str
    # null (0.5.0): не заполнены в заказе из интерфейса 1С; у заказов API заполнены всегда.
    organization_id: Uuid | None
    counterparty_id: Uuid | None
    partner_id: Uuid | None = None
    agreement_id: Uuid | None = None
    warehouse_id: Uuid | None = None
    desired_shipment_date: str | None = None
    comment: str = ""
    external_ref: ExternalRef | None = None
    total: Money
    vat_total: Money
    lines: list[OrderLine]


class OrderResult(_Response):
    """Итог ``create_order``: ``created=False`` — заказ по этому ``external_ref`` уже был."""

    created: bool
    order: Order


class CompatibilityStatus(StrEnum):
    verified = "проверено"
    newer = "версия новее проверенной"
    unverified = "версия не проверена"
    unsupported = "не поддерживается"


class InfobaseState(StrEnum):
    ok = "ok"
    moved_or_copied = "moved_or_copied"


class ConfigurationInfo(_Response):
    name: str
    synonym: str
    release: str


class Capability(_Response):
    name: str
    available: bool
    read: bool
    write: bool


class ApisInfo(_Response):
    portal: bool
    integration: bool


class SystemInfo(_Response):
    """``GET /system/info`` (с 0.2.0): совместимость, возможности, идентификатор, состояние базы."""

    configuration: ConfigurationInfo
    platform: str
    profile: str
    extension_version: str
    # Строкой, не перечислением: незнакомый статус (1С новее коннектора) разбирает health_check.
    status: str
    capabilities: list[Capability]
    apis: ApisInfo
    infobase_id: Uuid
    # Строкой по той же причине: незнакомое состояние — «база не готова».
    infobase_state: str


class EventSource(_Response):
    infobase_id: str
    extension_version: str


class PriceChange(_Response):
    product_id: Uuid
    price_type_id: Uuid
    price: Money | None
    effective_at: str | None = None


class BulkPriceChange(_Response):
    """Массовая переоценка вида цен (0.6.0): перечитать ``/prices`` вида — полный срез."""

    price_type_id: Uuid
    # Ключ обязателен, значение может быть null: изменение уже действует.
    effective_at: str | None


class OrderStatusChange(_Response):
    order_id: Uuid
    number: str
    from_status: OrderStatus | None = None
    to_status: OrderStatus
    status_1c: str
    external_ref: ExternalRef | None = None
    total: Money | None = None


class _Event(_Response):
    event_id: Uuid
    occurred_at: str
    committed_at: str
    source: EventSource


class ProductUpdated(_Event):
    event_type: Literal["product.updated"]
    data: Product


class PriceUpdated(_Event):
    event_type: Literal["price.updated"]
    data: PriceChange


class PricesBulkUpdated(_Event):
    event_type: Literal["prices.bulk_updated"]
    data: BulkPriceChange


class StockUpdated(_Event):
    event_type: Literal["stock.updated"]
    data: StockRow


class OrderStatusChanged(_Event):
    event_type: Literal["order.status_changed"]
    data: OrderStatusChange


IntegrationEvent = Annotated[
    ProductUpdated | PriceUpdated | PricesBulkUpdated | StockUpdated | OrderStatusChanged,
    Field(discriminator="event_type"),
]


def request_body(model: BaseModel) -> dict[str, Any]:
    """Тело запроса без незаданных необязательных полей; Decimal станет числом JSON."""
    return model.model_dump(mode="python", exclude_none=True)
