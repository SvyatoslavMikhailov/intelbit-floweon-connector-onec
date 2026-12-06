"""Корневой conftest.py тестов — sys.path для импорта мока, тестовый ключ и конфиг."""

import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

WEBHOOK_SECRET = "test-webhook-secret-32-bytes-long"


def make_pem(bits: int = 2048) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture(scope="session")
def private_pem() -> str:
    """Тестовый ключ подписи — создаётся при запуске, в репозитории ключей нет."""
    return make_pem()


@pytest.fixture
def config(private_pem: str) -> dict[str, Any]:
    return {
        "api": {"base_url": "https://1c.test/hs/intelbit-1c-integration/v1"},
        "auth": {
            "issuer": "https://floweon.test",
            "audience": "intelbit-1c-integration",
            "kid": "floweon-2026-12",
            "private_key": private_pem,
        },
        "webhooks": {"webhook_secret": WEBHOOK_SECRET},
    }
