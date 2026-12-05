# (C) 2026 GoodData Corporation
"""Sign a short-lived JWT per end user, so GoodData applies that user's permissions."""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import SecretStr

from gooddata_a2a_client.errors import ConfigError, IdentityMissing
from gooddata_a2a_client.identity.base import Credential, IdentityContext, UserResolver

JWT_LIFETIME_S = 15 * 60
# Sign again this long before expiry, so a token never lapses in the middle of a long turn.
JWT_RENEW_MARGIN_S = 5 * 60
# Above this many cached users, expired tokens are pruned on the next signing.
_PRUNE_THRESHOLD = 10_000

Signer = Callable[[Mapping[str, Any], Mapping[str, Any]], str | Awaitable[str]]


class PerUserJwt:
    """Sign an RS256 JWT for each end user with your registered key.

    Register the public half once per GoodData organization (`gd-a2a setup jwk`); keep the private
    half in your vault or KMS. On every call the provider resolves the end user to a GoodData user
    id, then reuses that user's cached token or signs a new one with `sub` = the user id, header
    `kid` = your key id, a unique `jti` and a 15-minute lifetime. A new user needs a GoodData user,
    never a new key.
    """

    def __init__(
        self,
        *,
        kid: str,
        users: UserResolver,
        private_key: str | bytes | SecretStr | None = None,
        private_key_file: str | Path | None = None,
        signer: Signer | None = None,
        lifetime_s: int = JWT_LIFETIME_S,
        renew_margin_s: int = JWT_RENEW_MARGIN_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Create the provider. Give exactly one of `private_key`, `private_key_file` or `signer`.

        Args:
            kid: The key id the public key is registered under in GoodData.
            users: Maps the orchestrator's identity to a GoodData user id.
            private_key: The RSA private key as PEM text.
            private_key_file: Path to a PEM file holding the RSA private key.
            signer: A function (sync or async) that receives the claims and the header and returns
                the compact JWT, for keys held in a KMS or HSM that never leave it.
            lifetime_s: Token lifetime in seconds.
            renew_margin_s: Sign again when a cached token has less than this many seconds left.
            clock: Wall clock in seconds since the epoch; injectable for tests.

        Raises:
            ConfigError: No key source or more than one, an unreadable key, a key that is not RSA, or
                a renew margin not shorter than the lifetime.
        """
        if not kid.strip():
            raise ConfigError("PerUserJwt needs the key id (kid) the public key is registered under.")
        sources = [s for s in (private_key, private_key_file, signer) if s is not None]
        if len(sources) != 1:
            raise ConfigError("PerUserJwt needs exactly one of private_key, private_key_file or signer.")
        if not 0 <= renew_margin_s < lifetime_s:
            raise ConfigError("PerUserJwt renew_margin_s must be shorter than lifetime_s.")
        self.kid = kid
        self._users = users
        self._signer = signer
        self._key = None if signer is not None else _load_key(private_key, private_key_file)
        self._lifetime_s = lifetime_s
        self._renew_margin_s = renew_margin_s
        self._clock = clock
        self._tokens: dict[str, tuple[SecretStr, float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def credential_for(self, user: str | None, context: IdentityContext) -> Credential:
        """Return a JWT credential for the end user, signing a new token only when needed.

        Args:
            user: The orchestrator's identity for the end user.
            context: The shared HTTP pool and host, used by the resolver.

        Returns:
            The credential naming the user's GoodData id.

        Raises:
            IdentityMissing: `user` is None or empty.
            UserNotFound: The resolver found no GoodData user.
        """
        if user is None or not user.strip():
            raise IdentityMissing(detail="PerUserJwt was called without an end user.")
        user_id = await self._users.resolve(user, context)
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            cached = self._tokens.get(user_id)
            now = self._clock()
            if cached is not None and cached[1] - now > self._renew_margin_s:
                return Credential(token=cached[0], user_id=user_id)
            token, expires = await self._sign(user_id, now)
            if len(self._tokens) >= _PRUNE_THRESHOLD:
                self._prune(now)
            self._tokens[user_id] = (token, expires)
            return Credential(token=token, user_id=user_id)

    async def _sign(self, user_id: str, now: float) -> tuple[SecretStr, float]:
        expires = now + self._lifetime_s
        claims = {"sub": user_id, "iat": int(now), "exp": int(expires), "jti": uuid.uuid4().hex}
        headers = {"kid": self.kid, "alg": "RS256", "typ": "JWT"}
        if self._key is not None:
            token = jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": self.kid})
        elif self._signer is not None:
            result = self._signer(claims, headers)
            token = await result if inspect.isawaitable(result) else result
        else:
            raise ConfigError(detail="PerUserJwt has neither a key nor a signer.")
        return SecretStr(token), expires

    def _prune(self, now: float) -> None:
        for user_id in [u for u, (_, expires) in self._tokens.items() if expires <= now]:
            del self._tokens[user_id]
            self._locks.pop(user_id, None)

    @property
    def public_key(self) -> RSAPublicKey | None:
        """The public half of the signing key; None when a signer callback signs."""
        return self._key.public_key() if self._key is not None else None

    def describe(self) -> str:
        """Return a description naming the key id, without key material."""
        return f"per-user JWT (kid={self.kid})"

    def __repr__(self) -> str:
        source = "signer" if self._signer is not None else "private_key"
        return f"PerUserJwt(kid={self.kid!r}, {source}=..., users={self._users!r})"


def _load_key(private_key: str | bytes | SecretStr | None, private_key_file: str | Path | None) -> RSAPrivateKey:
    if private_key_file is not None:
        try:
            pem = Path(private_key_file).read_bytes()
        except OSError as error:
            raise ConfigError(detail=f"Cannot read the private key file: {error.strerror}") from error
    elif isinstance(private_key, SecretStr):
        pem = private_key.get_secret_value().encode()
    elif isinstance(private_key, str):
        pem = private_key.encode()
    else:
        pem = private_key or b""
    try:
        key = load_pem_private_key(pem, password=None)
    except (ValueError, TypeError) as error:
        raise ConfigError(detail="The private key is not an unencrypted PEM private key.") from error
    if not isinstance(key, RSAPrivateKey):
        raise ConfigError(detail="The private key must be an RSA key for RS256.")
    return key
