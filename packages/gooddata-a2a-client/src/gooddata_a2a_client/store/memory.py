# (C) 2026 GoodData Corporation
"""Conversation state in process memory: lost on restart, not shared between processes."""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable

from gooddata_a2a_client.store.base import ConversationState


class InMemoryStore:
    """Keeps conversation state in a dict, dropping the least recently used entry when full.

    Use it for one process. Behind a load balancer, or to keep conversations across restarts, use
    `RedisStore`.
    """

    def __init__(self, max_entries: int = 10_000, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create the store.

        Args:
            max_entries: How many conversations are kept; the least recently used goes first.
            clock: Monotonic clock in seconds; injectable for tests.
        """
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, tuple[ConversationState, float]] = OrderedDict()

    async def get(self, key: str) -> ConversationState | None:
        """Return the state saved under `key`, or None when there is none or it expired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[1] <= self._clock():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry[0]

    async def set(self, key: str, state: ConversationState, ttl_s: int) -> None:
        """Save `state` under `key` for `ttl_s` seconds."""
        self._entries[key] = (state, self._clock() + ttl_s)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    async def delete(self, key: str) -> None:
        """Remove the state saved under `key`, if any."""
        self._entries.pop(key, None)

    def __len__(self) -> int:
        return len(self._entries)
