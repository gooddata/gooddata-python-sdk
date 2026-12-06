# (C) 2026 GoodData Corporation
"""Pace what a chat surface shows while a turn runs.

Chat platforms limit how often a message may be edited (Slack's `chat.update` allows about one
call per second per channel, shared by every turn in it), and a turn narrates faster than that.
`ProgressThrottle` decides which progress lines are worth an edit; `Heartbeat` keeps a surface
alive (a typing indicator, a "still working" edit) while a turn is quiet.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable
from types import TracebackType
from typing import TypeVar

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.federation.models import WorkspaceEvent
from gooddata_a2a_client.turn import Progress

_logger = get_logger(__name__)
E = TypeVar("E")


class ProgressThrottle:
    """At most one progress line per interval, and never the same line twice in a row.

    A line offered too soon is held; `flush()` returns the last one held, for showing when the
    turn ends without a later line. The clock is injectable, so the pacing is testable.
    """

    def __init__(self, min_interval_s: float = 3.0, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Create the throttle.

        Args:
            min_interval_s: The least time between two lines shown.
            clock: Returns the current time in seconds; `time.monotonic` by default.
        """
        self.min_interval_s = min_interval_s
        self._clock = clock
        self._shown: str | None = None
        self._shown_at: float | None = None
        self._held: str | None = None

    def offer(self, line: str) -> str | None:
        """Return the line when it should be shown now, or None when it is held or a repeat."""
        if line == self._shown:
            self._held = None
            return None
        now = self._clock()
        if self._shown_at is not None and now - self._shown_at < self.min_interval_s:
            self._held = line
            return None
        self._shown, self._shown_at, self._held = line, now, None
        return line

    def flush(self) -> str | None:
        """Return the last held line, if any, and count it as shown."""
        held, self._held = self._held, None
        if held is not None:
            self._shown, self._shown_at = held, self._clock()
        return held


async def throttle(
    events: AsyncIterable[E], *, min_interval_s: float = 3.0, clock: Callable[[], float] = time.monotonic
) -> AsyncGenerator[E]:
    """Pass a turn's or a federated ask's events through, dropping progress lines that come too fast.

    Works on `GoodDataAgent.stream()` and `FederatedAgent.stream()`. Every event other than
    `Progress` passes unchanged. At most one progress line passes per interval, whichever workspace
    it comes from, because the lines usually end up as edits of one message. Workspaces take turns:
    when a line may pass, the newest line of a workspace that did not have the last one goes first,
    so one chatty workspace does not hide the others. A line that repeats its workspace's last shown
    line is dropped.

    Args:
        events: The events to pace.
        min_interval_s: The least time between two progress lines passed.
        clock: Returns the current time in seconds.

    Yields:
        The events, minus the progress lines held back.
    """
    held: dict[str | None, E] = {}
    shown: dict[str | None, str] = {}
    shown_at: float | None = None
    last: str | None = None
    async for event in events:
        workspace, inner = (event.workspace_id, event.event) if isinstance(event, WorkspaceEvent) else (None, event)
        if not isinstance(inner, Progress):
            yield event
            continue
        if inner.text == shown.get(workspace):
            held.pop(workspace, None)
            continue
        held[workspace] = event
        now = clock()
        if shown_at is not None and now - shown_at < min_interval_s:
            continue
        pick = next((w for w in held if w != last), workspace)
        line = held.pop(pick)
        picked = line.event if isinstance(line, WorkspaceEvent) else line
        if isinstance(picked, Progress):
            shown[pick] = picked.text
        shown_at, last = now, pick
        yield line


class Heartbeat:
    """Call `send()` every interval while the body of an `async with` runs.

    Use it for a typing indicator or a "still working" edit during a long, quiet turn. A failing
    `send()` is logged and never raised into the turn; the heartbeat stops when the body ends,
    normally or by an exception.
    """

    def __init__(
        self,
        send: Callable[[], Awaitable[object] | object],
        *,
        interval_s: float = 20.0,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        """Create the heartbeat.

        Args:
            send: Called every interval; a plain function or a coroutine function.
            interval_s: The time between two calls; the first call comes one interval in.
            sleep: Waits the given seconds; injectable for tests.
        """
        self._send = send
        self.interval_s = interval_s
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self.beats = 0

    async def __aenter__(self) -> Heartbeat:
        self._task = asyncio.create_task(self._run(), name="gooddata-a2a-heartbeat")
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    async def _run(self) -> None:
        while True:
            await self._sleep(self.interval_s)
            try:
                await settle(self._send())
            except Exception:
                _logger.warning("Heartbeat send failed", exc_info=True)
            self.beats += 1
