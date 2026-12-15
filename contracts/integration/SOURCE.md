# Копия контракта интеграционного API

`openapi.yaml` — копия контракта интеграционного API расширения `intelbit_1C`. Источник истины —
репозиторий `intelbit-1c-extension`, файл `contracts/integration/openapi.yaml`. Здесь копию не правят: меняют
источник, затем копируют заново и обновляют эту запись. Копия публичная: в источнике
— только внешнее поведение API, без деталей реализации расширения.

- версия контракта: 0.5.0
- коммит источника: `d5d62cea25cb3d53114b9d147af6f219d9ebdafe` — до слияния в `main`; после слияния здесь — коммит `main` (файл не меняется,
  sha256 тот же)
- sha256: `04c44336b355129e03bcdd6d3cf75b31eb032d073eebb14a3f942bc1ddfdeca2`

Контрактный тест `test_vendored_contract_matches_source` сверяет хеш копии с этой записью — ловит ручную правку
копии. С источником CI не сверяет: репозиторий расширения закрыт; сверка — командой ниже.

Сверка с источником (локально, нужен доступ к `intelbit-1c-extension`):

```bash
git -C ../intelbit-1c-extension show <коммит>:contracts/integration/openapi.yaml | diff - contracts/integration/openapi.yaml
```
