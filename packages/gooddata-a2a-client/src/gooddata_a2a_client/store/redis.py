# (C) 2026 GoodData Corporation
"""Conversation state in Redis, shared by every instance of your orchestrator.

Needs the `redis` extra: `pip install gooddata-a2a-client[redis]`.
"""

from __future__ import annotations

import importlib
from typing import Any, Protocol

from pydantic import ValidationError

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.store.base import ConversationState
from gooddata_a2a_client.store.federation import FederationState

_logger = get_logger(__name__)


class RedisClient(Protocol):
    """The part of `redis.asyncio.Redis` the store uses."""

    async def get(self, name: str) -> Any:
        """Return the value under `name`, or None."""
        ...

    async def set(self, name: str, value: str, ex: int | None = None) -> Any:
        """Save `value` under `name`, expiring after `ex` seconds."""
        ...

    async def delete(self, *names: str) -> Any:
        """Remove `names`."""
        ...


class RedisStore:
    """Keeps conversation state in Redis, as JSON with an expiry.

    Two instances of your orchestrator on the same Redis continue each other's conversations.
    Keys come from `conversation_key()`, so chat ids and user ids never appear in Redis.
    """

    def __init__(self, url: str | None = None, *, client: RedisClient | None = None) -> None:
        """Create the store from a Redis URL or from a client you already have.

        Args:
            url: A Redis URL, such as `redis://localhost:6379/0`.
            client: An async Redis client; it is not closed by `aclose()`.

        Raises:
            ConfigError: Neither or both are given, or the `redis` extra is not installed.
        """
        if (url is None) == (client is None):
            raise ConfigError(detail="Give RedisStore a Redis URL or a client, not both or neither.")
        self._owned = client is None
        # redis.asyncio.Redis has wider signatures than RedisClient spells out, so the attribute is untyped.
        self._client: Any = client
        if client is None:
            # Imported here, so the package imports without the redis extra.
            try:
                redis = importlib.import_module("redis.asyncio")
            except ImportError as error:
                raise ConfigError(
                    detail="RedisStore needs the redis extra: pip install gooddata-a2a-client[redis]"
                ) from error
            self._client = redis.Redis.from_url(url or "", decode_responses=True)

    async def get(self, key: str) -> ConversationState | None:
        """Return the state saved under `key`, or None when there is none, it expired or is unreadable."""
        value = await self._client.get(key)
        if value is None:
            return None
        try:
            return ConversationState.model_validate_json(value)
        except ValidationError:
            _logger.warning("Ignoring unreadable conversation state in Redis.")
            return None

    async def set(self, key: str, state: ConversationState, ttl_s: int) -> None:
        """Save `state` under `key` for `ttl_s` seconds."""
        await self._client.set(key, state.model_dump_json(), ex=ttl_s)

    async def delete(self, key: str) -> None:
        """Remove the state saved under `key`, if any."""
        await self._client.delete(key)

    async def get_federation(self, key: str) -> FederationState | None:
        """Return the federation state saved under `key`, or None when there is none, it expired or is unreadable."""
        value = await self._client.get(key)
        if value is None:
            return None
        try:
            return FederationState.model_validate_json(value)
        except ValidationError:
            _logger.warning("Ignoring unreadable federation state in Redis.")
            return None

    async def set_federation(self, key: str, state: FederationState, ttl_s: int) -> None:
        """Save the federation state under `key` for `ttl_s` seconds."""
        await self._client.set(key, state.model_dump_json(), ex=ttl_s)

    async def delete_federation(self, key: str) -> None:
        """Remove the federation state saved under `key`, if any."""
        await self._client.delete(key)

    async def aclose(self) -> None:
        """Close the Redis connection the store opened from a URL."""
        close = getattr(self._client, "aclose", None)
        if self._owned and close is not None:
            await close()
