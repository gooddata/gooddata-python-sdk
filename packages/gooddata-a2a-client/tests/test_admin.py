# (C) 2026 GoodData Corporation
import base64
import hashlib
import logging
import stat
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from gooddata_a2a_client import ConfigError
from gooddata_a2a_client.admin import (
    delete_jwk,
    generate_dev_keypair,
    list_jwks,
    public_jwk_from_pem,
    register_jwk,
    rotate_jwk,
)
from gooddata_sdk import CatalogJwk, UpsertOutcome
from gooddata_sdk.catalog.organization.entity_model.jwk import CatalogJwkDocument

from tests.conftest import KeyPair


def public_pem(keys: KeyPair) -> bytes:
    return keys.public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def b64url_int(text: str) -> int:
    return int.from_bytes(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)), "big")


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


def test_public_jwk_carries_the_key_numbers_and_empty_certificate_fields(rsa_keypair: KeyPair) -> None:
    spec = public_jwk_from_pem(public_pem(rsa_keypair), "k1")
    numbers = rsa_keypair.public_key.public_numbers()
    assert (spec.kty, spec.alg, spec.use, spec.kid) == ("RSA", "RS256", "sig", "k1")
    assert b64url_int(spec.n) == numbers.n
    assert b64url_int(spec.e) == numbers.e == 65537
    assert "=" not in spec.n + spec.e
    assert (spec.x5c, spec.x5t) == ([], "")
    # The API client model accepts the empty certificate fields.
    document = CatalogJwkDocument(data=CatalogJwk.init("k1", spec)).to_api()
    assert document.data.attributes.content.x5c == []


def test_private_small_and_non_rsa_keys_are_rejected(rsa_keypair: KeyPair) -> None:
    with pytest.raises(ConfigError, match="private key"):
        public_jwk_from_pem(rsa_keypair.private_pem, "k1")
    small = rsa.generate_private_key(public_exponent=65537, key_size=1024).public_key()
    curve = ec.generate_private_key(ec.SECP256R1()).public_key()
    encode = {"encoding": serialization.Encoding.PEM, "format": serialization.PublicFormat.SubjectPublicKeyInfo}
    with pytest.raises(ConfigError, match="1024 bits"):
        public_jwk_from_pem(small.public_bytes(**encode), "k1")
    with pytest.raises(ConfigError, match="RSA"):
        public_jwk_from_pem(curve.public_bytes(**encode), "k1")
    with pytest.raises(ConfigError, match="not a PEM"):
        public_jwk_from_pem("garbage", "k1")
    with pytest.raises(ConfigError, match="key id"):
        public_jwk_from_pem(public_pem(rsa_keypair), " ")


def test_register_list_rotate_and_delete(rsa_keypair: KeyPair) -> None:
    org = sdk()
    pem = public_pem(rsa_keypair)
    assert register_jwk(org, "k1", pem) == UpsertOutcome.CREATED
    assert register_jwk(org, "k1", pem.decode()) == UpsertOutcome.UPDATED
    (info,) = list_jwks(org)
    modulus = rsa_keypair.public_key.public_numbers().n
    assert (info.kid, info.alg, info.key_size) == ("k1", "RS256", 2048)
    assert info.n_sha256 == hashlib.sha256(modulus.to_bytes(256, "big")).hexdigest()

    rotate_jwk(org, old_kid="k1", new_kid="k2", new_public_pem=pem)
    assert [i.kid for i in list_jwks(org)] == ["k1", "k2"]
    rotate_jwk(org, old_kid="k2", new_kid="k3", new_public_pem=pem, retire_old=True)
    assert [i.kid for i in list_jwks(org)] == ["k1", "k3"]
    with pytest.raises(ConfigError, match="new key id"):
        rotate_jwk(org, old_kid="k1", new_kid="k1", new_public_pem=pem)
    with pytest.raises(ConfigError, match="No JWK 'gone'"):
        rotate_jwk(org, old_kid="gone", new_kid="k4", new_public_pem=pem)

    delete_jwk(org, "k1")
    with pytest.raises(ConfigError, match="No JWK 'k1'"):
        delete_jwk(org, "k1")


def test_dev_keypair_is_private_and_never_overwritten(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        private_path, public_path = generate_dev_keypair(tmp_path, "dev")
    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600
    assert "do not use it in production" in caplog.text
    spec = public_jwk_from_pem(public_path.read_bytes(), "dev")
    private = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
    assert isinstance(private, rsa.RSAPrivateKey)
    assert b64url_int(spec.n) == private.public_key().public_numbers().n
    with pytest.raises(ConfigError, match="exists"):
        generate_dev_keypair(tmp_path, "dev")
    with pytest.raises(ConfigError, match="file name"):
        generate_dev_keypair(tmp_path, "../escape")
