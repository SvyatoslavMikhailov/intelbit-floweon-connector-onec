"""JwtSigner: формат токена под проверку ядра 1С, JWKS, перевыпуск, fail-closed конфига."""

from __future__ import annotations

from typing import Any

import jwt
import pytest
from conftest import make_pem

from intelbit_floweon_connector_onec import ConfigurationError, JwtSigner


def _auth(config: dict[str, Any]) -> dict[str, Any]:
    return dict(config["auth"])


def _token(signer: JwtSigner) -> str:
    return signer.get_headers()["Authorization"].removeprefix("bearer ")


class TestToken:
    def test_scheme_is_lowercase(self, config: dict[str, Any]) -> None:
        # «Bearer» платформа 1С отклоняет сама, если у пользователя публикации есть пароль.
        assert JwtSigner(_auth(config)).get_headers()["Authorization"].startswith("bearer ")

    def test_header_as_core_expects(self, config: dict[str, Any]) -> None:
        header = jwt.get_unverified_header(_token(JwtSigner(_auth(config))))
        assert header == {"alg": "RS256", "typ": "at+jwt", "kid": "floweon-2026-12"}

    def test_verifies_with_published_jwks(self, config: dict[str, Any]) -> None:
        signer = JwtSigner(_auth(config))
        (jwk,) = signer.jwks()["keys"]
        claims = jwt.decode(
            _token(signer),
            jwt.PyJWK(jwk),
            algorithms=["RS256"],
            audience="intelbit-1c-integration",
            issuer="https://floweon.test",
        )
        assert claims["scope"] == "integration.sync"
        assert claims["exp"] - claims["iat"] == 300
        assert claims["nbf"] == claims["iat"]

    def test_jwks_fields_for_core(self, config: dict[str, Any]) -> None:
        (jwk,) = JwtSigner(_auth(config)).jwks()["keys"]
        assert (jwk["kty"], jwk["alg"], jwk["use"], jwk["kid"]) == (
            "RSA",
            "RS256",
            "sig",
            "floweon-2026-12",
        )
        assert "d" not in jwk, "в JWKS не должно быть закрытой части ключа"

    def test_token_cached_then_reissued(
        self, config: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1_800_000_000]
        monkeypatch.setattr("intelbit_floweon_connector_onec.auth.time.time", lambda: now[0])
        signer = JwtSigner(_auth(config))
        first = _token(signer)
        now[0] += 200
        assert _token(signer) == first
        now[0] += 80  # до exp осталось 20 с — меньше запаса 30 с
        assert _token(signer) != first


class TestFailClosed:
    @pytest.mark.parametrize("key", ["issuer", "audience", "kid"])
    def test_required_keys(self, config: dict[str, Any], key: str) -> None:
        auth = _auth(config)
        auth[key] = " "
        with pytest.raises(ConfigurationError, match=f"auth.{key}"):
            JwtSigner(auth)

    def test_no_private_key(self, config: dict[str, Any]) -> None:
        auth = _auth(config)
        del auth["private_key"]
        with pytest.raises(ConfigurationError, match="private_key"):
            JwtSigner(auth)

    def test_garbage_key_does_not_leak(self, config: dict[str, Any]) -> None:
        auth = _auth(config)
        auth["private_key"] = "секретный-мусор"
        with pytest.raises(ConfigurationError) as info:
            JwtSigner(auth)
        assert "секретный-мусор" not in str(info.value)

    def test_short_key_rejected(self, config: dict[str, Any]) -> None:
        auth = _auth(config)
        auth["private_key"] = make_pem(1024)
        with pytest.raises(ConfigurationError, match="1024"):
            JwtSigner(auth)

    def test_key_from_file(self, config: dict[str, Any], tmp_path: Any) -> None:
        auth = _auth(config)
        path = tmp_path / "key.pem"
        path.write_text(auth.pop("private_key"))
        auth["private_key_path"] = str(path)
        assert JwtSigner(auth).jwks()["keys"]

    def test_missing_key_file(self, config: dict[str, Any], tmp_path: Any) -> None:
        auth = _auth(config)
        del auth["private_key"]
        auth["private_key_path"] = str(tmp_path / "нет.pem")
        with pytest.raises(ConfigurationError, match="private_key_path"):
            JwtSigner(auth)

    def test_ttl_range(self, config: dict[str, Any]) -> None:
        auth = _auth(config)
        auth["token_ttl_sec"] = 86400
        with pytest.raises(ConfigurationError, match="token_ttl_sec"):
            JwtSigner(auth)
