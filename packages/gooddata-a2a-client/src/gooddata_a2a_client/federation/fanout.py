# (C) 2026 GoodData Corporation
"""`FanOut`: ask several workspaces at once, within a concurrency cap and time budgets."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass

from gooddata_a2a_client.agent import GoodDataAgent, failed_answer
from gooddata_a2a_client.errors import TurnTimeout
from gooddata_a2a_client.federation.models import WorkspaceAnswer, WorkspaceEvent
from gooddata_a2a_client.store.federation import WorkspaceRef
from gooddata_a2a_client.turn import Final


@dataclass(frozen=True)
class WorkspaceTurn:
    """One workspace to ask, and what to ask it.

    Attributes:
        workspace: The workspace.
        question: The question to send there.
        reason: Why it is asked, for `WorkspaceAnswer.reason`.
        sub_question: Set when `question` was rephrased for this workspace.
    """

    workspace: WorkspaceRef
    question: str
    reason: str = ""
    sub_question: str | None = None


class FanOut:
    """Runs one turn per workspace in parallel and reports each as it finishes.

    A workspace's failure, including its timeout, becomes a `failed` result; the others carry on.
    A workspace is asked once: retries stay inside the transport, before its stream starts, so a
    question GoodData may already be answering is never sent again.
    """

    def __init__(
        self,
        agent: GoodDataAgent,
        *,
        max_concurrency: int = 4,
        workspace_timeout_s: float | None = None,
        total_timeout_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the fan-out.

        Args:
            agent: The agent that runs each workspace's turn.
            max_concurrency: How many workspaces are asked at once; the rest wait.
            workspace_timeout_s: A workspace's budget, from when its turn starts, not while it waits.
            total_timeout_s: The whole fan-out's budget; workspaces still waiting then are skipped.
            clock: Monotonic clock in seconds, for latencies.
        """
        self._agent = agent
        self._max = max(1, max_concurrency)
        self._workspace_timeout_s = workspace_timeout_s
        self._total_timeout_s = total_timeout_s
        self._clock = clock

    async def stream(
        self,
        turns: Sequence[WorkspaceTurn],
        *,
        user: str | None = None,
        thread: str | None = None,
        keep_raw: bool = False,
    ) -> AsyncGenerator[WorkspaceEvent | WorkspaceAnswer]:
        """Ask every workspace and yield their events, and each one's result when it finishes.

        Leaving the loop early cancels the turns still running.

        Yields:
            `WorkspaceEvent` for each workspace's progress, and one `WorkspaceAnswer` per workspace.
        """
        queue: asyncio.Queue[WorkspaceEvent | WorkspaceAnswer] = asyncio.Queue()
        gate = asyncio.Semaphore(self._max)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._total_timeout_s if self._total_timeout_s is not None else None

        async def one(turn: WorkspaceTurn) -> None:
            ref = turn.workspace
            try:
                async with asyncio.timeout_at(deadline):
                    await gate.acquire()
            except TimeoutError:
                await queue.put(
                    WorkspaceAnswer(
                        workspace_id=ref.id,
                        title=ref.title,
                        status="skipped",
                        reason="total timeout before it started",
                        sub_question=turn.sub_question,
                    )
                )
                return
            started = self._clock()
            try:
                own = loop.time() + self._workspace_timeout_s if self._workspace_timeout_s is not None else None
                budget = _earliest(deadline, own)
                final = None
                async with asyncio.timeout_at(budget):
                    async for event in self._agent.stream(
                        turn.question,
                        user=user,
                        thread=thread,
                        workspace=ref.id,
                        agent=ref.agent,
                        safe=True,
                        keep_raw=keep_raw,
                    ):
                        if isinstance(event, Final):
                            final = event.answer
                        else:
                            await queue.put(WorkspaceEvent(workspace_id=ref.id, event=event))
            except TimeoutError:
                error = TurnTimeout(detail=f"Workspace {ref.id} gave no answer within its time budget.")
                await queue.put(self._timed_out(turn, error, started))
                return
            finally:
                gate.release()
            latency = round((self._clock() - started) * 1000)
            if final is None or final.state == "failed":
                status = "failed"
            else:
                status = "needs_input" if final.needs_input else "answered"
            await queue.put(
                WorkspaceAnswer(
                    workspace_id=ref.id,
                    title=ref.title,
                    status=status,
                    answer=final,
                    error=final.error if final is not None else None,
                    reason=turn.reason,
                    sub_question=turn.sub_question,
                    latency_ms=latency,
                )
            )

        tasks = [asyncio.create_task(one(turn), name=f"gooddata-a2a-fanout-{turn.workspace.id}") for turn in turns]
        try:
            remaining = len(tasks)
            while remaining:
                item = await queue.get()
                if isinstance(item, WorkspaceAnswer):
                    remaining -= 1
                yield item
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _timed_out(self, turn: WorkspaceTurn, error: TurnTimeout, started: float) -> WorkspaceAnswer:
        answer = failed_answer(error)
        return WorkspaceAnswer(
            workspace_id=turn.workspace.id,
            title=turn.workspace.title,
            status="failed",
            answer=answer,
            error=answer.error,
            reason=turn.reason,
            sub_question=turn.sub_question,
            latency_ms=round((self._clock() - started) * 1000),
        )


def _earliest(*deadlines: float | None) -> float | None:
    known = [d for d in deadlines if d is not None]
    return min(known) if known else None
