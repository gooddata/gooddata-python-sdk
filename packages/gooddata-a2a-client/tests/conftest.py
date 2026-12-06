# (C) 2026 GoodData Corporation
from dataclasses import dataclass

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey


@dataclass(frozen=True)
class KeyPair:
    private_pem: str
    public_key: RSAPublicKey


@pytest.fixture
def anyio_backend() -> str:
    """Run async tests (marked `pytest.mark.anyio`) on asyncio only."""
    return "asyncio"


@pytest.fixture(scope="session")
def rsa_keypair() -> KeyPair:
    """An RSA key generated in memory for the test session; no key is ever committed."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return KeyPair(private_pem=pem, public_key=key.public_key())
