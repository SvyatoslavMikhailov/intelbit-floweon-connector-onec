# Копия контракта интеграционного API

`openapi.yaml` — копия контракта интеграционного API расширения `intelbit_1C`. Источник истины —
репозиторий `intelbit-1c-extension`, файл `contracts/integration/openapi.yaml`. Здесь копию не правят: меняют
источник, затем копируют заново и обновляют эту запись. Копия публичная: в источнике
— только внешнее поведение API, без деталей реализации расширения.

- версия контракта: 0.1.0
- коммит источника: `724d22f25aa89842885fb72a0846f24c946c7866` (`main`)
- sha256: `acc24bc53eb7bcebda85772bd03b114eda44884e0252cacf47333dbf459b52a1`

Контрактный тест `test_vendored_contract_matches_source` сверяет хеш копии с этой записью — ловит ручную правку
копии. С источником CI не сверяет: репозиторий расширения закрыт; сверка — командой ниже.

Сверка с источником (локально, нужен доступ к `intelbit-1c-extension`):

```bash
git -C ../intelbit-1c-extension show <коммит>:contracts/integration/openapi.yaml | diff - contracts/integration/openapi.yaml
```
