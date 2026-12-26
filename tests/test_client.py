"""IntegrationApiClient: повторы, Retry-After, ключ идемпотентности, Problem, тело, mTLS."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import NameOID
from floweon_sdk.entrypoint import _error
from pytest_httpx import HTTPXMock

from intelbit_floweon_connector_onec import ConfigurationError, JwtSigner, OneCApiError
from intelbit_floweon_connector_onec.client import IntegrationApiClient, dumps_body

BASE = "https://1c.test/hs/intelbit-1c-integration/v1"
KEY = "6f9619ff-8b86-4d01-b42d-00cf4fc964ff"


def _problem(status: int, code: str, **ext: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"type": "about:blank", "title": code, "status": status, "code": code}
    if ext:
        body["extensions"] = ext
    return body


def _self_signed(tmp_path: Path, pem: str) -> tuple[str, str]:
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "floweon-test")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())  # type: ignore[arg-type]
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())  # type: ignore[arg-type]
    )
    cert_path, key_path = tmp_path / "client.crt", tmp_path / "client.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_text(pem)
    return str(cert_path), str(key_path)


@pytest.fixture
async def client(config: dict[str, Any]) -> AsyncIterator[IntegrationApiClient]:
    c = IntegrationApiClient(config["api"], JwtSigner(config["auth"]))
    c.sleeps: list[float] = []  # type: ignore[attr-defined]

    async def fake_sleep(delay: float) -> None:
        c.sleeps.append(delay)  # type: ignore[attr-defined]

    c._sleep = fake_sleep  # type: ignore[method-assign]
    yield c
    await c.aclose()


class TestRetry:
    async def test_5xx_retried_with_same_idempotency_key(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(status_code=500, json=_problem(500, "internal_error"))
        httpx_mock.add_response(status_code=201, json={"id": "x"})
        status, data = await client.post("/orders", {"a": 1}, KEY)
        assert (status, data) == (201, {"id": "x"})
        keys = {r.headers["Idempotency-Key"] for r in httpx_mock.get_requests()}
        assert keys == {KEY}

    async def test_4xx_not_retried(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            status_code=404, json=_problem(404, "not_found", field="counterparty_id")
        )
        with pytest.raises(OneCApiError) as info:
            await client.post("/orders", {}, KEY)
        assert (info.value.code, info.value.extensions) == (
            "not_found",
            {"field": "counterparty_id"},
        )
        assert not info.value.retryable
        assert len(httpx_mock.get_requests()) == 1

    async def test_short_retry_after_is_waited(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            status_code=503,
            json=_problem(503, "upstream_unavailable"),
            headers={"Retry-After": "7"},
        )
        httpx_mock.add_response(json={"items": []})
        await client.get("/warehouses")
        assert client.sleeps == [7.0]  # type: ignore[attr-defined]

    async def test_long_retry_after_returned_to_caller(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        # API выключен константой: 1С просит прийти через 5 минут — коннектор не спит.
        httpx_mock.add_response(
            status_code=503,
            json=_problem(503, "upstream_unavailable"),
            headers={"Retry-After": "300"},
        )
        with pytest.raises(OneCApiError) as info:
            await client.get("/warehouses")
        assert (info.value.retry_after, info.value.retryable) == (300, True)
        assert client.sleeps == []  # type: ignore[attr-defined]

    async def test_transport_error_retried(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_exception(httpx.ConnectError("нет связи"))
        httpx_mock.add_response(json={"items": []})
        assert await client.get("/warehouses") == {"items": []}
        assert client.sleeps == [1.0]  # type: ignore[attr-defined]

    async def test_silent_port_two_attempts_and_safe_write(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        """Порт молчит: вызов укладывается в предел ядра (30 с), запись можно повторить."""
        for _ in range(2):
            httpx_mock.add_exception(httpx.ConnectTimeout(""))
        with pytest.raises(OneCApiError) as info:
            await client.post("/orders", {"a": 1}, KEY)
        assert (info.value.code, info.value.title) == ("transport_error", "ConnectTimeout")
        assert client.sleeps == [1.0]  # type: ignore[attr-defined]
        error = _error(info.value)["_error"]
        assert (error["transient"], error["retry_safe_write"]) == (True, True)
        timeouts = [r.extensions["timeout"] for r in httpx_mock.get_requests()]
        assert [(t["connect"], t["read"]) for t in timeouts] == [(5.0, 30.0)] * 2

    async def test_connection_lost_after_first_attempt_keeps_key(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        """1С упала посреди записи: первая попытка могла выполниться, дубль исключает ключ."""
        httpx_mock.add_exception(httpx.ReadError(""))
        for _ in range(2):
            httpx_mock.add_exception(httpx.ConnectTimeout(""))
        with pytest.raises(OneCApiError):
            await client.post("/orders", {"a": 1}, KEY)
        assert [r.headers["Idempotency-Key"] for r in httpx_mock.get_requests()] == [KEY] * 3

    async def test_read_timeout_is_not_safe_write(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        """Ответа не дождались — 1С могла выполнить запись: все попытки, повтор не безопасен."""
        for _ in range(5):
            httpx_mock.add_exception(httpx.ReadTimeout(""))
        with pytest.raises(OneCApiError) as info:
            await client.post("/orders", {"a": 1}, KEY)
        assert _error(info.value)["_error"]["retry_safe_write"] is False
        assert len({r.headers["Idempotency-Key"] for r in httpx_mock.get_requests()}) == 1

    async def test_gives_up_after_five_attempts(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        for _ in range(5):
            httpx_mock.add_response(status_code=502, text="Bad Gateway")
        with pytest.raises(OneCApiError) as info:
            await client.get("/warehouses")
        assert info.value.code == "bad_response"
        assert client.sleeps == [1.0, 2.0, 4.0, 8.0]  # type: ignore[attr-defined]


class TestRequest:
    async def test_headers(self, client: IntegrationApiClient, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json={"items": []})
        await client.get("/warehouses")
        request = httpx_mock.get_requests()[0]
        assert request.headers["Authorization"].startswith("Bearer ")
        assert "Idempotency-Key" not in request.headers
        assert request.headers["User-Agent"].startswith("intelbit-floweon-connector-onec/")

    async def test_body_is_deterministic(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(status_code=201, json={})
        await client.post("/orders", {"b": Decimal("1.5"), "a": Decimal("2"), "c": "ж"}, KEY)
        content = httpx_mock.get_requests()[0].content
        assert content == '{"a":2,"b":1.5,"c":"ж"}'.encode()
        assert json.loads(content) == {"a": 2, "b": 1.5, "c": "ж"}

    @pytest.mark.parametrize("value", ["NaN", "Infinity", "1.00000000000000001"])
    def test_dumps_rejects_inexact_decimal(self, value: str) -> None:
        with pytest.raises(ValueError):
            dumps_body({"q": Decimal(value)})

    def test_dumps_keeps_exact_fraction(self) -> None:
        assert dumps_body({"q": Decimal("0.10"), "n": Decimal("1E+3")}) == b'{"n":1000,"q":0.1}'

    async def test_connection_reused(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json={"items": []})
        httpx_mock.add_response(json={"items": []})
        await client.get("/warehouses")
        first = client._client
        await client.get("/warehouses")
        assert first is not None and client._client is first

    def test_dumps_rejects_unknown_types(self) -> None:
        with pytest.raises(TypeError):
            dumps_body({"a": object()})

    async def test_non_object_response(
        self, client: IntegrationApiClient, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json=[1, 2])
        with pytest.raises(OneCApiError, match="bad_response"):
            await client.get("/warehouses")


class TestConfig:
    def test_base_url_required(self, config: dict[str, Any]) -> None:
        with pytest.raises(ConfigurationError, match=r"api\.base_url"):
            IntegrationApiClient({}, JwtSigner(config["auth"]))

    @pytest.mark.parametrize("url", ["http://1c.test", "ftp://1c.test", "1c.test"])
    def test_https_required(self, config: dict[str, Any], url: str) -> None:
        with pytest.raises(ConfigurationError, match="https"):
            IntegrationApiClient({"base_url": url}, JwtSigner(config["auth"]))

    @pytest.mark.parametrize("flag", [True, "true", "1"])
    def test_http_only_explicitly(self, config: dict[str, Any], flag: object) -> None:
        api = {"base_url": "http://1c.test", "allow_insecure_http": flag}
        IntegrationApiClient(api, JwtSigner(config["auth"]))

    @pytest.mark.parametrize("flag", ["false", "0", "", "no"])
    def test_string_false_keeps_https_only(self, config: dict[str, Any], flag: str) -> None:
        # В пресете флаг приходит строкой после ${ENV}: "false" — не разрешение.
        api = {"base_url": "http://1c.test", "allow_insecure_http": flag}
        with pytest.raises(ConfigurationError, match="https"):
            IntegrationApiClient(api, JwtSigner(config["auth"]))

    @pytest.mark.parametrize("flag", ["нет", "fasle", "disabled", "2"])
    def test_unknown_flag_rejected(self, config: dict[str, Any], flag: str) -> None:
        # Опечатка не должна молча открыть http.
        api = {"base_url": "http://1c.test", "allow_insecure_http": flag}
        with pytest.raises(ConfigurationError, match="allow_insecure_http"):
            IntegrationApiClient(api, JwtSigner(config["auth"]))

    def test_mtls_cert_loaded(self, config: dict[str, Any], tmp_path: Path) -> None:
        cert, key = _self_signed(tmp_path, config["auth"]["private_key"])
        api = {**config["api"], "client_cert_path": cert, "client_key_path": key}
        IntegrationApiClient(api, JwtSigner(config["auth"]))

    def test_mtls_unreadable_fails_closed(self, config: dict[str, Any], tmp_path: Path) -> None:
        api = {
            **config["api"],
            "client_cert_path": str(tmp_path / "нет.pem"),
            "client_key_path": str(tmp_path / "нет.key"),
        }
        with pytest.raises(ConfigurationError, match="mTLS"):
            IntegrationApiClient(api, JwtSigner(config["auth"]))

    def test_mtls_pair(self, config: dict[str, Any]) -> None:
        api = {**config["api"], "client_cert_path": "/tmp/c.pem"}
        with pytest.raises(ConfigurationError, match="mTLS"):
            IntegrationApiClient(api, JwtSigner(config["auth"]))
