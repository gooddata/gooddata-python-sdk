# (C) 2026 GoodData Corporation
"""Conversation state in process memory: lost on restart, not shared between processes."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar

from gooddata_a2a_client.store.base import ConversationState
from gooddata_a2a_client.store.federation import FederationState

V = TypeVar("V")


class _Expiring(Generic[V]):
    """A least-recently-used dict whose entries expire."""

    def __init__(self, max_entries: int, clock: Callable[[], float]) -> None:
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, tuple[V, float]] = OrderedDict()

    def get(self, key: str) -> V | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[1] <= self._clock():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry[0]

    def set(self, key: str, value: V, ttl_s: int) -> None:
        self._entries[key] = (value, self._clock() + ttl_s)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def delete(self, key: str) -> None:
        self._entries.pop(key, None)

    def __len__(self) -> int:
        return len(self._entries)


class InMemoryStore:
    """Keeps conversation state in a dict, dropping the least recently used entry when full.

    Use it for one process. Behind a load balancer, or to keep conversations across restarts, use
    `RedisStore`.
    """

    def __init__(self, max_entries: int = 10_000, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create the store.

        Args:
            max_entries: How many conversations, and separately federated threads, are kept; the least
                recently used goes first.
            clock: Monotonic clock in seconds; injectable for tests.
        """
        self._conversations: _Expiring[ConversationState] = _Expiring(max_entries, clock)
        self._federations: _Expiring[FederationState] = _Expiring(max_entries, clock)

    async def get(self, key: str) -> ConversationState | None:
        """Return the state saved under `key`, or None when there is none or it expired."""
        return self._conversations.get(key)

    async def set(self, key: str, state: ConversationState, ttl_s: int) -> None:
        """Save `state` under `key` for `ttl_s` seconds."""
        self._conversations.set(key, state, ttl_s)

    async def delete(self, key: str) -> None:
        """Remove the state saved under `key`, if any."""
        self._conversations.delete(key)

    async def get_federation(self, key: str) -> FederationState | None:
        """Return the federation state saved under `key`, or None when there is none or it expired."""
        return self._federations.get(key)

    async def set_federation(self, key: str, state: FederationState, ttl_s: int) -> None:
        """Save the federation state under `key` for `ttl_s` seconds."""
        self._federations.set(key, state, ttl_s)

    async def delete_federation(self, key: str) -> None:
        """Remove the federation state saved under `key`, if any."""
        self._federations.delete(key)

    def __len__(self) -> int:
        return len(self._conversations)
