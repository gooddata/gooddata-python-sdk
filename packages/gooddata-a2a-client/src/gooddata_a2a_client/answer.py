# (C) 2026 GoodData Corporation
"""The typed answer to one question: text, charts with rows, questions, suggestions, objects."""

from __future__ import annotations

from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, JsonValue, SerializeAsAny, computed_field

State = Literal[
    "submitted",
    "working",
    "input-required",
    "auth-required",
    "completed",
    "failed",
    "canceled",
    "rejected",
    "unknown",
]
"""The A2A task states, spelled the same for both protocol versions."""


def to_state(value: object) -> State:
    """Return `value` as a `State`; anything that is not one is `unknown`."""
    for state in get_args(State):
        if value == state:
            return state
    return "unknown"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Column(_Frozen):
    """One column of a chart's rows.

    Attributes:
        name: The column's display name, as GoodData sent it.
        type: `attribute`, or the metric type GoodData sent (usually `metric`).
        format: GoodData's number format of a metric column, when sent.
    """

    name: str
    type: str
    format: str | None = None


class Chart(_Frozen):
    """A visualization the agent made, with the rows it computed when GoodData shared them.

    Attributes:
        id: The visualization id; `visualization-data` refers to it.
        type: The chart type, such as `bar_chart`, `line_chart` or `table`.
        title: The chart's title.
        columns: The attribute columns, then the metric columns, repeated metrics dropped.
        row_labels: The attribute values of each row.
        rows: The raw metric values of each row.
        formatted_rows: The metric values formatted by GoodData, the raw value where none was sent.
        row_count: The number of rows GoodData computed; more than `len(rows)` when truncated.
        truncated: Whether GoodData sent fewer rows than it computed.
        rows_error: Why the rows are missing; None when they arrived.
        spec: The visualization definition as GoodData sent it.
    """

    id: str
    type: str = "table"
    title: str = ""
    columns: tuple[Column, ...] = ()
    row_labels: tuple[tuple[JsonValue, ...], ...] = ()
    rows: tuple[tuple[JsonValue, ...], ...] = ()
    formatted_rows: tuple[tuple[JsonValue, ...], ...] = ()
    row_count: int = 0
    truncated: bool = False
    rows_error: str | None = None
    spec: JsonValue = None

    @property
    def attributes(self) -> tuple[Column, ...]:
        """The attribute columns."""
        return tuple(c for c in self.columns if c.type == "attribute")

    @property
    def metrics(self) -> tuple[Column, ...]:
        """The metric columns, in the order of the values in `rows`."""
        return tuple(c for c in self.columns if c.type != "attribute")


class ClarifyingQuestion(_Frozen):
    """A question the agent asks back; answer it with another question in the same conversation.

    Attributes:
        text: The question.
        control_type: How the agent expects the answer: `text`, or a choice type.
        options: The choices offered, if any.
    """

    text: str
    control_type: str = "text"
    options: tuple[str, ...] = ()


class Suggestion(_Frozen):
    """A follow-up the agent proposes.

    Attributes:
        text: What to show the user.
        query: The question to send when the user picks it; None when `text` is the question.
        kind: The kind of suggestion when GoodData says, such as `follow_up` or `action`.
    """

    text: str
    query: str | None = None
    kind: str | None = None


class FoundObject(_Frozen):
    """A workspace object the agent's search found.

    Attributes:
        id: The object id.
        type: The object type, such as `metric`, `attribute` or `dashboard`.
        title: The object's title; the id when it has none.
        description: The object's description.
    """

    id: str
    type: str
    title: str
    description: str = ""


class UnhandledArtifact(_Frozen):
    """An artifact no reader handled, kept so nothing the agent returned is lost.

    Attributes:
        name: The artifact name, such as `key-driver-analysis`.
        artifact_id: The artifact id, when sent.
        parts: The artifact's parts as sent: each has one of `text`, `data` or `file`.
    """

    name: str
    artifact_id: str | None = None
    parts: tuple[JsonValue, ...] = ()


class ReaderResult(_Frozen):
    """What a reader added with `register_reader()` made of its artifacts.

    Attributes:
        name: The artifact name the reader is registered for.
        value: The model the reader returned.
    """

    name: str
    value: SerializeAsAny[BaseModel]


class Provenance(_Frozen):
    """How the answer was obtained.

    Attributes:
        protocol_version: The A2A version spoken.
        endpoint: The endpoint the question went to.
        agent_id: The agent id; None for the workspace's default agent.
        auth: How the request was signed, from `AuthProvider.describe()`.
        latency_ms: The whole turn, in milliseconds.
        first_event_ms: Until the first event of the stream, in milliseconds.
        retries: How many times the request was sent again.
        trace_id: The W3C trace id the turn was sent with, to find it in GoodData's traces.
    """

    protocol_version: Literal["1.0", "0.3"]
    endpoint: str
    agent_id: str | None = None
    auth: str = ""
    latency_ms: int = 0
    first_event_ms: int | None = None
    retries: int = 0
    trace_id: str | None = None


class ErrorInfo(_Frozen):
    """Why the turn failed, on an answer returned instead of an exception.

    Attributes:
        code: The error class name, such as `TurnTimeout`.
        user_message: Text safe to show the end user.
    """

    code: str
    user_message: str


class WriteIntent(_Frozen):
    """A change in GoodData that an answer proposes and a follow-up would carry out.

    Attributes:
        kind: What would change.
        artifact: The artifact name or data key that showed the proposal.
        summary: A short description safe to show the user; never the question text.
    """

    kind: Literal["alert", "dashboard", "metric", "visualization", "other"]
    artifact: str
    summary: str = ""


class Answer(_Frozen):
    """GoodData's answer to one question.

    Attributes:
        text: The answer text, object references replaced by their titles.
        raw_text: The answer text as the agent wrote it.
        state: The task state the turn ended in.
        context_id: GoodData's conversation id; send it with the next question to follow up.
        task_id: The task id.
        charts: The visualizations, with their rows.
        questions: Clarifying questions the agent asks back.
        suggestions: Follow-ups the agent proposes.
        objects: Workspace objects the agent's search found, each once.
        extras: What readers added with `register_reader()` made of their artifacts.
        unhandled: Artifacts no reader handled.
        progress: The agent's progress lines, in order.
        provenance: How the answer was obtained.
        error: Why the turn failed, when the answer stands in for an exception.
        raw: The folded task as received, when asked for.
    """

    text: str = ""
    raw_text: str = ""
    state: State = "unknown"
    context_id: str | None = None
    task_id: str | None = None
    charts: tuple[Chart, ...] = ()
    questions: tuple[ClarifyingQuestion, ...] = ()
    suggestions: tuple[Suggestion, ...] = ()
    objects: tuple[FoundObject, ...] = ()
    extras: tuple[ReaderResult, ...] = ()
    unhandled: tuple[UnhandledArtifact, ...] = ()
    progress: tuple[str, ...] = ()
    provenance: Provenance | None = None
    error: ErrorInfo | None = None
    raw: JsonValue = None

    @computed_field
    @property
    def needs_input(self) -> bool:
        """Whether the agent waits for the user to answer a question."""
        return self.state == "input-required"

    @property
    def trace_id(self) -> str | None:
        """The W3C trace id the turn was sent with, to quote to GoodData; None without provenance."""
        return self.provenance.trace_id if self.provenance else None

    def extra(self, name: str) -> BaseModel | None:
        """Return what the reader registered for `name` made of the answer, if anything."""
        return next((e.value for e in self.extras if e.name == name), None)
