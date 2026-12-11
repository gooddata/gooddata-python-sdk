# (C) 2026 GoodData Corporation
"""Acknowledge now, answer later: run turns in the background of a web handler.

Slack wants every event acknowledged within 3 seconds and Teams within 15, and a GoodData turn
takes longer. A handler acknowledges at once (aiohttp `web.Response(status=202)`, FastAPI
`Response(status_code=202)`) and hands the turn to `BackgroundTurns`, which keeps a reference to
every task (an unreferenced task can be garbage-collected mid-turn), logs failures, and drains
on shutdown. No web framework is imported here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, TypeVar

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import GoodDataAgentError

_logger = get_logger(__name__)
T = TypeVar("T")


class BackgroundTurns:
    """The turns a surface started and has not finished yet."""

    def __init__(self) -> None:
        """Create an empty set of background turns."""
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def pending(self) -> int:
        """The number of turns still running."""
        return len(self._tasks)

    def start(
        self,
        turn: Coroutine[Any, Any, T],
        *,
        on_done: Callable[[T], Awaitable[object] | object] | None = None,
        on_error: Callable[[BaseException], Awaitable[object] | object] | None = None,
        name: str = "gooddata-a2a-turn",
    ) -> asyncio.Task[None]:
        """Run `turn` in the background and return its task.

        Args:
            turn: The coroutine to run, such as `agent.ask(...)`.
            on_done: Called with the result, such as posting the answer to the chat.
            on_error: Called with the exception when `turn` or `on_done` fails, such as posting an
                apology. The failure is logged either way, with the error's detail, which carries
                the task and trace ids of a GoodData error.
            name: The task name.

        Returns:
            The task; awaiting it never raises the turn's error.
        """
        task = asyncio.create_task(self._run(turn, on_done, on_error, name), name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def aclose(self, timeout_s: float = 10.0) -> None:
        """Wait up to `timeout_s` for the running turns, then cancel the rest."""
        tasks = set(self._tasks)
        if not tasks:
            return
        _, late = await asyncio.wait(tasks, timeout=timeout_s)
        for task in late:
            task.cancel()
        if late:
            _logger.warning("Cancelled %d background turns still running at shutdown", len(late))
            await asyncio.gather(*late, return_exceptions=True)

    @staticmethod
    async def _run(
        turn: Coroutine[Any, Any, T],
        on_done: Callable[[T], Awaitable[object] | object] | None,
        on_error: Callable[[BaseException], Awaitable[object] | object] | None,
        name: str,
    ) -> None:
        try:
            result = await turn
            if on_done is not None:
                await settle(on_done(result))
        except Exception as error:
            # This package's errors are logged by type: their text holds GoodData's response, which
            # can quote the conversation. Anything else is a bug in the turn, and needs its traceback.
            ours = isinstance(error, GoodDataAgentError)
            _logger.warning("Background turn %s failed: %s", name, type(error).__name__, exc_info=not ours)
            if on_error is not None:
                try:
                    await settle(on_error(error))
                except Exception:
                    _logger.warning("on_error of background turn %s failed", name, exc_info=True)
