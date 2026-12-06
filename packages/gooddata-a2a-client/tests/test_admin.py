# (C) 2026 GoodData Corporation
import base64
import hashlib
import logging
import stat
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from gooddata_a2a_client import ConfigError
from gooddata_a2a_client.admin import (
    delete_jwk,
    generate_dev_keypair,
    jwk_from_certificate,
    list_jwks,
    register_jwk,
    rotate_jwk,
    self_signed_certificate,
)
from gooddata_sdk import CatalogJwk, UpsertOutcome
from gooddata_sdk.catalog.organization.entity_model.jwk import CatalogJwkDocument

from tests.conftest import KeyPair


def b64url_int(text: str) -> int:
    return int.from_bytes(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)), "big")


def unpadded_b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class FakeOrganization:
    """The JWK methods of `sdk.catalog_organization`, in memory."""

    def __init__(self) -> None:
        self.jwks: dict[str, CatalogJwk] = {}

    def create_or_update_jwk(self, jwk: CatalogJwk) -> UpsertOutcome:
        outcome = UpsertOutcome.UPDATED if jwk.id in self.jwks else UpsertOutcome.CREATED
        self.jwks[jwk.id] = jwk
        return outcome

    def list_jwks(self) -> list[CatalogJwk]:
        return list(self.jwks.values())

    def delete_jwk(self, jwk_id: str) -> None:
        if self.jwks.pop(jwk_id, None) is None:
            raise ValueError(f"Can not delete {jwk_id} jwk. This jwk does not exist.")


class FakeSdk:
    def __init__(self) -> None:
        self.catalog_organization = FakeOrganization()


def sdk() -> Any:
    return FakeSdk()


@pytest.fixture(scope="module")
def certificate(rsa_keypair: KeyPair) -> bytes:
    return self_signed_certificate(rsa_keypair.private_pem, common_name="test")


def test_jwk_carries_the_key_and_a_matching_certificate(rsa_keypair: KeyPair, certificate: bytes) -> None:
    spec = jwk_from_certificate(certificate, "k1")
    numbers = rsa_keypair.public_key.public_numbers()
    assert (spec.kty, spec.alg, spec.use, spec.kid) == ("RSA", "RS256", "sig", "k1")
    assert b64url_int(spec.n) == numbers.n
    assert b64url_int(spec.e) == numbers.e == 65537
    # The rules GoodData checks: x5c is standard base64 of a certificate of the same key, and
    # x5t is the unpadded base64url SHA-1 of that DER.
    (encoded,) = spec.x5c
    der = base64.b64decode(encoded, validate=True)
    parsed = x509.load_der_x509_certificate(der).public_key()
    assert isinstance(parsed, rsa.RSAPublicKey)
    assert parsed.public_numbers().n == numbers.n
    assert spec.x5t == unpadded_b64url(hashlib.sha1(der).digest())
    document = CatalogJwkDocument(data=CatalogJwk.init("k1", spec)).to_api()
    assert document.data.attributes.content.x5t == spec.x5t


def test_self_signed_certificate_is_long_lived_and_named(certificate: bytes) -> None:
    parsed = x509.load_pem_x509_certificate(certificate)
    assert parsed.subject == parsed.issuer
    assert parsed.subject.rfc4514_string() == "CN=test"
    assert (parsed.not_valid_after_utc - parsed.not_valid_before_utc).days >= 3650


def test_bad_inputs_are_rejected(rsa_keypair: KeyPair, certificate: bytes) -> None:
    with pytest.raises(ConfigError, match="private key"):
        jwk_from_certificate(rsa_keypair.private_pem, "k1")
    public = rsa_keypair.public_key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    with pytest.raises(ConfigError, match="X.509 certificate"):
        jwk_from_certificate(public, "k1")
    with pytest.raises(ConfigError, match="key id"):
        jwk_from_certificate(certificate, " ")

    def pem(key: Any) -> bytes:
        return key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )

    small = self_signed_certificate(pem(rsa.generate_private_key(public_exponent=65537, key_size=1024)))
    with pytest.raises(ConfigError, match="1024 bits"):
        jwk_from_certificate(small, "k1")
    with pytest.raises(ConfigError, match="RSA"):
        self_signed_certificate(pem(ec.generate_private_key(ec.SECP256R1())))
    with pytest.raises(ConfigError, match="private key"):
        self_signed_certificate("garbage")


def test_register_list_rotate_and_delete(rsa_keypair: KeyPair, certificate: bytes) -> None:
    org = sdk()
    assert register_jwk(org, "k1", certificate) == UpsertOutcome.CREATED
    assert register_jwk(org, "k1", certificate.decode()) == UpsertOutcome.UPDATED
    (info,) = list_jwks(org)
    modulus = rsa_keypair.public_key.public_numbers().n
    assert (info.kid, info.alg, info.key_size) == ("k1", "RS256", 2048)
    assert info.n_sha256 == hashlib.sha256(modulus.to_bytes(256, "big")).hexdigest()

    rotate_jwk(org, old_kid="k1", new_kid="k2", new_certificate_pem=certificate)
    assert [i.kid for i in list_jwks(org)] == ["k1", "k2"]
    rotate_jwk(org, old_kid="k2", new_kid="k3", new_certificate_pem=certificate, retire_old=True)
    assert [i.kid for i in list_jwks(org)] == ["k1", "k3"]
    with pytest.raises(ConfigError, match="new key id"):
        rotate_jwk(org, old_kid="k1", new_kid="k1", new_certificate_pem=certificate)
    with pytest.raises(ConfigError, match="No JWK 'gone'"):
        rotate_jwk(org, old_kid="gone", new_kid="k4", new_certificate_pem=certificate)

    delete_jwk(org, "k1")
    with pytest.raises(ConfigError, match="No JWK 'k1'"):
        delete_jwk(org, "k1")


def test_dev_keypair_is_private_and_never_overwritten(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        private_path, certificate_path = generate_dev_keypair(tmp_path, "dev")
    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600
    assert "do not use them in production" in caplog.text
    spec = jwk_from_certificate(certificate_path.read_bytes(), "dev")
    private = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
    assert isinstance(private, rsa.RSAPrivateKey)
    assert b64url_int(spec.n) == private.public_key().public_numbers().n
    with pytest.raises(ConfigError, match="exists"):
        generate_dev_keypair(tmp_path, "dev")
    private_path.unlink()
    with pytest.raises(ConfigError, match="exists"):
        generate_dev_keypair(tmp_path, "dev")
    assert not private_path.exists()
    with pytest.raises(ConfigError, match="file name"):
        generate_dev_keypair(tmp_path, "../escape")
