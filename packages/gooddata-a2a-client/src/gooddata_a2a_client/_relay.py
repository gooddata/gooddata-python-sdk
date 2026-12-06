# (C) 2026 GoodData Corporation
"""Run an async generator in a task of its own and pass its items through."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import TypeVar

T = TypeVar("T")


class _Done:
    """Marks the end of the source in the relay's queue."""


async def relay(source: AsyncGenerator[T], *, name: str) -> AsyncGenerator[T]:
    """Yield what `source` yields, while `source` runs in a task of its own.

    Spans and trace ids that `source` keeps open across its yields then live in that task's
    context, never in the caller's: a caller that stops reading without closing the generator
    keeps none of them, and its next turn starts clean. The task starts with a copy of the
    caller's context, so it joins the caller's span or shared trace. Leaving early cancels it.

    Args:
        source: The generator to run; closed in its task.
        name: The task's name.

    Yields:
        What `source` yields.

    Raises:
        Exception: What `source` raised.
    """
    queue: asyncio.Queue[T | _Done] = asyncio.Queue()

    async def produce() -> None:
        try:
            async with aclosing(source):
                async for item in source:
                    queue.put_nowait(item)
        finally:
            queue.put_nowait(_Done())

    task = asyncio.create_task(produce(), name=name)
    try:
        while True:
            item = await queue.get()
            if isinstance(item, _Done):
                break
            yield item
    finally:
        task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
    if isinstance(outcome, BaseException):
        raise outcome
