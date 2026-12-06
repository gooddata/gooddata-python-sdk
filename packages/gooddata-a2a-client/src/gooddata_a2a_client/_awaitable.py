# (C) 2026 GoodData Corporation
"""Call hooks that may be plain functions or coroutine functions."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def settle(value: T | Awaitable[T]) -> T:
    """Return `value`, awaiting it first when a hook returned an awaitable."""
    if inspect.isawaitable(value):
        return await value
    return value
