# (C) 2026 GoodData Corporation
"""The result of a federated question: each workspace's answer, side by side, and what covered it."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, computed_field

from gooddata_a2a_client.answer import Answer, Chart, ErrorInfo
from gooddata_a2a_client.store.federation import PendingInput
from gooddata_a2a_client.turn import TurnEvent


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class RouteDecision(_Frozen):
    """One workspace a router chose for a question.

    Attributes:
        workspace_id: The workspace to ask.
        sub_question: The question to ask there, when the router rephrased it for that workspace.
        reason: Why the router chose it, for logs; never shown as an answer.
    """

    workspace_id: str
    sub_question: str | None = None
    reason: str = ""


class WorkspaceAnswer(_Frozen):
    """What one workspace of a federated question returned.

    Attributes:
        workspace_id: The workspace id.
        title: The workspace title.
        status: `answered`, `needs_input` (it asked back), `failed`, or `skipped` (not asked).
        answer: The workspace's answer; for a failure, what arrived before it, if anything.
        error: Why it failed.
        reason: Why it was routed or skipped.
        sub_question: The question sent there, when it differs from the user's.
        latency_ms: How long the workspace took.
    """

    workspace_id: str
    title: str
    status: Literal["answered", "needs_input", "failed", "skipped"]
    answer: Answer | None = None
    error: ErrorInfo | None = None
    reason: str = ""
    sub_question: str | None = None
    latency_ms: int = 0


class AttributedChart(_Frozen):
    """A chart with the workspace it came from.

    Attributes:
        workspace_id: The workspace id.
        workspace_title: The workspace title, to head the chart with.
        chart: The chart.
    """

    workspace_id: str
    workspace_title: str
    chart: Chart


class Coverage(_Frozen):
    """Which workspaces of the set answered the question.

    Attributes:
        answered: Workspaces that answered.
        needs_input: Workspaces that asked the user something.
        failed: Workspaces that were asked and failed, such as by timing out.
        skipped: Workspaces of the set that were not asked: not routed, or cut by the total timeout.
    """

    answered: tuple[str, ...] = ()
    needs_input: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


class Synthesis(_Frozen):
    """The combined text of a federated answer.

    Attributes:
        text: The combined text.
        sources: The workspaces it draws on, by id.
        kind: `template` (assembled without an LLM) or `llm`.
        fell_back: Whether an LLM's text failed the checks and the template text was used instead.
    """

    text: str
    sources: tuple[str, ...] = ()
    kind: Literal["template", "llm"] = "template"
    fell_back: bool = False


class FederatedAnswer(_Frozen):
    """The answer to a question asked across several workspaces.

    Numbers are never combined across workspaces: each workspace's answer stays its own, and
    `merged_text` puts them side by side, naming where each came from.

    Attributes:
        merged_text: The combined text, ready to show.
        workspaces: Each routed workspace's result, in route order.
        charts: Every chart, with the workspace it came from.
        coverage: Which workspaces answered, asked back, failed or were skipped.
        state: `completed` (every routed workspace answered), `partial` (some failed),
            `input-required` (the user must answer or choose), or `failed` (none answered).
        pending: What the user is asked, when `state` is `input-required`.
        route: The router's decisions; empty for a follow-up or a choice the user made.
        followed_up: Whether the question went to the last turn's workspaces without routing.
        synthesis: How `merged_text` was made.
        trace_id: The trace id every workspace's turn joined.
        latency_ms: The whole federated question, in milliseconds.
    """

    merged_text: str
    workspaces: tuple[WorkspaceAnswer, ...] = ()
    charts: tuple[AttributedChart, ...] = ()
    coverage: Coverage = Coverage()
    state: Literal["completed", "partial", "input-required", "failed"]
    pending: PendingInput | None = None
    route: tuple[RouteDecision, ...] = ()
    followed_up: bool = False
    synthesis: Synthesis = Synthesis(text="")
    trace_id: str | None = None
    latency_ms: int = 0

    @computed_field
    @property
    def needs_input(self) -> bool:
        """Whether the user must answer a question or choose a workspace."""
        return self.state == "input-required"

    @property
    def text(self) -> str:
        """The combined text; the same as `merged_text`, as on `Answer`."""
        return self.merged_text

    @property
    def answers_by_workspace(self) -> Mapping[str, Answer]:
        """The answers of the workspaces that answered or asked back, by workspace id (read-only)."""
        return MappingProxyType(
            {
                w.workspace_id: w.answer
                for w in self.workspaces
                if w.answer is not None and w.status in ("answered", "needs_input")
            }
        )


class RouteDecided(_Frozen):
    """The workspaces a federated question goes to.

    Attributes:
        decisions: The router's decisions, or the follow-up targets.
        followed_up: Whether these are the last turn's workspaces, chosen without routing.
    """

    decisions: tuple[RouteDecision, ...]
    followed_up: bool = False


class WorkspaceEvent(_Frozen):
    """An event of one workspace's turn.

    Attributes:
        workspace_id: The workspace it came from.
        event: The turn event, such as `Progress`; a workspace's `Final` arrives here too.
    """

    workspace_id: str
    event: TurnEvent


class FederatedFinal(_Frozen):
    """The federated answer; always the last event.

    Attributes:
        answer: The federated answer.
    """

    answer: FederatedAnswer


FederatedEvent = RouteDecided | WorkspaceEvent | FederatedFinal
"""What `FederatedAgent.stream()` yields."""
