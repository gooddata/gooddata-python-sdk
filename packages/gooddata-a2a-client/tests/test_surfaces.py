# (C) 2026 GoodData Corporation
import asyncio
import logging
from collections.abc import AsyncIterator

import pytest
from gooddata_a2a_client import Answer, GoodDataAgentError
from gooddata_a2a_client.federation import WorkspaceEvent
from gooddata_a2a_client.surfaces import BackgroundTurns, Heartbeat, ProgressThrottle, throttle
from gooddata_a2a_client.turn import Final, Progress, StateChange, TurnEvent

pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_throttle_emits_at_most_one_line_per_interval() -> None:
    clock = Clock()
    paced = ProgressThrottle(3.0, clock=clock)
    shown = []
    for at, line in [(0, "a"), (1, "b"), (2, "c"), (3.5, "d")]:
        clock.now = at
        shown.append(paced.offer(line))
    assert shown == ["a", None, None, "d"]


def test_throttle_drops_repeats_and_flushes_the_last_held_line() -> None:
    clock = Clock()
    paced = ProgressThrottle(3.0, clock=clock)
    assert paced.offer("a") == "a"
    clock.now = 5
    assert paced.offer("a") is None
    clock.now = 6
    assert paced.offer("b") == "b"
    clock.now = 7
    assert paced.offer("c") is None
    assert paced.flush() == "c"
    assert paced.flush() is None
    clock.now = 20
    assert paced.offer("c") is None


async def events(*items: TurnEvent | WorkspaceEvent) -> AsyncIterator[TurnEvent | WorkspaceEvent]:
    for item in items:
        yield item


async def timed(
    clock: Clock, *items: tuple[float, TurnEvent | WorkspaceEvent]
) -> AsyncIterator[TurnEvent | WorkspaceEvent]:
    for at, item in items:
        clock.now = at
        yield item


async def test_async_throttle_passes_one_progress_line_per_interval_and_everything_else() -> None:
    clock = Clock()
    final = Final(answer=Answer(text="done"))
    stream = timed(
        clock,
        (0, Progress(text="one")),
        (1, StateChange(state="working")),
        (1, Progress(text="two")),
        (2, Progress(text="three")),
        (3, Progress(text="three")),
        (7, Progress(text="three")),
        (8, final),
    )
    passed = [event async for event in throttle(stream, clock=clock)]
    assert passed == [Progress(text="one"), StateChange(state="working"), Progress(text="three"), final]


async def test_async_throttle_paces_workspaces_together_and_lets_them_take_turns() -> None:
    clock = Clock()

    def line(workspace: str, text: str) -> WorkspaceEvent:
        return WorkspaceEvent(workspace_id=workspace, event=Progress(text=text))

    stream = timed(
        clock,
        (0, line("sales", "sales 1")),
        (1, line("support", "support 1")),
        (1, line("finance", "finance 1")),
        (2, line("sales", "sales 2")),
        (3, line("sales", "sales 3")),
        (6, line("sales", "sales 4")),
        (9, line("sales", "sales 5")),
    )
    passed = [event async for event in throttle(stream, clock=clock)]
    assert passed == [
        line("sales", "sales 1"),
        line("support", "support 1"),
        line("finance", "finance 1"),
        line("sales", "sales 5"),
    ]


async def ticks(_: float) -> None:
    await asyncio.sleep(0)


async def test_heartbeat_beats_while_the_body_runs_and_stops_after() -> None:
    sent = []
    async with Heartbeat(lambda: sent.append(1), interval_s=20, sleep=ticks) as heartbeat:
        for _ in range(10):
            await asyncio.sleep(0)
    beats = heartbeat.beats
    assert beats >= 3
    assert len(sent) == beats
    for _ in range(5):
        await asyncio.sleep(0)
    assert heartbeat.beats == beats


async def test_heartbeat_stops_when_the_body_raises() -> None:
    heartbeat = Heartbeat(lambda: None, sleep=ticks)
    with pytest.raises(ValueError, match="boom"):
        async with heartbeat:
            await asyncio.sleep(0)
            raise ValueError("boom")
    beats = heartbeat.beats
    for _ in range(5):
        await asyncio.sleep(0)
    assert heartbeat.beats == beats


async def test_heartbeat_logs_a_failing_send_and_keeps_beating(caplog: pytest.LogCaptureFixture) -> None:
    async def send() -> None:
        raise RuntimeError("chat is down")

    with caplog.at_level(logging.WARNING, logger="gooddata_a2a_client"):
        async with Heartbeat(send, sleep=ticks) as heartbeat:
            for _ in range(10):
                await asyncio.sleep(0)
    assert heartbeat.beats >= 2
    assert "Heartbeat send failed" in caplog.text


async def test_background_turn_hands_its_result_to_on_done() -> None:
    turns = BackgroundTurns()
    done: list[str] = []

    async def turn() -> str:
        await asyncio.sleep(0)
        return "answer"

    task = turns.start(turn(), on_done=done.append)
    assert turns.pending == 1
    await task
    assert done == ["answer"]
    assert turns.pending == 0


async def test_background_failure_is_logged_by_type_and_reaches_on_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    turns = BackgroundTurns()
    errors: list[BaseException] = []

    async def turn() -> str:
        # The turn has logged its trace already; the detail quotes GoodData's response.
        raise GoodDataAgentError("GoodData could not answer.", detail="HTTP 400 {'q': 'Why did revenue fall 12%?'}")

    async def apologise(error: BaseException) -> None:
        errors.append(error)

    with caplog.at_level(logging.DEBUG, logger="gooddata_a2a_client"):
        await turns.start(turn(), on_error=apologise)
    assert "failed: GoodDataAgentError" in caplog.text
    assert "12%" not in caplog.text
    assert isinstance(errors[0], GoodDataAgentError)
    assert "12%" in (errors[0].detail or "")


async def test_a_background_turn_that_breaks_otherwise_keeps_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    turns = BackgroundTurns()

    async def turn() -> str:
        raise KeyError("missing")

    with caplog.at_level(logging.WARNING, logger="gooddata_a2a_client"):
        await turns.start(turn())
    (record,) = [r for r in caplog.records if "Background turn" in r.getMessage()]
    assert record.exc_info is not None


async def test_aclose_drains_quick_turns_then_cancels_slow_ones() -> None:
    turns = BackgroundTurns()
    finished: list[str] = []
    cancelled = asyncio.Event()

    async def quick() -> str:
        await asyncio.sleep(0)
        return "quick"

    async def slow() -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "slow"

    turns.start(quick(), on_done=finished.append)
    turns.start(slow(), on_done=finished.append)
    await turns.aclose(timeout_s=0.05)
    assert finished == ["quick"]
    assert cancelled.is_set()
    assert turns.pending == 0
