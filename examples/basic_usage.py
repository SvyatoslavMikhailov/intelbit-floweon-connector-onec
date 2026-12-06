"""Пример: выгрузка товаров и создание заказа клиента через интеграционный API 1С.

Нужна база 1С с расширением intelbit_1C и включённым интеграционным API; конфиг —
docs/CONFIGURATION.md. Без базы пример можно прогнать против мока из tests/mock_onec_server.
"""

import asyncio
from decimal import Decimal
from typing import Any

from intelbit_floweon_connector_onec import (
    ExternalRef,
    Money,
    OneCApiError,
    OneCConnector,
    OrderCreate,
    OrderLineCreate,
)


async def main(config: dict[str, Any]) -> None:
    async with OneCConnector(config) as connector:
        await _run(connector)


async def _run(connector: OneCConnector) -> None:

    organization = (await connector.list_organizations())[0]
    async for product in connector.iter_products():
        print(product.id, product.name, product.unit.name)

    order = OrderCreate(
        organization_id=organization.id,
        counterparty_id="<UUID контрагента из find_or_create_counterparty>",
        currency="RUB",
        external_ref=ExternalRef(system="bitrix24", id="1842"),
        lines=[
            OrderLineCreate(
                product_id="<UUID товара>",
                quantity=Decimal("2"),
                unit_price=Money.from_decimal(Decimal("499.90"), "RUB"),
            )
        ],
    )
    try:
        result = await connector.create_order(order)
    except OneCApiError as exc:
        # retry_after — когда повторить шаг (например, API выключен в 1С); code — что не так.
        print("1С отказала:", exc.code, exc.extensions, exc.retry_after)
        return
    print("создан" if result.created else "уже был", result.order.number, result.order.total)


if __name__ == "__main__":
    asyncio.run(main(config={}))  # подставьте конфиг из docs/CONFIGURATION.md
