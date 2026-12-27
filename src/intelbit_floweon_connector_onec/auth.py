"""Токен для интеграционного API 1С: коннектор сам подписывает JWT.

1С проверяет токен по своим настройкам доверия интеграционного API (issuer, audience, адрес JWKS).
Открытый ключ публикует среда Фловеона: тело ответа — ``JwtSigner.jwks()``.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from intelbit_floweon_connector_onec.exceptions import ConfigurationError

SCOPE = "integration.sync"
# Ядро 1С проверяет RS256 длинной арифметикой на BSL: ключ меньше 2048 бит слаб,
# больше 4096 — медленно.
_MIN_KEY_BITS = 2048
_MAX_KEY_BITS = 4096
# Перевыпуск за 30 с до истечения; допуск часов в 1С — 60 с.
_REFRESH_BEFORE_SEC = 30


class JwtSigner:
    """Выпускает access-token RFC 9068 (RS256, ``typ=at+jwt``, ``kid``) для интеграционного API."""

    def __init__(self, config: dict[str, Any]) -> None:
        for key in ("issuer", "audience", "kid"):
            if not str(config.get(key) or "").strip():
                raise ConfigurationError(f"Не задан обязательный ключ auth.{key}")
        self._issuer = str(config["issuer"])
        self._audience = str(config["audience"])
        self._kid = str(config["kid"])
        self._subject = str(config.get("subject") or self._issuer)
        self._ttl = int(config.get("token_ttl_sec", 300))
        if not 60 <= self._ttl <= 3600:
            raise ConfigurationError("auth.token_ttl_sec вне диапазона 60…3600")
        self._key = _load_private_key(config)
        self._token: str | None = None
        self._expires_at = 0

    def get_headers(self) -> dict[str, str]:
        """Заголовок ``Authorization``; токен перевыпускается незадолго до истечения."""
        now = int(time.time())
        if self._token is None or now >= self._expires_at - _REFRESH_BEFORE_SEC:
            self._token, self._expires_at = self._issue(now)
        # Строчными: ровно «Bearer» платформа 1С отклоняет сама (401 без тела, до кода
        # расширения), если у пользователя публикации есть пароль. По RFC 9110 регистр не важен.
        return {"Authorization": f"bearer {self._token}"}

    def jwks(self) -> dict[str, Any]:
        """JWKS с открытым ключом — публикует среда Фловеона по адресу из константы 1С."""
        jwk: dict[str, Any] = jwt.algorithms.RSAAlgorithm.to_jwk(
            self._key.public_key(), as_dict=True
        )
        jwk.update({"kid": self._kid, "alg": "RS256", "use": "sig"})
        return {"keys": [jwk]}

    def _issue(self, now: int) -> tuple[str, int]:
        exp = now + self._ttl
        claims = {
            "iss": self._issuer,
            "aud": self._audience,
            "sub": self._subject,
            "scope": SCOPE,
            "iat": now,
            "nbf": now,
            "exp": exp,
            "jti": str(uuid.uuid4()),
        }
        token = jwt.encode(
            claims, self._key, algorithm="RS256", headers={"kid": self._kid, "typ": "at+jwt"}
        )
        return token, exp


def _load_private_key(config: dict[str, Any]) -> RSAPrivateKey:
    pem = config.get("private_key")
    path = config.get("private_key_path")
    if not pem and not path:
        raise ConfigurationError(
            "Не задан ключ подписи: auth.private_key или auth.private_key_path"
        )
    try:
        data = str(pem).encode() if pem else Path(str(path)).read_bytes()
    except OSError as exc:
        raise ConfigurationError("Не читается файл auth.private_key_path") from exc
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError) as exc:
        # Текст исключения может цитировать ключ — не передаём его дальше.
        raise ConfigurationError("Ключ подписи auth.* не читается как PEM без пароля") from exc
    if not isinstance(key, RSAPrivateKey):
        raise ConfigurationError("Ключ подписи auth.* должен быть RSA")
    if not _MIN_KEY_BITS <= key.key_size <= _MAX_KEY_BITS:
        raise ConfigurationError(
            f"Ключ подписи: {key.key_size} бит, нужно {_MIN_KEY_BITS}…{_MAX_KEY_BITS}"
        )
    return key
