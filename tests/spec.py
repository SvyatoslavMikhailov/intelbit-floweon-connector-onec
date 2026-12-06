"""Проверка тел по схемам копии контракта ``contracts/integration/openapi.yaml``."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

SPEC_PATH = Path(__file__).parent.parent / "contracts" / "integration" / "openapi.yaml"


@cache
def spec() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    return data


@cache
def _validator(ref: str) -> Draft202012Validator:
    # Корень несёт components: ссылки "#/components/schemas/…" разрешаются как в спецификации.
    root = {"$ref": ref, "components": spec()["components"]}
    return Draft202012Validator(root, format_checker=FormatChecker())


def errors(schema_name: str, instance: Any) -> list[str]:
    """Ошибки тела по схеме ``components/schemas/<schema_name>``; пусто — тело по контракту."""
    validator = _validator(f"#/components/schemas/{schema_name}")
    return [
        f"{'/'.join(str(p) for p in e.absolute_path)}: {e.message}"
        for e in validator.iter_errors(instance)
    ]


def assert_valid(schema_name: str, instance: Any) -> None:
    found = errors(schema_name, instance)
    assert not found, f"{schema_name} не по контракту: {found}"


def list_errors(item_schema: str, instance: Any) -> list[str]:
    """Ошибки ответа ``{items: [...]}`` без курсора (справочники, findOrders)."""
    if not isinstance(instance, dict) or not isinstance(instance.get("items"), list):
        return ["нет массива items"]
    return [err for item in instance["items"] for err in errors(item_schema, item)]
