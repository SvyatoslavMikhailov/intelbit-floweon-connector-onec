"""Контрактные тесты ``OneCPlugin.health_check``: вердикт по ``GET /system/info`` мока 1С.

Запуск: uv run pytest -m contract -v
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mock_onec_server.main import INFOBASE_ID, create_app

from intelbit_floweon_connector_onec import OneCApiError, OneCConnector
from intelbit_floweon_connector_onec.plugin import OneCPlugin

pytestmark = pytest.mark.contract


@pytest.fixture
def setup(config: dict[str, Any]) -> tuple[OneCPlugin, FastAPI]:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    app = create_app(OneCConnector(config).jwks())
    return OneCPlugin(config, _transport=httpx.ASGITransport(app=app)), app


def _codes(health: Any) -> list[str]:
    return [r["code"] for r in health.reasons]


async def test_verified_base_is_ok(setup: tuple[OneCPlugin, FastAPI]) -> None:
    plugin, _ = setup
    health = await plugin.health_check()
    assert health.level == "ok"
    assert health.healthy is True
    assert health.reasons == []
    assert INFOBASE_ID in health.message
    assert health.capabilities["ЗаписьЗаказа"] == {"available": True, "reason": ""}


@pytest.mark.parametrize(
    ("status", "level", "code"),
    [
        ("версия новее проверенной", "warning", "compatibility_newer"),
        ("версия не проверена", "warning", "compatibility_unverified"),
        ("не поддерживается", "blocked", "compatibility_unsupported"),
    ],
)
async def test_compatibility_status(
    setup: tuple[OneCPlugin, FastAPI], status: str, level: str, code: str
) -> None:
    plugin, app = setup
    app.state.system["status"] = status
    health = await plugin.health_check()
    assert (health.level, _codes(health)) == (level, [code])
    assert health.healthy is (level != "blocked")


async def test_moved_base_blocked_by_system_info(setup: tuple[OneCPlugin, FastAPI]) -> None:
    plugin, app = setup
    app.state.system["infobase_state"] = "moved_or_copied"
    health = await plugin.health_check()
    assert (health.level, _codes(health)) == ("blocked", ["infobase_moved"])
    # Прочие пути у такой базы — 503 infobase_moved; /system/info отвечает 200.
    with pytest.raises(OneCApiError) as exc:
        await plugin.read("organization", {})
    assert exc.value.extensions["reason"] == "infobase_moved"


@pytest.mark.parametrize("reason", ["api_disabled", "not_configured"])
async def test_api_not_ready_is_blocked(setup: tuple[OneCPlugin, FastAPI], reason: str) -> None:
    plugin, app = setup
    app.state.system["api"] = reason
    health = await plugin.health_check()
    assert (health.level, _codes(health)) == ("blocked", [reason])
    assert health.healthy is False


async def test_unknown_reason_is_blocked(setup: tuple[OneCPlugin, FastAPI]) -> None:
    plugin, app = setup
    app.state.system["api"] = "license_expired"
    health = await plugin.health_check()
    assert (health.level, _codes(health)) == ("blocked", ["upstream_not_ready"])
    assert "license_expired" in health.message


async def test_transient_503_gives_no_verdict(setup: tuple[OneCPlugin, FastAPI]) -> None:
    """503 без ``extensions.reason`` — исключение (вердикта нет), и ровно одна попытка."""
    plugin, app = setup
    app.state.fail_next = [(503, 1), (503, 1)]
    with pytest.raises(OneCApiError) as exc:
        await plugin.health_check()
    assert exc.value.status == 503
    assert [path for _, path, _ in app.state.requests] == ["/system/info"]


class _Outage(httpx.AsyncBaseTransport):
    """1С за выключаемым портом: ``error`` — соединения нет."""

    def __init__(self, app: FastAPI) -> None:
        self._inner = httpx.ASGITransport(app=app)
        self.error: httpx.TransportError | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.error is not None:
            raise self.error
        return await self._inner.handle_async_request(request)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectTimeout(""),
        httpx.ConnectError("refused"),
        # Сертификат и DNS httpx отдаёт тем же ConnectError: причина видна в тексте вердикта.
        httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
    ],
)
async def test_unreachable_blocks_after_second_check(
    config: dict[str, Any], error: httpx.TransportError
) -> None:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    transport = _Outage(create_app(OneCConnector(config).jwks()))
    plugin = OneCPlugin(config, _transport=transport)
    transport.error = error
    with pytest.raises(OneCApiError):
        await plugin.health_check()
    for _ in range(2):
        health = await plugin.health_check()
        assert (health.level, _codes(health)) == ("blocked", ["upstream_unreachable"])
        assert str(error) in health.message
    # 1С вернулась — вердикт сразу, счёт заново.
    transport.error = None
    assert (await plugin.health_check()).level == "ok"
    transport.error = error
    with pytest.raises(OneCApiError):
        await plugin.health_check()
    # Ответа не дождались, но соединение было — это не недоступность.
    transport.error = httpx.ReadTimeout("")
    with pytest.raises(OneCApiError):
        await plugin.health_check()
    transport.error = error
    with pytest.raises(OneCApiError):
        await plugin.health_check()


async def test_auth_failure_gives_no_verdict(config: dict[str, Any]) -> None:
    config["api"].update(base_url="http://1c.test", allow_insecure_http=True)
    stranger = dict(config, auth={**config["auth"], "issuer": "https://stranger.test"})
    app = create_app(OneCConnector(config).jwks())
    plugin = OneCPlugin(stranger, _transport=httpx.ASGITransport(app=app))
    with pytest.raises(OneCApiError) as exc:
        await plugin.health_check()
    assert exc.value.status == 401


async def test_sdk_maps_failure_to_inconclusive(setup: tuple[OneCPlugin, FastAPI]) -> None:
    """Через точку входа SDK сбой проверки — ``warning`` с ``health_check_failed``, не ``ok``."""
    from floweon_sdk.entrypoint import PluginEntrypoint

    plugin, app = setup
    app.state.fail_next = [(503, 1)]
    entrypoint = PluginEntrypoint.__new__(PluginEntrypoint)
    entrypoint._connector = plugin  # без загрузки класса по имени: нужен плагин с моком
    result = await entrypoint.health({"_timeout_sec": 5})
    assert result["level"] == "warning"
    assert [r["code"] for r in result["reasons"]] == ["health_check_failed"]
