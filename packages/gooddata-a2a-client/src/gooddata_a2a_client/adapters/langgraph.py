# (C) 2026 GoodData Corporation
"""GoodData's agent as a LangGraph node that keeps the conversation in graph state.

Needs the `langgraph` extra: `pip install gooddata-a2a-client[langgraph]`.

Build the node with `agent.as_langgraph_node()`. It asks the question under `state["question"]` as
the user and on the thread its config names (by default `configurable["user"]` and
`configurable["thread_id"]`, the id LangGraph's checkpointer uses). It returns state updates: the
answer's text and charts, the question GoodData asked back, and copies of the conversations the
agent remembers. Add `GoodDataGraphState`'s keys to your graph's state.

The agent's conversation store stays the source of truth. The copies are there for a restart: when
the store no longer remembers a conversation (an `InMemoryStore` after the process restarted) and
the checkpoint does, the node puts it back first. Each copy is kept under its conversation key, so
it goes back only to the same user, workspace and agent, and only within the agent's conversation
TTL. A change GoodData proposed is part of the copy, so its follow-up is still checked by the
agent's write policy after a restart.

`agent.forget()` does not reach the checkpoint: clear `gd_conversations` in the thread's state as
well (for example with `graph.update_state()`), or the next turn puts the conversation back.
"""

# No `from __future__ import annotations`: LangGraph finds the config parameter by its annotation.
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer
from pydantic import JsonValue, ValidationError

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.adapters._core import federated_error, require_write_guard
from gooddata_a2a_client.adapters.langchain import ConfigReader, default_thread, default_user
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.errors import ConfigError, IdentityMissing
from gooddata_a2a_client.federation.agent import FederatedAgent
from gooddata_a2a_client.federation.models import FederatedAnswer, FederatedFinal, WorkspaceEvent
from gooddata_a2a_client.store.base import ConversationState
from gooddata_a2a_client.turn import Final, Progress

_logger = get_logger(__name__)

Copies = dict[str, dict[str, JsonValue]]


class PendingClarification(TypedDict):
    """What GoodData asked back; answer it as the next question on the same thread.

    Attributes:
        question: The question to show the user.
        workspace: The workspace that asked, when the target is federated.
        options: Choices GoodData offered, if any.
    """

    question: str
    workspace: str | None
    options: list[str]


class GoodDataGraphState(TypedDict, total=False):
    """The keys the node writes; add them to your graph's state.

    Attributes:
        gd_text: The answer as markdown.
        gd_charts: The answer's charts as JSON, replaced on every turn.
        gd_pending: What GoodData asked back, or None.
        gd_error: Why the turn failed (`code`, `user_message`), or None.
        gd_conversations: The conversations the agent remembers on this thread, as
            `ConversationState` JSON by conversation key (one per user, workspace and agent); put
            back after a restart. None for a federated target.
    """

    gd_text: str
    gd_charts: list[dict[str, JsonValue]]
    gd_pending: PendingClarification | None
    gd_error: dict[str, JsonValue] | None
    gd_conversations: Copies | None


class Node(Protocol):
    """The node `build_langgraph_node()` returns; `StateGraph.add_node()` accepts it."""

    def __call__(self, state: GoodDataGraphState, config: RunnableConfig) -> Awaitable[dict[str, Any]]:
        """Ask the state's question and return the state updates."""
        ...


def build_langgraph_node(
    target: GoodDataAgent | FederatedAgent,
    *,
    user_from: ConfigReader = default_user,
    thread_from: ConfigReader = default_thread,
    question_key: str = "question",
    workspace: str | None = None,
    allow_writes: bool = False,
) -> Node:
    """Build a LangGraph node that asks `state[question_key]` and returns `GoodDataGraphState` updates.

    Args:
        target: The agent to ask.
        user_from: Reads the end user from the node's config.
        thread_from: Reads the thread from the node's config; None starts a new conversation each time.
        question_key: The state key holding the question.
        workspace: The workspace to ask; the agent's own when None. Not for a federated target.
        allow_writes: Let the graph carry out changes GoodData proposes; see `require_write_guard()`.

    Raises:
        ConfigError: The agent's write policy is not guarded and `allow_writes` is not set, or
            `workspace` is given with a federated target.
    """
    require_write_guard(target, allow_writes=allow_writes)
    if workspace is not None and isinstance(target, FederatedAgent):
        raise ConfigError(detail="A federated target routes questions itself; do not pass workspace.")

    # LangGraph reads this annotation at run time and passes the node only the keys of a TypedDict
    # it names; `Mapping` gets the whole state, the question included.
    async def gooddata(state: Mapping[str, Any], config: RunnableConfig) -> dict[str, Any]:
        question = state.get(question_key)
        if not isinstance(question, str) or not question.strip():
            raise ConfigError(detail=f"The graph state has no question under {question_key!r}.")
        user = user_from(config)
        if user is None:
            raise IdentityMissing(detail="The node's config has no user for GoodData.")
        thread = thread_from(config)
        if isinstance(target, GoodDataAgent):
            if thread is None:
                return _single_updates(await _ask_agent(target, question, user, None, workspace), workspace, None)
            key = await target._thread_key(thread, user=user, workspace=workspace, agent=None)
            copies = _read_copies(target, state.get("gd_conversations"))
            if key in copies:
                await target._restore(key, copies[key])
            answer = await _ask_agent(target, question, user, thread, workspace)
            remembered = await target._saved(key)
            kept: Copies = {k: c.model_dump(mode="json") for k, c in copies.items() if k != key}
            if remembered is not None:
                kept[key] = remembered.model_dump(mode="json")
            return _single_updates(answer, workspace, kept)
        return _federated_updates(await _ask_federated(target, question, user, thread))

    return gooddata


def route_on_clarification(state: Mapping[str, Any]) -> Literal["ask_user", "done"]:
    """Route to `ask_user` when GoodData asked back, else to `done`; use it for a conditional edge."""
    return "ask_user" if state.get("gd_pending") else "done"


def _read_copies(agent: GoodDataAgent, value: object) -> dict[str, ConversationState]:
    """Read the checkpoint's copies, leaving out unreadable ones and those older than the TTL."""
    if not isinstance(value, Mapping):
        return {}
    copies: dict[str, ConversationState] = {}
    for key, raw in value.items():
        try:
            state = ConversationState.model_validate(raw)
        except ValidationError:
            _logger.warning("Ignoring an unreadable conversation copy in the graph state.")
            continue
        if isinstance(key, str) and agent._fresh(state):
            copies[key] = state
    return copies


def _writer() -> Callable[[Any], None]:
    try:
        return get_stream_writer()
    except RuntimeError:
        # Called outside a running graph, such as directly in a test: nobody to stream to.
        return lambda _chunk: None


async def _ask_agent(
    agent: GoodDataAgent, question: str, user: str, thread: str | None, workspace: str | None
) -> Answer:
    write = _writer()
    final: Answer | None = None
    async with aclosing(agent.stream(question, user=user, thread=thread, workspace=workspace, safe=True)) as events:
        async for event in events:
            if isinstance(event, Progress):
                write({"gooddata": {"progress": event.text, "workspace": workspace}})
            elif isinstance(event, Final):
                final = event.answer
    if final is None:
        raise AssertionError("A turn always ends with a Final event.")
    return final


async def _ask_federated(agent: FederatedAgent, question: str, user: str, thread: str | None) -> FederatedAnswer:
    write = _writer()
    final: FederatedAnswer | None = None
    async with aclosing(agent.stream(question, user=user, thread=thread, safe=True)) as events:
        async for event in events:
            if isinstance(event, WorkspaceEvent) and isinstance(event.event, Progress):
                write({"gooddata": {"progress": event.event.text, "workspace": event.workspace_id}})
            elif isinstance(event, FederatedFinal):
                final = event.answer
    if final is None:
        raise AssertionError("A federated question always ends with a FederatedFinal event.")
    return final


def _single_updates(answer: Answer, workspace: str | None, copies: Copies | None) -> dict[str, Any]:
    pending: PendingClarification | None = None
    if answer.needs_input:
        options = [option for q in answer.questions for option in q.options]
        pending = {"question": answer.text, "workspace": workspace, "options": options}
    return {
        "gd_text": answer.text,
        "gd_charts": [chart.model_dump(mode="json") for chart in answer.charts],
        "gd_pending": pending,
        "gd_error": answer.error.model_dump(mode="json") if answer.state == "failed" and answer.error else None,
        "gd_conversations": copies,
    }


def _federated_updates(answer: FederatedAnswer) -> dict[str, Any]:
    pending: PendingClarification | None = None
    if answer.pending is not None:
        options = [option for q in answer.pending.questions for option in q.options]
        options += [choice.title or choice.id for choice in answer.pending.choices]
        pending = {"question": answer.pending.text, "workspace": answer.pending.workspace_id, "options": options}
    error = federated_error(answer)
    return {
        "gd_text": answer.merged_text,
        "gd_charts": [
            {**c.chart.model_dump(mode="json"), "workspace_id": c.workspace_id, "workspace_title": c.workspace_title}
            for c in answer.charts
        ],
        "gd_pending": pending,
        "gd_error": error.model_dump(mode="json") if error is not None else None,
        "gd_conversations": None,
    }


if TYPE_CHECKING:
    from langgraph.graph import StateGraph

    def _fits_state_graph(graph: StateGraph[Any], node: Node) -> None:
        """Never runs: CI type-checks `src`, so a node or router LangGraph rejects fails there."""
        graph.add_node("gooddata", node)
        graph.add_conditional_edges("gooddata", route_on_clarification)
