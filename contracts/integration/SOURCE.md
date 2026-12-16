# Копия контракта интеграционного API

`openapi.yaml` — копия контракта интеграционного API расширения `intelbit_1C`. Источник истины —
репозиторий `intelbit-1c-extension`, файл `contracts/integration/openapi.yaml`. Здесь копию не правят: меняют
источник, затем копируют заново и обновляют эту запись. Копия публичная: в источнике
— только внешнее поведение API, без деталей реализации расширения.

- версия контракта: 0.6.0
- коммит источника: `795368111914306e99fbef257e72bce5d2092f4a` (`main`)
- sha256: `dae13f407e6d8682bc3614779e5718cccf354dc724727097b9b225a1f95fbe6d`

Контрактный тест `test_vendored_contract_matches_source` сверяет хеш копии с этой записью — ловит ручную правку
копии. С источником CI не сверяет: репозиторий расширения закрыт; сверка — командой ниже.

Сверка с источником (локально, нужен доступ к `intelbit-1c-extension`):

```bash
git -C ../intelbit-1c-extension show <коммит>:contracts/integration/openapi.yaml | diff - contracts/integration/openapi.yaml
```
