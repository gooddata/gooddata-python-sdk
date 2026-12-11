# (C) 2026 GoodData Corporation
"""Run one turn: stream the question, keep to the deadlines, report progress, end with the answer."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Protocol

from gooddata_a2a_client._http import new_trace
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client._wire import TaskFolder, WireEvent
from gooddata_a2a_client.answer import Answer, Provenance, State, _Frozen, to_state
from gooddata_a2a_client.config import Deadlines
from gooddata_a2a_client.discovery import ResolvedAgent
from gooddata_a2a_client.enrich import TitleResolver
from gooddata_a2a_client.errors import GoodDataAgentError, StreamClosed, TurnFailed, TurnTimeout
from gooddata_a2a_client.identity import Credential
from gooddata_a2a_client.observability.base import NO_INSTRUMENTATION, AttributeValue, Instrumentation, Span
from gooddata_a2a_client.readers import ReaderRegistry, read_task
from gooddata_a2a_client.transport import OnRetry

_logger = get_logger(__name__)

PROGRESS_CHARS = 200
_FAILED_STATES = frozenset({"failed", "canceled", "rejected", "auth-required"})


class Progress(_Frozen):
    """A line of the agent's narration while it works, such as "Searching for product attributes".

    Attributes:
        text: The first line of the narration, markdown emphasis removed, at most 200 characters.
    """

    text: str


class StateChange(_Frozen):
    """The task moved to another state.

    Attributes:
        state: The new state.
        task_id: The task id, once known.
    """

    state: State
    task_id: str | None = None


class ArtifactUpdate(_Frozen):
    """An artifact arrived or grew.

    Attributes:
        name: The artifact name, such as `visualization`.
        artifact_id: The artifact id, when sent.
    """

    name: str
    artifact_id: str | None = None


class Final(_Frozen):
    """The answer; always the last event of a turn, and there is exactly one.

    Attributes:
        answer: The finished answer.
    """

    answer: Answer


TurnEvent = Progress | StateChange | ArtifactUpdate | Final
"""What `GoodDataAgent.stream()` yields."""


class TurnTransport(Protocol):
    """What the runner needs from the transport; `A2ATransport` is the implementation."""

    def stream(
        self,
        agent: ResolvedAgent,
        *,
        question: str,
        credential: Credential,
        context_id: str | None = None,
        on_retry: OnRetry | None = None,
        traceparent: str | None = None,
    ) -> AsyncIterator[WireEvent]:
        """Send the question and yield the stream's events."""
        ...


def progress_line(event: WireEvent) -> str | None:
    """Return the agent's narration in a `working` status update as one plain line, or None.

    The narration is markdown that opens with a bold heading, such as "**Searching for product
    attributes**". The heading is kept and its emphasis dropped.
    """
    if event.kind != "status" or event.state != "working":
        return None
    status = event.payload.get("status")
    message = status.get("message") if isinstance(status, dict) else None
    parts = message.get("parts") if isinstance(message, dict) else None
    texts = [p["text"] for p in parts or [] if isinstance(p, dict) and isinstance(p.get("text"), str)]
    line = next((t.strip().splitlines()[0] for t in reversed(texts) if t.strip()), "").strip("*_ ")
    if not line:
        return None
    return line if len(line) <= PROGRESS_CHARS else line[: PROGRESS_CHARS - 1] + "…"


class TurnRunner:
    """Runs turns on a transport and turns their events into `TurnEvent`s and an `Answer`."""

    def __init__(
        self,
        transport: TurnTransport,
        *,
        titles: TitleResolver | None = None,
        deadlines: Deadlines | None = None,
        registry: ReaderRegistry | None = None,
        clock: Callable[[], float] = time.monotonic,
        instrumentation: Instrumentation | None = None,
    ) -> None:
        """Create the runner.

        Args:
            transport: Sends the question and streams the events back.
            titles: Replaces object references with titles; references stay as sent when None.
            deadlines: The time budgets of a turn; the defaults when None.
            registry: Readers for artifact names the package does not read; the default registry when None.
            clock: Monotonic clock in seconds, for the latencies in `Provenance`.
            instrumentation: Receives the `stream` and `enrich` spans and the turn's measurements.
        """
        self._transport = transport
        self._titles = titles
        self._deadlines = deadlines or Deadlines()
        self._registry = registry
        self._clock = clock
        self._instrumentation = instrumentation or NO_INSTRUMENTATION

    async def run(
        self,
        agent: ResolvedAgent,
        *,
        question: str,
        credential: Credential,
        workspace: str,
        context_id: str | None = None,
        agent_id: str | None = None,
        auth: str = "",
        keep_raw: bool = False,
        span: Span | None = None,
    ) -> AsyncGenerator[TurnEvent]:
        """Run one turn and yield its events, `Final` last.

        Args:
            agent: The agent from `Discovery.resolve()`.
            question: The end user's question.
            credential: The credential the turn runs with.
            workspace: The workspace, for title lookups.
            context_id: GoodData's conversation id from an earlier turn; None starts a conversation.
            agent_id: The agent id, for `Provenance`.
            auth: How the request is signed, for `Provenance`.
            keep_raw: Put the folded task in `Answer.raw`.
            span: The turn's span, which gets the turn's ids, state and timings as attributes.

        Yields:
            `Progress`, `StateChange` and `ArtifactUpdate` while the agent works, then one `Final`.

        Raises:
            TurnTimeout: A deadline passed. The error's `answer` holds what arrived, if anything.
            StreamClosed: The stream ended before the task finished; `answer` as above.
            TurnFailed: The task ended failed, canceled, rejected or asking for authentication;
                `answer` holds the task as it ended.
            GoodDataAgentError: The transport's errors, such as `AuthRejected` or `TransientError`.
        """
        deadlines = self._deadlines
        started = self._clock()
        folder = TaskFolder()
        lines: list[str] = []
        retries = 0
        events_seen = 0
        first_event_ms: int | None = None
        instrumentation = self._instrumentation
        trace_id, traceparent = new_trace(instrumentation.trace_context())

        def count_retry(attempt: int, error: GoodDataAgentError) -> None:
            nonlocal retries
            retries = attempt

        def answer() -> Answer:
            read = read_task(folder.task, registry=self._registry, keep_raw=keep_raw)
            provenance = Provenance(
                protocol_version=agent.protocol_version,
                endpoint=agent.endpoint,
                agent_id=agent_id,
                auth=auth,
                latency_ms=round((self._clock() - started) * 1000),
                first_event_ms=first_event_ms,
                retries=retries,
                trace_id=trace_id,
            )
            return read.model_copy(update={"progress": tuple(lines), "provenance": provenance})

        def summary() -> str:
            task = folder.task or {}
            context = task.get("contextId") or context_id or "-"
            return (
                f"trace={trace_id} endpoint={agent.endpoint} protocol={agent.protocol_version} "
                f"context={context} task={folder.task_id or '-'} state={folder.state or '-'} events={events_seen} "
                f"first_event_ms={first_event_ms} latency_ms={round((self._clock() - started) * 1000)} retries={retries}"
            )

        def measure(state: str, error: GoodDataAgentError | None = None) -> None:
            task = folder.task or {}
            ids = {"a2a.task_id": folder.task_id, "a2a.context_id": task.get("contextId")}
            attributes: dict[str, AttributeValue] = {
                "a2a.state": state,
                "gooddata.retries": retries,
                "gooddata.events": events_seen,
                **{key: value for key, value in ids.items() if isinstance(value, str)},
            }
            if first_event_ms is not None:
                attributes["gooddata.first_event_ms"] = first_event_ms
            if span is not None:
                for key, value in attributes.items():
                    span.set_attribute(key, value)
                if error is not None:
                    span.record_error(error)
            labels = {"a2a.state": state, "a2a.protocol_version": agent.protocol_version}
            instrumentation.add("gooddata.a2a.turns", 1, labels)
            instrumentation.observe("gooddata.a2a.turn.duration", self._clock() - started, labels)
            if first_event_ms is not None:
                instrumentation.observe("gooddata.a2a.turn.first_event", first_event_ms / 1000, labels)
            if retries:
                instrumentation.add("gooddata.a2a.retries", retries, labels)
            if isinstance(error, TurnTimeout):
                instrumentation.add("gooddata.a2a.timeouts", 1, labels)

        def failed(error: GoodDataAgentError) -> GoodDataAgentError:
            # The ids let a failure be found in GoodData's logs and traces, and reported precisely.
            error.add_note_to_detail(f"[trace {trace_id}, task {folder.task_id or '-'}]")
            # The type and ids only: `detail` holds GoodData's response, which can quote the
            # question or the answer. It stays on the error for the caller.
            _logger.warning("A2A turn failed: %s error=%s", summary(), type(error).__name__)
            measure(folder.state or "failed", error)
            return error

        events = self._transport.stream(
            agent,
            question=question,
            credential=credential,
            context_id=context_id,
            on_retry=count_retry,
            traceparent=traceparent,
        )
        iterator = aiter(events)
        with instrumentation.span("stream"):
            try:
                while True:
                    elapsed = self._clock() - started
                    gap = deadlines.first_event_s if first_event_ms is None else deadlines.idle_s
                    wait = min(gap, deadlines.total_s - elapsed)
                    try:
                        if wait <= 0:
                            raise TimeoutError
                        async with asyncio.timeout(wait):
                            event = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as timeout:
                        raise failed(
                            _timeout(deadlines, first_event_ms, elapsed, gap, answer if folder.task else None)
                        ) from timeout
                    except GoodDataAgentError as error:
                        if folder.task:
                            error.answer = answer()
                        failed(error)
                        raise
                    events_seen += 1
                    if first_event_ms is None:
                        first_event_ms = round((self._clock() - started) * 1000)
                    previous = folder.state
                    folder.apply(event)
                    for update in self._updates(event, previous, folder, lines):
                        yield update
            finally:
                close = getattr(events, "aclose", None)
                if close is not None:
                    await close()

        if not folder.is_terminal:
            error = StreamClosed(
                detail=f"The stream ended in state {folder.state!r}." if folder.task else "The stream sent no events."
            )
            error.answer = answer() if folder.task else None
            raise failed(error)
        result = answer()
        if self._titles is not None:
            with instrumentation.span("enrich"):
                result = await self._titles.apply(result, workspace=workspace, credential=credential)
        if result.state in _FAILED_STATES:
            ended = TurnFailed(result.text or None, detail=f"The task ended {result.state}.")
            ended.answer = result
            raise failed(ended)
        _logger.info("A2A turn: %s", summary())
        measure(result.state)
        yield Final(answer=result)

    @staticmethod
    def _updates(event: WireEvent, previous: str | None, folder: TaskFolder, lines: list[str]) -> list[TurnEvent]:
        updates: list[TurnEvent] = []
        state = folder.state
        if state is not None and state != previous:
            updates.append(StateChange(state=to_state(state), task_id=folder.task_id))
        line = progress_line(event)
        if line is not None and (not lines or lines[-1] != line):
            lines.append(line)
            updates.append(Progress(text=line))
        if event.kind == "artifact":
            artifact = event.payload.get("artifact")
            if isinstance(artifact, dict):
                name = artifact.get("name")
                updates.append(
                    ArtifactUpdate(name=name if isinstance(name, str) else "", artifact_id=artifact.get("artifactId"))
                )
        return updates


def _timeout(
    deadlines: Deadlines,
    first_event_ms: int | None,
    elapsed: float,
    gap: float,
    answer: Callable[[], Answer] | None,
) -> TurnTimeout:
    if elapsed + gap >= deadlines.total_s:
        detail = f"The turn took longer than {deadlines.total_s:g} s."
    elif first_event_ms is None:
        detail = f"No event within {deadlines.first_event_s:g} s of sending the question."
    else:
        detail = f"No event for {deadlines.idle_s:g} s."
    error = TurnTimeout(detail=detail)
    error.answer = answer() if answer is not None else None
    return error
