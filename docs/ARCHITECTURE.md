# Архитектура коннектора 1С

## Опорные документы

- Контракт плагина — `ConnectorPlugin` из [`intelbit-floweon-sdk`](https://github.com/SvyatoslavMikhailov/intelbit-floweon-sdk): lifecycle, `read` / `write` / `subscribe`, subprocess-изоляция.
- Контракт стороны 1С — `contracts/integration/openapi.yaml` (интеграционный API расширения `intelbit_1C`).
- Целевые конфигурации: УТ 11.5, КА 2.5, ERP 2.5.

## Протокол интеграции с 1С

С 0.3.0 — один протокол: интеграционный API общего расширения `intelbit_1C`, контракт
`contracts/integration/openapi.yaml`. OData, EnterpriseData и HTTP-сервис `/api/orders/` удалены: в пресете `ut-b24`
цены и остатки идут из 1С, а не в 1С, а состав и правила записи держит расширение.

| Модуль | Что делает |
|---|---|
| `auth.py` | `JwtSigner`: RS256-токен для 1С и JWKS для публикации |
| `client.py` | HTTP: токен, mTLS, повторы с `Retry-After`, разбор Problem, детерминированное тело |
| `models.py` | Модели схем контракта |
| `connector.py` | `OneCConnector`: потоки K, N, O, Z, производные ключи идемпотентности, курсоры |
| `webhooks.py` | Подпись, окно времени, конверт событий, dedup |
| `plugin.py` | `OneCPlugin`: плагин ядра Фловеона (`ConnectorPlugin` SDK, entry point `intelbit.connector.onec`) |

## Плагин ядра

Ядро Фловеона запускает коннектор отдельным процессом через `PluginEntrypoint` SDK и вызывает
`read(entity, params)`, `write(entity, data)`, `subscribe(headers, body)`.

| read | Параметры |
|---|---|
| `organization`, `warehouse`, `price_type` | — |
| `counterparty` | `id` \| `country` + `tax_id` [+ `kpp`] \| полная выгрузка (`limit`) |
| `product` | `id` \| `ids` \| полная выгрузка (`limit`) |
| `price` | `price_type_id` [+ `product_ids`] |
| `stock` | [`product_ids`], [`warehouse_ids`] |
| `order` | `id` \| `external_system` + `external_id` |
| `jwks` | — (одна запись: JWKS для публикации ядром) |

`write`: `counterparty` (тело `CounterpartyCreate`) → `{created, counterparty}`; `order` (тело `OrderCreate`) →
`{created, order}`. Необязательный `idempotency_key` в данных; без него — производный ключ коннектора.

`subscribe` → событие ядра `{event, idempotency_key, entity, entity_id, occurred_at, source, data}`: `event` —
тип без точки (`product_updated`, `price_updated`, `stock_updated`, `order_status_changed`), `idempotency_key` —
`event_id` из тела; дедуп по нему делает ядро. Подлинное событие неизвестного типа — `{"ignored": true}`.

У каждого вызова своя сессия (`OneCConnector.session()`) со своим пулом соединений, который закрывается в конце
вызова: контракт плагина запрещает держать соединения между вызовами, а PluginRunner (SDK 0.3) выполняет несколько вызовов
параллельно в одном event loop. Ключ подписи и кэш токена — общие.

`health_check` → вердикт для ядра (SDK 0.4: `level`, `reasons`, `capabilities`) по `GET /system/info`, одна
попытка. `ok` — релиз «проверено»; `warning` — «версия новее проверенной» или «версия не проверена»; `blocked` —
«не поддерживается», база перемещена или скопирована, 503 с `extensions.reason` (API выключен, не настроен,
база перемещена; незнакомая причина — тоже `blocked`). Ядро по `blocked` не запускает workflow пресета. Ответ без
вердикта (таймаут ответа, 401/403, 404, 503 без причины) — исключение: ядро не ставит и не снимает заслон по догадке.
Нет соединения с 1С две проверки подряд — `blocked` (`upstream_unreachable`): события ждут в очереди ядра до возврата 1С.
Сюда же попадают ошибки сертификата и DNS — причина в тексте вердикта.

## Аутентификация

- JWT, который подписывает сам коннектор: 1С проверяет `typ`, `kid`, `iss`, `aud`, `exp` и скоп
  `integration.sync` по своим настройкам доверия интеграционного API.
- mTLS — клиентский сертификат; отпечаток сверяет 1С.

## Поддерживаемые конфигурации 1С

- 1С:Управление торговлей 11.5 (базовый таргет)
- 1С:Комплексная автоматизация 2.5 (общий слой с УТ 11.5)
- 1С:ERP 2.5 — через тот же слой с заглушками производственных полей

## Подключение floweon-sdk

Этот коннектор пока не зависит от `floweon-sdk`. При будущей привязке использовать **публичный git-тег** `intelbit-floweon-sdk @ vX.Y.Z` (репозиторий `SvyatoslavMikhailov/intelbit-floweon-sdk`), **не** path в приватный `intelbit-floweon-monorepo`.
