# (C) 2026 GoodData Corporation
"""GoodData's agent as a LangGraph node that keeps the conversation in graph state.

Needs the `langgraph` extra: `pip install gooddata-a2a-client[langgraph]`.

`gooddata_node()` asks the question under `state["question"]` as the user and on the thread its
config names (by default `configurable["user"]` and `configurable["thread_id"]`, the id LangGraph's
checkpointer uses). It returns state updates: the answer's text and charts, the question GoodData
asked back, and a mirror of the conversation the agent remembers. Add `GoodDataGraphState`'s keys to
your graph's state.

The agent's conversation store stays the source of truth. The mirror is there for a restart: when
the store no longer remembers the thread (an `InMemoryStore` after the process restarted) and the
checkpoint does, the node puts the conversation back first. A change GoodData proposed is part of
the mirror, so its follow-up is still checked by the agent's write policy after a restart.
"""

# No `from __future__ import annotations`: LangGraph finds the config parameter by its annotation.
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from typing import Any, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer
from pydantic import JsonValue

from gooddata_a2a_client.adapters._core import require_write_guard
from gooddata_a2a_client.adapters.langchain import ConfigReader, default_thread, default_user
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.errors import ConfigError, IdentityMissing
from gooddata_a2a_client.federation.agent import FederatedAgent
from gooddata_a2a_client.federation.models import FederatedAnswer, FederatedFinal, WorkspaceEvent
from gooddata_a2a_client.store.base import ConversationState
from gooddata_a2a_client.turn import Final, Progress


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
    """The keys `gooddata_node()` writes; add them to your graph's state.

    Attributes:
        gd_text: The answer as markdown.
        gd_charts: The answer's charts as JSON, replaced on every turn.
        gd_pending: What GoodData asked back, or None.
        gd_error: Why the turn failed (`code`, `user_message`), or None.
        gd_conversation: The conversation the agent remembers for the thread, as
            `ConversationState` JSON; put back after a restart. Not kept for a federated target.
    """

    gd_text: str
    gd_charts: list[dict[str, JsonValue]]
    gd_pending: PendingClarification | None
    gd_error: dict[str, JsonValue] | None
    gd_conversation: dict[str, JsonValue] | None


Node = Callable[[dict[str, Any], RunnableConfig], Awaitable[dict[str, Any]]]


def gooddata_node(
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

    async def gooddata(state: dict[str, Any], config: RunnableConfig) -> dict[str, Any]:
        question = state.get(question_key)
        if not isinstance(question, str) or not question.strip():
            raise ConfigError(detail=f"The graph state has no question under {question_key!r}.")
        user = user_from(config)
        if user is None:
            raise IdentityMissing(detail="The node's config has no user for GoodData.")
        thread = thread_from(config)
        if isinstance(target, GoodDataAgent):
            if thread is not None:
                await _restore(target, state.get("gd_conversation"), thread, user, workspace)
            answer = await _ask_agent(target, question, user, thread, workspace)
            remembered = (
                await target.conversation(thread, user=user, workspace=workspace) if thread is not None else None
            )
            return _single_updates(answer, workspace, remembered)
        return _federated_updates(await _ask_federated(target, question, user, thread))

    return gooddata


def route_on_clarification(state: dict[str, Any]) -> Literal["ask_user", "done"]:
    """Route to `ask_user` when GoodData asked back, else to `done`; use it for a conditional edge."""
    return "ask_user" if state.get("gd_pending") else "done"


async def _restore(agent: GoodDataAgent, mirrored: object, thread: str, user: str, workspace: str | None) -> None:
    if not isinstance(mirrored, dict):
        return
    await agent.restore(thread, ConversationState.model_validate(mirrored), user=user, workspace=workspace)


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


def _single_updates(answer: Answer, workspace: str | None, remembered: ConversationState | None) -> dict[str, Any]:
    pending: PendingClarification | None = None
    if answer.needs_input:
        options = [option for q in answer.questions for option in q.options]
        pending = {"question": answer.text, "workspace": workspace, "options": options}
    return {
        "gd_text": answer.text,
        "gd_charts": [chart.model_dump(mode="json") for chart in answer.charts],
        "gd_pending": pending,
        "gd_error": answer.error.model_dump(mode="json") if answer.state == "failed" and answer.error else None,
        "gd_conversation": remembered.model_dump(mode="json") if remembered is not None else None,
    }


def _federated_updates(answer: FederatedAnswer) -> dict[str, Any]:
    pending: PendingClarification | None = None
    if answer.pending is not None:
        options = [option for q in answer.pending.questions for option in q.options]
        options += [choice.title or choice.id for choice in answer.pending.choices]
        pending = {"question": answer.pending.text, "workspace": answer.pending.workspace_id, "options": options}
    error = (
        next((w.error for w in answer.workspaces if w.error is not None), None) if answer.state == "failed" else None
    )
    return {
        "gd_text": answer.merged_text,
        "gd_charts": [
            {**c.chart.model_dump(mode="json"), "workspace_id": c.workspace_id, "workspace_title": c.workspace_title}
            for c in answer.charts
        ],
        "gd_pending": pending,
        "gd_error": error.model_dump(mode="json") if error is not None else None,
        "gd_conversation": None,
    }
