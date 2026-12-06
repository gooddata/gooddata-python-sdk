# (C) 2026 GoodData Corporation
"""One token for every call: local runs, demos and service lanes."""

from __future__ import annotations

from pydantic import SecretStr

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.identity.base import Credential, IdentityContext

_logger = get_logger(__name__)


class StaticToken:
    """Run every call as the owner of one API token.

    GoodData applies permissions and data filters to whoever the token names, so every end user
    sees the token owner's data. Use it for local runs, demos and internal tools where everyone may
    see the same data; use `PerUserJwt` for real end users.
    """

    def __init__(self, token: str | SecretStr) -> None:
        """Create the provider.

        Args:
            token: A GoodData API token or personal access token.

        Raises:
            ConfigError: The token is empty.
        """
        secret = token if isinstance(token, SecretStr) else SecretStr(token)
        if not secret.get_secret_value().strip():
            raise ConfigError("GoodData API token is empty.")
        self._credential = Credential(token=secret)
        self._warned = False

    async def credential_for(self, user: str | None, context: IdentityContext) -> Credential:
        """Return the static credential, whoever the user is.

        Args:
            user: Ignored except for a one-time warning that it is not applied.
            context: Unused.

        Returns:
            The same credential for every call.
        """
        if user is not None and not self._warned:
            self._warned = True
            _logger.warning(
                "StaticToken ignores the end user: every call runs as the token's owner and sees the "
                "owner's data. Use PerUserJwt so GoodData applies each user's permissions."
            )
        return self._credential

    def describe(self) -> str:
        """Return a description without the token."""
        return "static token"

    def __repr__(self) -> str:
        return "StaticToken(token=SecretStr('**********'))"
