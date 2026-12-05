# (C) 2026 GoodData Corporation
"""Register the public key GoodData uses to check per-user JWTs, as an organization admin."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import BaseModel, ConfigDict

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import ConfigError

try:
    from gooddata_sdk import CatalogJwk, CatalogRsaSpecification, GoodDataSdk, UpsertOutcome
except ImportError as error:  # the extra is not installed
    raise ImportError(
        "gooddata_a2a_client.admin needs the admin extra: pip install gooddata-a2a-client[admin]"
    ) from error

_logger = get_logger(__name__)

MIN_KEY_BITS = 2048
_PRIVATE_MARKER = "PRIVATE KEY"


class JwkInfo(BaseModel):
    """A registered JWK, without its key material.

    Attributes:
        kid: The key id; per-user JWTs name it in their `kid` header.
        alg: The signing algorithm, such as `RS256`.
        key_size: The RSA modulus length in bits.
        n_sha256: SHA-256 of the modulus, hex, to compare with a local public key.
    """

    model_config = ConfigDict(frozen=True)

    kid: str
    alg: str
    key_size: int
    n_sha256: str


def public_jwk_from_pem(pem: bytes | str, kid: str) -> CatalogRsaSpecification:
    """Build the RSA JWK of a public key.

    The certificate fields `x5c` and `x5t` are left empty: a signing key from a KMS rarely has a
    certificate, and GoodData checks the signature with `n` and `e` alone.

    Args:
        pem: The RSA public key, PEM encoded (`-----BEGIN PUBLIC KEY-----`).
        kid: The key id to register it under.

    Returns:
        The JWK content for `register_jwk()`.

    Raises:
        ConfigError: The PEM holds a private key, is not an RSA public key, or the key is shorter
            than 2048 bits.
    """
    data = pem.encode() if isinstance(pem, str) else pem
    if _PRIVATE_MARKER.encode() in data:
        raise ConfigError(detail="This is a private key. Register the public key: openssl rsa -in key.pem -pubout")
    if not kid.strip():
        raise ConfigError(detail="A JWK needs a key id.")
    try:
        key = serialization.load_pem_public_key(data)
    except (ValueError, TypeError, UnsupportedAlgorithm) as error:
        raise ConfigError(detail="The file is not a PEM encoded public key.") from error
    if not isinstance(key, rsa.RSAPublicKey):
        raise ConfigError(detail="GoodData checks per-user JWTs with RS256, so the key must be an RSA key.")
    if key.key_size < MIN_KEY_BITS:
        raise ConfigError(detail=f"The key has {key.key_size} bits; use at least {MIN_KEY_BITS}.")
    numbers = key.public_numbers()
    return CatalogRsaSpecification(
        alg="RS256", e=_b64url(numbers.e), kid=kid, kty="RSA", n=_b64url(numbers.n), use="sig", x5c=[], x5t=""
    )


def register_jwk(sdk: GoodDataSdk, kid: str, public_pem: bytes | str) -> UpsertOutcome:
    """Create or replace the JWK `kid` in the organization.

    Args:
        sdk: A `GoodDataSdk` signed in with an organization admin token.
        kid: The key id; your `PerUserJwt` must use the same one.
        public_pem: The RSA public key, PEM encoded.

    Returns:
        `CREATED` or `UPDATED`.
    """
    spec = public_jwk_from_pem(public_pem, kid)
    return sdk.catalog_organization.create_or_update_jwk(CatalogJwk.init(kid, spec))


def list_jwks(sdk: GoodDataSdk) -> list[JwkInfo]:
    """List the organization's JWKs.

    Args:
        sdk: A `GoodDataSdk` signed in with an organization admin token.

    Returns:
        One entry per JWK, sorted by key id.
    """
    out = []
    for jwk in sdk.catalog_organization.list_jwks():
        content = jwk.attributes.content if jwk.attributes else None
        modulus = _b64url_decode(content.n) if content and content.n else b""
        out.append(
            JwkInfo(
                kid=jwk.id,
                alg=content.alg if content else "",
                key_size=int.from_bytes(modulus, "big").bit_length(),
                n_sha256=hashlib.sha256(modulus).hexdigest() if modulus else "",
            )
        )
    return sorted(out, key=lambda info: info.kid)


def rotate_jwk(
    sdk: GoodDataSdk, *, old_kid: str, new_kid: str, new_public_pem: bytes | str, retire_old: bool = False
) -> None:
    """Register a new key next to the old one, and optionally remove the old one.

    Rotate in two steps: register the new key, move your signer to `new_kid`, and once no token
    signed with the old key is still in use (15 minutes by default), call again with
    `retire_old=True`, or call `delete_jwk()`.

    Args:
        sdk: A `GoodDataSdk` signed in with an organization admin token.
        old_kid: The key id in use now.
        new_kid: The key id to add.
        new_public_pem: The new RSA public key, PEM encoded.
        retire_old: Delete `old_kid` after the new key is registered.

    Raises:
        ConfigError: The key ids are the same, or `old_kid` is not registered.
    """
    if old_kid == new_kid:
        raise ConfigError(detail="Rotate to a new key id; registering the same id replaces the key at once.")
    if old_kid not in {jwk.id for jwk in sdk.catalog_organization.list_jwks()}:
        raise ConfigError(detail=f"No JWK {old_kid!r} is registered.")
    register_jwk(sdk, new_kid, new_public_pem)
    if retire_old:
        delete_jwk(sdk, old_kid)


def delete_jwk(sdk: GoodDataSdk, kid: str) -> None:
    """Delete the JWK `kid`; tokens signed with it stop working at once.

    Raises:
        ConfigError: No JWK with that id is registered.
    """
    try:
        sdk.catalog_organization.delete_jwk(kid)
    except ValueError as error:
        raise ConfigError(detail=f"No JWK {kid!r} is registered.") from error


def generate_dev_keypair(directory: str | Path, kid: str) -> tuple[Path, Path]:
    """Write a new RSA 2048 key pair for development: `<kid>.private.pem` (mode 0600) and `<kid>.public.pem`.

    For production, keep the private key in your KMS or secret store and register only its
    public key.

    Args:
        directory: Where to write the files; it must exist.
        kid: The key id, used in the file names.

    Returns:
        The private key path and the public key path.

    Raises:
        ConfigError: A file of that name exists, or the kid is not usable as a file name.
    """
    if not kid.strip() or Path(kid).name != kid:
        raise ConfigError(detail=f"The key id {kid!r} cannot be used as a file name.")
    folder = Path(directory)
    private_path, public_path = folder / f"{kid}.private.pem", folder / f"{kid}.public.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=MIN_KEY_BITS)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    _write_new(private_path, private, 0o600)
    _write_new(public_path, public, 0o644)
    _logger.warning("Wrote a development key pair to %s: do not use it in production.", folder)
    return private_path, public_path


def _write_new(path: Path, content: bytes, mode: int) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError as error:
        raise ConfigError(detail=f"{path} exists; choose another key id or directory.") from error
    with os.fdopen(descriptor, "wb") as file:
        file.write(content)


def _b64url(number: int) -> str:
    raw = number.to_bytes((number.bit_length() + 7) // 8 or 1, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
