# (C) 2026 GoodData Corporation
"""A private event loop in a daemon thread, shared by the blocking facades."""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import threading
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from typing import Any, TypeVar

T = TypeVar("T")
_DONE = object()


class LoopThread:
    """Runs coroutines on a private loop and blocks the calling thread until they finish.

    `close()` cancels what other threads still wait on, runs the owner's shutdown coroutine on
    the loop, then stops the thread. A call made after `close()`, or cancelled by it, raises
    `RuntimeError` with the owner's message.
    """

    def __init__(self, owner: str) -> None:
        """Start the loop thread; `owner` names the facade in the closed message."""
        self._closed_message = f"This {owner} is closed."
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="gooddata-a2a-client", daemon=True)
        self._thread.start()
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether `close()` was called."""
        return self._closed

    def run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Run `coroutine` on the loop and return its result.

        Raises:
            RuntimeError: The loop is closed, or `close()` cancelled the call.
        """
        if self._closed:
            coroutine.close()
            raise self.closed_error()
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()
        except concurrent.futures.CancelledError:
            raise self.closed_error() from None

    def iterate(self, make: Callable[[], AsyncIterator[T]]) -> Iterator[T]:
        """Iterate over the async iterator `make()` builds on the loop; leaving early cancels it.

        Raises:
            RuntimeError: The loop is closed, or `close()` cancelled the iteration.
        """
        self.check_open()
        items: queue.Queue[Any] = queue.Queue()

        async def pump() -> None:
            try:
                async for item in make():
                    items.put(item)
            except asyncio.CancelledError:
                items.put(self.closed_error())
                raise
            except Exception as error:
                items.put(error)
            else:
                items.put(_DONE)

        future = asyncio.run_coroutine_threadsafe(pump(), self._loop)
        try:
            while True:
                item = items.get()
                if item is _DONE:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            if not future.done():
                future.cancel()

    def close(self, shutdown: Callable[[], Coroutine[Any, Any, None]] | None = None) -> None:
        """Cancel running calls, await `shutdown()` on the loop and stop the thread. Repeat calls do nothing."""
        if self._closed:
            return
        self._closed = True

        async def stop() -> None:
            running = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            if shutdown is not None:
                await shutdown()

        try:
            asyncio.run_coroutine_threadsafe(stop(), self._loop).result()
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._loop.close()

    def check_open(self) -> None:
        """Raise `RuntimeError` once the loop is closed."""
        if self._closed:
            raise self.closed_error()

    def closed_error(self) -> RuntimeError:
        """The error a call on the closed loop raises."""
        return RuntimeError(self._closed_message)
