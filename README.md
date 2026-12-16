# intelbit-floweon-connector-onec

Коннектор 1С (УТ 11.5, КА 2.5, ERP 2.5) для **Интелбит.Фловеон** — открытой интеграционной шины данных для торговых компаний.

## Как устроен

Коннектор работает с 1С через **интеграционный API** общего расширения `intelbit_1C` Контракт —
[`contracts/integration/openapi.yaml`](contracts/integration/openapi.yaml), копия из репозитория расширения
([SOURCE.md](contracts/integration/SOURCE.md)). OData, EnterpriseData и прежний HTTP-сервис `/api/orders/` с 0.3.0 не используются.

- **Доступ.** Коннектор сам подписывает JWT (RS256, `typ=at+jwt`, скоп `integration.sync`); 1С проверяет его по JWKS,
  который публикует среда Фловеона (`OneCConnector.jwks()`). Клиентский сертификат mTLS — по конфигу.
- **Чтение.** Организации, склады, виды цен; контрагенты, номенклатура, цены, остатки — полная выгрузка по курсору
  (`iter_*`) для первичной загрузки и сверки.
- **Запись.** `find_or_create_counterparty` (поток K) и `create_order` (поток Z). Ключ идемпотентности — один на
  логическую операцию; по умолчанию производный (UUID v5 от `external_ref` или налоговой идентификации), поэтому
  повтор шага после сбоя не создаёт второй документ.
- **События 1С.** `product.updated`, `price.updated`, `prices.bulk_updated` (массовая переоценка вида цен —
  перечитать `/prices` вида целиком), `stock.updated`, `order.status_changed`: подпись HMAC-SHA256,
  окно 300 с, разбор конверта, dedup по `event_id` тела (`claim` / `release`).
- **Ошибки.** `OneCApiError` с кодом Problem из контракта, `extensions` и `retry_after`. Повторы — только сбой
  транспорта, 408, 429, 5xx; длинный `Retry-After` (API выключен в 1С) возвращается вызывающему.

Требование к 1С: расширение `intelbit_1C` с включённым интеграционным API (выключатель в
настройках расширения). Реализация API в расширении — следующий шаг линии, до неё коннектор
проверяется на моке по контракту.

## Быстрый старт

```python
from intelbit_floweon_connector_onec import ExternalRef, OneCConnector, OrderCreate

async with OneCConnector(config) as connector:  # см. docs/CONFIGURATION.md
    async for product in connector.iter_products():
        ...
    result = await connector.create_order(order)  # result.created, result.order
```

Полный пример — [examples/basic_usage.py](examples/basic_usage.py).

В ядре Фловеона коннектор — плагин `type: "intelbit.connector.onec"` (`OneCPlugin`): сущности read/write и формат
событий — [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#плагин-ядра), фрагмент пресета —
[examples/preset-snippet.yaml](examples/preset-snippet.yaml).

## Разработка

```bash
uv sync --locked --extra dev
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest            # модульные тесты
uv run pytest -m contract  # коннектор ↔ мок 1С, тела и ответы сверяются со схемами контракта
```

Мок 1С для e2e пресета Фловеона поднимается отдельным процессом:
`create_app(jwks_url="<Фловеон>/jwks/<preset>/<connector>", extended=True)` из
`tests.mock_onec_server.main` (корень репозитория — в `sys.path`). Токен проверяется по JWKS,
который отдаёт среда Фловеона; служебные `GET /_state`, `POST /_control` (сбои, расхождение суммы
заказа), `POST /_emit` (подписанное событие в приёмник Фловеона) — без токена. Подробности — в
docstring мока.

## Связанные проекты

- **Интелбит.Фловеон** — главный продукт, использующий этот коннектор
- [intelbit-floweon-monorepo](https://github.com/SvyatoslavMikhailov/intelbit-floweon-monorepo) — monorepo ядра Фловеона
