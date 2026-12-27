# Changelog

## [Unreleased]

## [0.6.1] — 2026-12-27 — схема bearer строчными

- Токен уходит со схемой `bearer` (строчными). Платформа 1С сама отклоняет ровно `Bearer` — `401` с пустым
  телом и `WWW-Authenticate: Basic`, — если у пользователя публикации есть пароль; `bearer` доходит до
  расширения. Править заголовок на веб-сервере ради коннектора больше не нужно.
- Мок 1С отвечает на `Bearer` так же, как платформа: `401` без тела.

## [0.6.0] — 2026-12-26 — недоступная 1С: короткое ожидание и пауза очереди

- Недоступная 1С (порт молчит) больше не держит вызов минутами: соединение ждём `api.connect_timeout`
  (по умолчанию 5 с), не больше двух раз на вызов. Такая запись — «запрос не дошёл», ядро повторяет её безопасно.
- `OneCPlugin.health_check`: две проверки подряд без соединения с 1С — `blocked` с причиной
  `upstream_unreachable`. Ядро держит события пресета в очереди и обрабатывает их, когда 1С вернётся.

## [0.5.0] — 2026-12-16 — контракт интеграционного API 0.6.0 и событие prices.bulk_updated

Копия контракта интеграционного API — 0.6.0 (была 0.5.0).

- Событие `prices.bulk_updated` (модель `PricesBulkUpdated`, данные `BulkPriceChange`): массовая переоценка
  вида цен в 1С — вместо `price.updated` по каждой паре приходит одно событие. Каноническое событие ядра —
  `prices_bulk_updated`, `entity = prices`, `entity_id` — вид цен; потребитель перечитывает `/prices` вида
  целиком (полный срез). `effective_at` — обязательный ключ, `null` — изменение уже действует.
- Новые отказы 0.6.0 приходят обычным `OneCApiError`: `400 invalid_request` с `extensions.field` вместо
  молчаливого округления и усечения (`unit_price.amount`, `discount_percent`, суммы строк, длины строк
  контрагента), `401 unauthenticated` при `scope` не строкой (коннектор шлёт `scope` строкой).
- Мок 1С: версия расширения `0.6.0+ut-ka-erp`, `/_emit` шлёт `prices.bulk_updated`.

## [0.4.0] — 2026-12-15 — контракт интеграционного API 0.5.0 и вердикт health_check

Копия контракта интеграционного API — 0.5.0 (была 0.1.0). Зависимость от SDK — `v0.4.0` (структурный
health: уровень, причины, возможности).

- `OneCPlugin.health_check` спрашивает 1С (`GET /system/info`, одна попытка) и отдаёт ядру вердикт:
  - `ok` — релиз «проверено», база на месте;
  - `warning` — «версия новее проверенной» или «версия не проверена»;
  - `blocked` — «не поддерживается», статус не из контракта, база перемещена или скопирована
    (`infobase_state = moved_or_copied`), 503 с `extensions.reason` (`api_disabled`, `not_configured`,
    `infobase_moved`; незнакомая причина — `upstream_not_ready`).
  Ответ без вердикта (сбой сети, 401/403, 404, 503 без причины, тело не по контракту) — исключение: ядро
  получает `health_check_failed` и заслон пресета не ставит и не снимает. Возможности 1С — в
  `capabilities`.
- `OneCConnector.get_system_info()` и модель `SystemInfo`.
- Модели по 0.5.0: `Counterparty.tax_identity`, `Order.organization_id`, `Order.counterparty_id`,
  `OrderLine.product_id` могут быть `null`; у `PriceType` нет поля `base`.
- `create_order`: заказ по `external_ref` есть, но `getOrder` отвечает 404 (заказ выведен из интеграции) —
  `OneCApiError` 409 `duplicate_external_ref` с пояснением, а не безликий `not_found`.
- Мок 1С: `GET /system/info`, состояния базы (`app.state.system`, `POST /_control` с `system_api`,
  `system_status`, `system_infobase_state`), 503 с `extensions.reason`; `infobase_id` — UUID, версия
  расширения — `0.5.0+ut-ka-erp`.

## [0.3.1] — 2026-12-09

- Исправлено: `OneCPlugin.write` отбрасывает служебные ключи движка Фловеона (`_idempotency_key`,
  `_mode` и любые с `_`). Раньше запись `counterparty` / `order` из workflow падала валидацией тела
  (`extra_forbidden`). Ключ идемпотентности 1С остаётся производным (по `external_ref` или налоговой
  идентификации), ключ шага движка в 1С не передаётся.
- Мок 1С для e2e пресетов: JWKS с адреса среды Фловеона (`jwks_url`), режим `extended` (несколько
  складов, архивный товар, отрицательный доступный остаток), служебные `GET /_state`,
  `POST /_control`, `POST /_emit` (подписанные события в приёмник Фловеона); сумма строки заказа —
  с ручной скидкой.

## [0.3.0] — 2026-12-06 — интеграционный API `intelbit_1C`

Несовместимо с 0.2.0: другой конфиг, другие методы `OneCConnector`, другие типы событий.

- Один протокол — интеграционный API расширения `intelbit_1C`, контракт 0.1.0 (копия в
  `contracts/integration/`). Удалены клиенты OData, EnterpriseData и HTTP-сервиса `/api/orders/`.
- Доступ: JWT, который подписывает коннектор (`JwtSigner`, RS256, `typ=at+jwt`, скоп `integration.sync`), JWKS для
  публикации, mTLS. Basic и OAuth Client Credentials удалены.
- Ключ идемпотентности задаёт вызывающий; по умолчанию — UUID v5 от `external_ref` заказа или налоговой
  идентификации контрагента. Заказ по тому же `external_ref` возвращается, а не создаётся второй раз.
- Ошибки — `OneCApiError` по Problem (`code`, `extensions`, `retry_after`). Повторы — только сбой транспорта, 408,
  429, 5xx; `Retry-After` больше `max_retry_after_sec` возвращается вызывающему.
- События `product.updated`, `price.updated`, `stock.updated`, `order.status_changed` в конверте `IntegrationEvent`;
  `X-Event-Id` и `X-Event-Type` сверяются с телом, dedup — по `event_id` тела.
- Дедуп событий — `webhooks.claim()` / `webhooks.release()` (async, Redis синхронный или `redis.asyncio`);
  `release` после неудачной обработки, чтобы повтор доставки из 1С не потерялся. `deduplicate()` удалён.
- Надёжность: `api.base_url` только `https://` (`http://` — с `api.allow_insecure_http`); идентификаторы в путях и
  списках проверяются как UUID; одно HTTP-соединение на коннектор (`aclose()`, `async with`); дробный `Decimal`
  без точного представления числом JSON — `ValueError`, а не тихое округление; повтор курсора — `bad_response`;
  подпись вебхука с не-ASCII символами — `WebhookSignatureError`, а не 500.
- Плагин ядра Фловеона: `OneCPlugin` (`ConnectorPlugin` из floweon-sdk v0.3.1), entry point
  `intelbit.connector.onec`; read/write по сущностям контракта, `jwks` для публикации ключа, события —
  `product_updated` и т. д. с `idempotency_key = event_id`. `OneCApiError.status_code` — для разбора ошибок SDK.
- Проверки входа: флаги конфига (`allow_insecure_http`, `webhooks.enabled`) принимают только `true`/`false`,
  `1`/`0`, `yes`/`no`, `on`/`off`, иное — `ConfigurationError`; `limit` выгрузок — целое 1…500 (`ValueError`);
  событие с типом не по форме контракта отклоняется (400), а не игнорируется; `read order` требует `id` или
  `external_system` + `external_id`.
- Мок 1С и контрактные тесты сверяют запросы и ответы со схемами контракта.
- Зависимости: добавлены `pyjwt[crypto]` и `intelbit-floweon-sdk`; удалены `pyyaml`, `lxml`, `tenacity`, `python-dateutil`.


### Изменено

- Переименование river → floweon (имя продукта Интелбит.Фловеон, D-1 от 21.07.2026):
  пакет `intelbit_river_connector_onec` → `intelbit_floweon_connector_onec`, dist-имя
  `intelbit-river-connector-onec` → `intelbit-floweon-connector-onec`, репозиторий
  `intelbit-river-connector-onec` → `intelbit-floweon-connector-onec`. Прежнее имя продукта — Интелбит:Река.
