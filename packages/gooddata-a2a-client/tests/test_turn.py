# (C) 2026 GoodData Corporation
import asyncio
import logging
import re
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from a2a.types import AgentCard
from gooddata_a2a_client import (
    Answer,
    ArtifactUpdate,
    Credential,
    Final,
    GoodDataAgentError,
    Progress,
    StateChange,
    StreamClosed,
    TransientError,
    TurnFailed,
    TurnTimeout,
)
from gooddata_a2a_client._wire import WireEvent, from_json
from gooddata_a2a_client.config import Deadlines
from gooddata_a2a_client.discovery import ResolvedAgent
from gooddata_a2a_client.testing import load_stream
from gooddata_a2a_client.transport import OnRetry
from gooddata_a2a_client.turn import TurnEvent, TurnRunner, progress_line
from pydantic import SecretStr

pytestmark = pytest.mark.anyio

AGENT = ResolvedAgent("https://h/api/v1/ai/workspaces/w/a2a/agents/a", AgentCard(), "1.0")
CREDENTIAL = Credential(token=SecretStr("tok"))
FAST = Deadlines(total_s=5, first_event_s=1, idle_s=1)


class Scripted:
    """A transport that replays recorded events, with optional pauses, retries and a failure."""

    def __init__(
        self,
        events: Sequence[Any],
        *,
        pauses: dict[int, float] | None = None,
        every: float = 0.0,
        retries: int = 0,
        fail_after: int | None = None,
    ) -> None:
        self.events = list(events)
        self.pauses = pauses or {}
        self.every = every
        self.retries = retries
        self.fail_after = fail_after
        self.closed = False
        self.context_ids: list[str | None] = []
        self.traceparents: list[str | None] = []

    async def stream(
        self,
        agent: ResolvedAgent,
        *,
        question: str,
        credential: Credential,
        context_id: str | None = None,
        on_retry: OnRetry | None = None,
        traceparent: str | None = None,
    ) -> AsyncIterator[WireEvent]:
        self.context_ids.append(context_id)
        self.traceparents.append(traceparent)
        try:
            for attempt in range(1, self.retries + 1):
                if on_retry is not None:
                    on_retry(attempt, TransientError(detail="503"))
            for index, event in enumerate(self.events):
                if index == self.fail_after:
                    raise TransientError(detail="cut")
                await asyncio.sleep(self.pauses.get(index, self.every))
                yield from_json(event)
        finally:
            self.closed = True


def recorded(name: str, turn: int = 0) -> list[Any]:
    return list(load_stream(name, "1.0")[turn].events)


async def run(transport: Scripted, deadlines: Deadlines = FAST, **kwargs: Any) -> list[TurnEvent]:
    runner = TurnRunner(transport, deadlines=deadlines)
    return [
        e async for e in runner.run(AGENT, question="q", credential=CREDENTIAL, workspace="w", auth="static", **kwargs)
    ]


def working(text: str) -> WireEvent:
    return from_json(
        {
            "statusUpdate": {
                "taskId": "t",
                "status": {"state": "TASK_STATE_WORKING", "message": {"parts": [{"text": text}]}},
            }
        }
    )


def test_progress_line_is_the_first_line_without_emphasis() -> None:
    assert progress_line(working("**Searching for product attributes**\n\nMore detail.")) == (
        "Searching for product attributes"
    )
    assert progress_line(working("_x_" + "y" * 300)) == "x_" + "y" * 197 + "…"
    assert progress_line(working("   ")) is None
    done = from_json({"statusUpdate": {"taskId": "t", "status": {"state": "TASK_STATE_COMPLETED"}}})
    assert progress_line(done) is None


async def test_events_end_with_exactly_one_final_carrying_progress_and_provenance() -> None:
    transport = Scripted(recorded("chart_follow_up"), retries=1)
    events = await run(transport, context_id="ctx-1", agent_id="a")
    assert isinstance(events[-1], Final)
    assert sum(isinstance(e, Final) for e in events) == 1
    states = [e.state for e in events if isinstance(e, StateChange)]
    assert states[0] == "submitted"
    assert "working" in states
    assert states[-1] == "completed"
    assert [e.name for e in events if isinstance(e, ArtifactUpdate)] == ["visualization", "visualization-data"]
    lines = [e.text for e in events if isinstance(e, Progress)]
    assert lines
    assert all("**" not in line for line in lines)
    answer = events[-1].answer
    assert answer.progress == tuple(lines)
    assert answer.charts[0].row_count == 5
    assert answer.provenance is not None
    assert answer.provenance.protocol_version == "1.0"
    assert (answer.provenance.agent_id, answer.provenance.auth, answer.provenance.retries) == ("a", "static", 1)
    assert answer.provenance.first_event_ms is not None
    assert transport.context_ids == ["ctx-1"]
    assert transport.closed


async def test_repeated_progress_lines_are_reported_once() -> None:
    line = {
        "statusUpdate": {
            "taskId": "t",
            "status": {"state": "TASK_STATE_WORKING", "message": {"parts": [{"text": "**Same**"}]}},
        }
    }
    done = {"statusUpdate": {"taskId": "t", "contextId": "c", "status": {"state": "TASK_STATE_COMPLETED"}}}
    events = await run(Scripted([line, line, done]))
    assert [e.text for e in events if isinstance(e, Progress)] == ["Same"]


async def test_no_first_event_in_time_is_a_timeout() -> None:
    deadlines = Deadlines(total_s=5, first_event_s=0.05, idle_s=1)
    transport = Scripted(recorded("chart_follow_up"), pauses={0: 1.0})
    with pytest.raises(TurnTimeout, match="No event within 0.05 s") as raised:
        await run(transport, deadlines)
    assert raised.value.answer is None
    assert transport.closed


async def test_a_stall_after_the_first_event_is_a_timeout_that_keeps_what_arrived() -> None:
    deadlines = Deadlines(total_s=5, first_event_s=1, idle_s=0.05)
    transport = Scripted(recorded("chart_follow_up"), pauses={3: 1.0})
    with pytest.raises(TurnTimeout, match="No event for 0.05 s") as raised:
        await run(transport, deadlines)
    assert raised.value.answer is not None
    assert raised.value.answer.state == "working"


async def test_the_whole_turn_has_a_deadline_even_while_events_flow() -> None:
    deadlines = Deadlines(total_s=0.1, first_event_s=1, idle_s=1)
    events = recorded("chart_follow_up") * 20
    with pytest.raises(TurnTimeout, match="longer than 0.1 s"):
        await run(Scripted(events, every=0.02), deadlines)


async def test_a_stream_that_ends_early_is_stream_closed() -> None:
    with pytest.raises(StreamClosed, match="state 'working'") as raised:
        await run(Scripted(recorded("closed_before_terminal")))
    assert raised.value.answer is not None
    assert raised.value.answer.state == "working"
    with pytest.raises(StreamClosed, match="no events") as empty:
        await run(Scripted([]))
    assert empty.value.answer is None


async def test_a_failed_task_raises_with_gooddatas_text_and_the_answer() -> None:
    with pytest.raises(TurnFailed) as raised:
        await run(Scripted(recorded("failed")))
    assert raised.value.user_message == "I could not run the query for this question."
    assert raised.value.answer is not None
    assert raised.value.answer.state == "failed"


async def test_a_failed_task_without_text_keeps_its_chart() -> None:
    events = [e for e in recorded("chart_follow_up") if "statusUpdate" not in e or "COMPLETED" not in str(e)]
    events.append({"statusUpdate": {"taskId": "t", "status": {"state": "TASK_STATE_FAILED"}}})
    with pytest.raises(TurnFailed) as raised:
        await run(Scripted(events))
    assert raised.value.user_message == TurnFailed.default_message
    assert raised.value.answer is not None
    assert raised.value.answer.charts[0].row_count == 5


async def test_a_transport_error_mid_stream_keeps_what_arrived() -> None:
    with pytest.raises(TransientError) as raised:
        await run(Scripted(recorded("chart_follow_up"), fail_after=3))
    assert raised.value.answer is not None
    with pytest.raises(TransientError) as before:
        await run(Scripted(recorded("chart_follow_up"), fail_after=0))
    assert before.value.answer is None


async def test_leaving_the_stream_early_closes_the_transport() -> None:
    transport = Scripted(recorded("chart_follow_up"))
    runner = TurnRunner(transport, deadlines=FAST)
    events = runner.run(AGENT, question="q", credential=CREDENTIAL, workspace="w")
    async for _ in events:
        break
    await events.aclose()
    assert transport.closed


async def test_each_turn_has_its_own_trace_named_in_provenance_and_the_log(caplog: pytest.LogCaptureFixture) -> None:
    transport = Scripted(recorded("chart_follow_up"))
    with caplog.at_level(logging.INFO, logger="gooddata_a2a_client.turn"):
        first = await run(transport, context_id="ctx-1")
        second = await run(transport)
    first_final, second_final = first[-1], second[-1]
    assert isinstance(first_final, Final) and isinstance(second_final, Final)
    provenance = first_final.answer.provenance
    assert provenance is not None
    trace_id = provenance.trace_id
    assert trace_id is not None
    assert re.fullmatch(r"[0-9a-f]{32}", trace_id)
    assert first_final.answer.trace_id == trace_id
    assert Answer(text="no turn").trace_id is None
    version, sent_trace, span, flags = (transport.traceparents[0] or "").split("-")
    assert (version, sent_trace, flags) == ("00", trace_id, "01")
    assert re.fullmatch(r"[0-9a-f]{16}", span)
    assert second_final.answer.provenance is not None
    assert second_final.answer.provenance.trace_id != trace_id
    (line, _) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("A2A turn:")]
    assert f"trace={trace_id}" in line
    assert "state=completed" in line
    assert f"task={first_final.answer.task_id}" in line
    assert "tok" not in line


@pytest.mark.parametrize(
    ("transport", "error"),
    [
        (Scripted(recorded("chart_follow_up"), fail_after=3), TransientError),
        (Scripted(recorded("failed")), TurnFailed),
        (Scripted(recorded("chart_follow_up")[:3]), StreamClosed),
    ],
)
async def test_a_failed_turn_names_its_trace_and_task(
    caplog: pytest.LogCaptureFixture, transport: Scripted, error: type[GoodDataAgentError]
) -> None:
    with caplog.at_level(logging.WARNING, logger="gooddata_a2a_client.turn"), pytest.raises(error) as info:
        await run(transport)
    trace_id = (transport.traceparents[0] or "").split("-")[1]
    assert f"[trace {trace_id}, task " in (info.value.detail or "")
    assert f"[trace {trace_id}, task " in str(info.value)
    (record,) = [r for r in caplog.records if r.getMessage().startswith("A2A turn failed:")]
    assert f"error={error.__name__}" in record.getMessage()
