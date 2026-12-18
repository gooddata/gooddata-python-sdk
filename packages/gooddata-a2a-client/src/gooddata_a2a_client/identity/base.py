# (C) 2026 GoodData Corporation
"""The contracts every auth provider and user resolver follows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import httpx
from pydantic import SecretStr


@dataclass(frozen=True)
class Credential:
    """What one request to GoodData runs as.

    Attributes:
        token: The bearer token for this request only. Its repr never shows the value.
        user_id: The GoodData user the token names, when the provider knows it; None for a static
            token, whose owner the client never looks up.
    """

    token: SecretStr
    user_id: str | None = None

    def authorization(self) -> str:
        """Return the value of the `Authorization` header for this credential."""
        return f"Bearer {self.token.get_secret_value()}"


@dataclass(frozen=True)
class IdentityContext:
    """What a provider may use to resolve a user: the shared HTTP pool and the GoodData host.

    Attributes:
        http: The client's one `httpx.AsyncClient`, shared by every user and every call.
        host: The normalized GoodData host, such as `https://analytics.example.com`.
    """

    http: httpx.AsyncClient
    host: str


@runtime_checkable
class AuthProvider(Protocol):
    """Turns the orchestrator's user into a GoodData credential, once per request.

    The provider is called for every request, never once per client: one client serves many end
    users, and consecutive calls belong to different people.
    """

    async def credential_for(self, user: str | None, context: IdentityContext) -> Credential:
        """Return the credential one request runs with.

        Args:
            user: The orchestrator's identity for the end user (an email, a tenant id, an
                external id), or None when the orchestrator has none.
            context: The shared HTTP pool and host.

        Returns:
            The credential for this request.
        """
        ...

    def describe(self) -> str:
        """Return a one-line description for diagnostics, without any key material."""
        ...


@runtime_checkable
class UserResolver(Protocol):
    """Maps the orchestrator's identity for a user to a GoodData user id."""

    async def resolve(self, user: str, context: IdentityContext) -> str:
        """Return the GoodData user id for `user`.

        Args:
            user: The orchestrator's identity for the end user.
            context: The shared HTTP pool and host.

        Returns:
            The GoodData user id, used as the JWT `sub`.

        Raises:
            UserNotFound: No GoodData user matches.
        """
        ...
