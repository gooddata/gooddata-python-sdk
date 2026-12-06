# (C) 2026 GoodData Corporation
"""An in-memory stand-in for the Redis commands `RedisStore` uses."""

from __future__ import annotations


class FakeRedis:
    """Implements `get`, `set` (with `ex`) and `delete` in memory; pass it as `RedisStore(client=...)`.

    Attributes:
        values: The stored values by key.
        expiry: The `ex` each key was last set with.
        closed: Whether `aclose()` was called.
    """

    def __init__(self) -> None:
        """Create an empty fake."""
        self.values: dict[str, str] = {}
        self.expiry: dict[str, int | None] = {}
        self.closed = False

    async def get(self, name: str) -> str | None:
        """Return the value under `name`, or None."""
        return self.values.get(name)

    async def set(self, name: str, value: str, ex: int | None = None) -> bool:
        """Save `value` under `name`; expiry is recorded, not enforced."""
        self.values[name] = value
        self.expiry[name] = ex
        return True

    async def delete(self, *names: str) -> int:
        """Remove `names` and return how many existed."""
        return sum(self.values.pop(n, None) is not None for n in names)

    async def aclose(self) -> None:
        """Mark the fake closed."""
        self.closed = True
