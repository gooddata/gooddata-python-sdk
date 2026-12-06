# (C) 2026 GoodData Corporation
"""Find the GoodData user behind a token the client did not sign itself."""

from __future__ import annotations

import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable

import httpx
from pydantic import SecretStr

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client.errors import AuthError, AuthRejected, ProtocolError, TransientError
from gooddata_a2a_client.identity.base import IdentityContext

_TIMEOUT_S = 10.0


class ProfileLookup:
    """Return the GoodData user id a bearer token belongs to, from `GET /api/v1/profile`.

    Conversations are keyed by the GoodData user, so two people never share one; a provider whose
    token comes from elsewhere (a passthrough, OAuth) uses this to learn who the token names.
    Results are cached by the SHA-256 of the token, never the token itself; failures are not.
    """

    def __init__(
        self, *, ttl_s: float = 900.0, max_entries: int = 10_000, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Create the lookup.

        Args:
            ttl_s: How long a found user id is reused for the same token.
            max_entries: How many tokens are remembered; the least recently used is dropped first.
            clock: Monotonic clock in seconds; injectable for tests.
        """
        self._ttl_s = ttl_s
        self._max_entries = max_entries
        self._clock = clock
        self._cache: OrderedDict[str, tuple[str, float]] = OrderedDict()

    async def user_id(self, token: SecretStr, context: IdentityContext) -> str:
        """Return the GoodData user id `token` belongs to.

        Raises:
            AuthRejected: GoodData refused the token.
            TransientError: GoodData was busy or unreachable.
            AuthError: The profile request failed otherwise.
            ProtocolError: The answer had no user id.
        """
        key = hashlib.sha256(token.get_secret_value().encode()).hexdigest()
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and cached[1] > now:
            self._cache.move_to_end(key)
            return cached[0]
        user_id = await self._fetch(token, context)
        self._cache[key] = (user_id, now + self._ttl_s)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)
        return user_id

    async def _fetch(self, token: SecretStr, context: IdentityContext) -> str:
        try:
            response = await context.http.get(
                f"{context.host}/api/v1/profile",
                headers=request_headers(f"Bearer {token.get_secret_value()}"),
                timeout=_TIMEOUT_S,
            )
        except httpx.TransportError as error:
            raise TransientError(detail=f"Profile lookup failed: {type(error).__name__}") from error
        if response.status_code in (401, 403):
            raise AuthRejected(detail=f"GoodData refused the token (HTTP {response.status_code}).")
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientError(detail=f"Profile lookup returned HTTP {response.status_code}.")
        if response.is_error:
            raise AuthError(detail=f"Profile lookup returned HTTP {response.status_code}.")
        try:
            user_id = response.json().get("userId")
        except (ValueError, AttributeError) as error:
            raise ProtocolError(detail="The profile was not a JSON object.") from error
        if not isinstance(user_id, str) or not user_id:
            raise ProtocolError(detail="The profile has no userId.")
        return user_id

    def __repr__(self) -> str:
        return f"ProfileLookup(ttl_s={self._ttl_s}, max_entries={self._max_entries})"
