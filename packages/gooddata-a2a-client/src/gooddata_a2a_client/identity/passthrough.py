# (C) 2026 GoodData Corporation
"""Use a GoodData token your platform already holds for the user."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import SecretStr

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client.errors import IdentityMissing
from gooddata_a2a_client.identity.base import Credential, IdentityContext
from gooddata_a2a_client.identity.profile import ProfileLookup

TokenFrom = Callable[[str | None], str | SecretStr | None | Awaitable[str | SecretStr | None]]


class BearerPassthrough:
    """Run each call with the GoodData token your platform holds for the end user.

    For platforms that log their users in to GoodData themselves, through GoodData's OIDC or OAuth,
    and keep each user's access token. The client never stores the token: `token_from(user)` is
    called on every request, so a refreshed token is picked up at once.
    """

    def __init__(
        self, token_from: TokenFrom, *, resolve_user: bool = True, profiles: ProfileLookup | None = None
    ) -> None:
        """Create the provider.

        Args:
            token_from: Returns the user's GoodData access token, sync or async, or None when your
                platform has none for that user.
            resolve_user: Look up the GoodData user each token names (cached), so conversations are
                kept per GoodData user; without it they are kept per the `user` you pass.
            profiles: The lookup to use; a new `ProfileLookup` when None.
        """
        self._token_from = token_from
        self._profiles = (profiles or ProfileLookup()) if resolve_user else None

    async def credential_for(self, user: str | None, context: IdentityContext) -> Credential:
        """Return the credential for `user`'s token.

        Raises:
            IdentityMissing: `token_from` returned no token for the user.
            AuthRejected: GoodData refused the token while looking up its user.
        """
        value = await settle(self._token_from(user))
        token = value if isinstance(value, SecretStr) else SecretStr(value or "")
        if not token.get_secret_value().strip():
            raise IdentityMissing(detail="token_from returned no GoodData token for this user.")
        user_id = await self._profiles.user_id(token, context) if self._profiles is not None else None
        return Credential(token=token, user_id=user_id)

    def describe(self) -> str:
        """Return a description without any token."""
        return "bearer passthrough"

    def __repr__(self) -> str:
        return f"BearerPassthrough(resolve_user={self._profiles is not None})"
