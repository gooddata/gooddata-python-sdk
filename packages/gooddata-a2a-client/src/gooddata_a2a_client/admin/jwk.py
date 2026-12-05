# (C) 2026 GoodData Corporation
"""Register the key GoodData uses to check per-user JWTs, as an organization admin.

GoodData registers an RSA key as a JWK with its X.509 certificate: `x5c` must hold a certificate
of the same key and `x5t` that certificate's SHA-1 thumbprint, or the JWK is refused. A
self-signed certificate is enough. `self_signed_certificate()` makes one from a private key; when
the key lives in a KMS, make the certificate there, since a certificate carries only the public key.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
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
CERTIFICATE_DAYS = 3650
_PRIVATE_MARKER = b"PRIVATE KEY"


class JwkInfo(BaseModel):
    """A registered JWK, without its key material.

    Attributes:
        kid: The key id; per-user JWTs name it in their `kid` header.
        alg: The signing algorithm, such as `RS256`.
        key_size: The RSA modulus length in bits.
        n_sha256: SHA-256 of the modulus, hex, to compare with a local key.
    """

    model_config = ConfigDict(frozen=True)

    kid: str
    alg: str
    key_size: int
    n_sha256: str


def jwk_from_certificate(certificate_pem: bytes | str, kid: str) -> CatalogRsaSpecification:
    """Build the RSA JWK GoodData accepts from an X.509 certificate of the signing key.

    Args:
        certificate_pem: The certificate, PEM encoded (`-----BEGIN CERTIFICATE-----`).
        kid: The key id to register it under.

    Returns:
        The JWK content: `n` and `e` of the certificate's key, `x5c` with the certificate and
        `x5t` with its SHA-1 thumbprint.

    Raises:
        ConfigError: The PEM holds a private key or no certificate, the key is not RSA, or it is
            shorter than 2048 bits.
    """
    data = certificate_pem.encode() if isinstance(certificate_pem, str) else certificate_pem
    if _PRIVATE_MARKER in data:
        raise ConfigError(detail="This is a private key. Register its certificate; see self_signed_certificate().")
    if not kid.strip():
        raise ConfigError(detail="A JWK needs a key id.")
    try:
        certificate = x509.load_pem_x509_certificate(data)
    except ValueError as error:
        raise ConfigError(detail="The file is not a PEM encoded X.509 certificate.") from error
    key = certificate.public_key()
    if not isinstance(key, rsa.RSAPublicKey):
        raise ConfigError(detail="GoodData checks per-user JWTs with RS256, so the key must be an RSA key.")
    if key.key_size < MIN_KEY_BITS:
        raise ConfigError(detail=f"The key has {key.key_size} bits; use at least {MIN_KEY_BITS}.")
    der = certificate.public_bytes(serialization.Encoding.DER)
    numbers = key.public_numbers()
    return CatalogRsaSpecification(
        alg="RS256",
        e=_b64url_int(numbers.e),
        kid=kid,
        kty="RSA",
        n=_b64url_int(numbers.n),
        use="sig",
        # RFC 7517: x5c is standard base64 of the DER, x5t is base64url of its SHA-1, both as GoodData checks them.
        x5c=[base64.b64encode(der).decode()],
        x5t=_b64url(hashlib.sha1(der).digest()),
    )


def self_signed_certificate(
    private_key_pem: bytes | str, *, common_name: str = "gooddata-a2a-client", days: int = CERTIFICATE_DAYS
) -> bytes:
    """Make a self-signed certificate of an RSA private key, for `register_jwk()`.

    The private key is only read in memory; the certificate holds the public key alone.

    Args:
        private_key_pem: The RSA private key, PEM encoded and not encrypted.
        common_name: The certificate's subject and issuer name.
        days: How long the certificate is valid.

    Returns:
        The certificate, PEM encoded.

    Raises:
        ConfigError: The PEM is not an unencrypted RSA private key.
    """
    data = private_key_pem.encode() if isinstance(private_key_pem, str) else private_key_pem
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError) as error:
        raise ConfigError(detail="The file is not an unencrypted PEM private key.") from error
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ConfigError(detail="GoodData checks per-user JWTs with RS256, so the key must be an RSA key.")
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def register_jwk(sdk: GoodDataSdk, kid: str, certificate_pem: bytes | str) -> UpsertOutcome:
    """Create or replace the JWK `kid` in the organization.

    Args:
        sdk: A `GoodDataSdk` signed in with an organization admin token.
        kid: The key id; your `PerUserJwt` must use the same one.
        certificate_pem: An X.509 certificate of the signing key, PEM encoded.

    Returns:
        `CREATED` or `UPDATED`.
    """
    spec = jwk_from_certificate(certificate_pem, kid)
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
    sdk: GoodDataSdk, *, old_kid: str, new_kid: str, new_certificate_pem: bytes | str, retire_old: bool = False
) -> None:
    """Register a new key next to the old one, and optionally remove the old one.

    Rotate in two steps: register the new key, move your signer to `new_kid`, and once no token
    signed with the old key is still in use (15 minutes by default), call again with
    `retire_old=True`, or call `delete_jwk()`.

    Args:
        sdk: A `GoodDataSdk` signed in with an organization admin token.
        old_kid: The key id in use now.
        new_kid: The key id to add.
        new_certificate_pem: An X.509 certificate of the new key, PEM encoded.
        retire_old: Delete `old_kid` after the new key is registered.

    Raises:
        ConfigError: The key ids are the same, or `old_kid` is not registered.
    """
    if old_kid == new_kid:
        raise ConfigError(detail="Rotate to a new key id; registering the same id replaces the key at once.")
    if old_kid not in {jwk.id for jwk in sdk.catalog_organization.list_jwks()}:
        raise ConfigError(detail=f"No JWK {old_kid!r} is registered.")
    register_jwk(sdk, new_kid, new_certificate_pem)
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
    """Write a new RSA 2048 key for development: `<kid>.private.pem` (mode 0600) and `<kid>.cert.pem`.

    The certificate is self-signed and ready for `register_jwk()`. For production, keep the
    private key in your KMS or secret store.

    Args:
        directory: Where to write the files; it must exist.
        kid: The key id, used in the file names.

    Returns:
        The private key path and the certificate path.

    Raises:
        ConfigError: A file of that name exists, or the kid is not usable as a file name.
    """
    if not kid.strip() or Path(kid).name != kid:
        raise ConfigError(detail=f"The key id {kid!r} cannot be used as a file name.")
    folder = Path(directory)
    private_path, certificate_path = folder / f"{kid}.private.pem", folder / f"{kid}.cert.pem"
    existing = [p for p in (private_path, certificate_path) if p.exists()]
    if existing:
        raise ConfigError(detail=f"{existing[0]} exists; choose another key id or directory.")
    key = rsa.generate_private_key(public_exponent=65537, key_size=MIN_KEY_BITS)
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    certificate = self_signed_certificate(private, common_name=kid)
    _write_new(private_path, private, 0o600)
    _write_new(certificate_path, certificate, 0o644)
    _logger.warning("Wrote a development key and certificate to %s: do not use them in production.", folder)
    return private_path, certificate_path


def _write_new(path: Path, content: bytes, mode: int) -> None:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError as error:
        raise ConfigError(detail=f"{path} exists; choose another key id or directory.") from error
    with os.fdopen(descriptor, "wb") as file:
        file.write(content)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64url_int(number: int) -> str:
    return _b64url(number.to_bytes((number.bit_length() + 7) // 8 or 1, "big"))


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
