# Changelog

## [Unreleased]

## [0.3.1] — Unreleased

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
