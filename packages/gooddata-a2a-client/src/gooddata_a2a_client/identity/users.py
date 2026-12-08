# (C) 2026 GoodData Corporation
"""Map the orchestrator's identity for a user to a GoodData user id."""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Mapping

import httpx
from pydantic import SecretStr

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import AuthError, AuthRejected, ConfigError, ProtocolError, TransientError, UserNotFound
from gooddata_a2a_client.identity.base import IdentityContext

_logger = get_logger(__name__)

_JSON_API = "application/vnd.gooddata.api+json"
_LOOKUP_TIMEOUT_S = 30.0

UserMapping = Mapping[str, str] | Callable[[str], str | None | Awaitable[str | None]]


class MappingUserResolver:
    """Look the user up in your own table: a dict, or a function you supply.

    The common case is one technical GoodData user per tenant, when every user of one end customer
    may see the same data: map the tenant id to that user.
    """

    def __init__(self, mapping: UserMapping) -> None:
        """Create the resolver.

        Args:
            mapping: A dict from your identity to a GoodData user id, or a function (sync or async)
                that returns the user id, or None when there is none.
        """
        self._mapping = mapping

    async def resolve(self, user: str, context: IdentityContext) -> str:
        """Return the mapped GoodData user id.

        Args:
            user: Your identity for the end user, such as a tenant id.
            context: Unused.

        Returns:
            The GoodData user id.

        Raises:
            UserNotFound: The mapping has no entry for `user`.
        """
        if isinstance(self._mapping, Mapping):
            user_id = self._mapping.get(user)
        else:
            result = self._mapping(user)
            user_id = await result if inspect.isawaitable(result) else result
        if not user_id:
            raise UserNotFound(detail="No GoodData user is mapped to this identity.")
        return user_id

    def __repr__(self) -> str:
        kind = "dict" if isinstance(self._mapping, Mapping) else "callback"
        return f"MappingUserResolver({kind})"


class EmailUserResolver:
    """Find the GoodData user whose email matches, through the entities API.

    Chat platforms such as Teams may return an address with different casing than GoodData stores,
    and the API compares exactly, so the address is tried as given and then in lowercase. Found ids
    are cached; a miss is not, so a user added later works without a restart.
    """

    def __init__(
        self,
        lookup_token: str | SecretStr,
        *,
        ttl_s: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the resolver.

        Args:
            lookup_token: A GoodData API token allowed to list the organization's users. It is used
                only for this lookup, never for the user's own requests.
            ttl_s: How long a found user id is reused.
            clock: Monotonic clock in seconds; injectable for tests.

        Raises:
            ConfigError: The lookup token is empty.
        """
        secret = lookup_token if isinstance(lookup_token, SecretStr) else SecretStr(lookup_token)
        if not secret.get_secret_value().strip():
            raise ConfigError("EmailUserResolver needs a GoodData token that may list users.")
        self._token = secret
        self._ttl_s = ttl_s
        self._clock = clock
        self._cache: dict[str, tuple[str, float]] = {}

    async def resolve(self, user: str, context: IdentityContext) -> str:
        """Return the GoodData user id for an email address.

        Args:
            user: The end user's email address.
            context: The shared HTTP pool and host.

        Returns:
            The GoodData user id.

        Raises:
            UserNotFound: No GoodData user has this email, in either spelling, or more than one does.
            AuthRejected: GoodData refused the lookup token.
            TransientError: GoodData could not be reached or answered with a server error.
        """
        email = user.strip()
        key = email.lower()
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and cached[1] > now:
            return cached[0]
        if not email:
            raise UserNotFound(detail="The email address is empty.")
        if "@" not in email:
            # A GoodData user id here would only miss in the lookup; say what is wrong instead.
            raise UserNotFound(detail="This is not an email address; pass the user's email, not a GoodData user id.")
        for candidate in dict.fromkeys((email, key)):
            user_id = await self._lookup(candidate, context)
            if user_id is not None:
                self._cache[key] = (user_id, now + self._ttl_s)
                return user_id
        raise UserNotFound(detail="No GoodData user has this email address.")

    async def _lookup(self, email: str, context: IdentityContext) -> str | None:
        try:
            response = await context.http.get(
                f"{context.host}/api/v1/entities/users",
                params={"filter": f"email=='{_rsql_quoted(email)}'"},
                headers=request_headers(f"Bearer {self._token.get_secret_value()}", accept=_JSON_API),
                timeout=_LOOKUP_TIMEOUT_S,
            )
        except httpx.TransportError as error:
            raise TransientError(detail=f"User lookup failed: {type(error).__name__}") from error
        if response.status_code in (401, 403):
            raise AuthRejected(
                "I could not look you up in GoodData.",
                detail=f"User lookup returned HTTP {response.status_code}; the lookup token needs permission "
                "to list users.",
            )
        if response.status_code == 429 or response.status_code >= 500:
            raise TransientError(detail=f"User lookup returned HTTP {response.status_code}.")
        if response.is_error:
            raise AuthError(detail=f"User lookup returned HTTP {response.status_code}: {response.text[:300]}")
        try:
            data = response.json().get("data") or []
        except (ValueError, AttributeError) as error:
            raise ProtocolError(detail="User lookup did not return a JSON:API document.") from error
        # Only an exact match counts, so a filter that matched more broadly than meant never signs
        # someone in as another person; two users with one email is refused, not guessed.
        matches = [
            u
            for u in data
            if isinstance(u, dict) and str((u.get("attributes") or {}).get("email", "")).lower() == email.lower()
        ]
        if len(matches) > 1:
            raise UserNotFound(detail="More than one GoodData user has this email address, so none is chosen.")
        return str(matches[0]["id"]) if matches else None

    def __repr__(self) -> str:
        return "EmailUserResolver(lookup_token=SecretStr('**********'))"


def _rsql_quoted(value: str) -> str:
    # RSQL quoted-string escaping: the backslash first, then the enclosing quote.
    return value.replace("\\", "\\\\").replace("'", "\\'")
