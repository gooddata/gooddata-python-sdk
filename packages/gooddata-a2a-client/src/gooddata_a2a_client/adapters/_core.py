# (C) 2026 GoodData Corporation
"""What every framework adapter shares: the tool's schema, one call, and its output.

A tool call is written by a model. Two rules follow, and every adapter gets them from here:

- The end user never comes from the call's arguments. Adapters take the user from the framework's
  run context or the caller's code, the schema declares no identity field, and a call that names
  one is refused before anything is sent.
- A follow-up that would carry out a change GoodData proposed is decided by the agent's
  `WritePolicy`, never by the model. `require_write_guard()` refuses to build an adapter over an
  agent that would let such a follow-up through unchecked, unless the caller opts in.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import JsonValue

from gooddata_a2a_client.answer import Answer, Chart, ClarifyingQuestion, ErrorInfo
from gooddata_a2a_client.errors import (
    ConfigError,
    GoodDataAgentError,
    IdentityArgumentRejected,
    ToolArgumentError,
    TurnFailed,
)
from gooddata_a2a_client.federation.models import FederatedAnswer
from gooddata_a2a_client.policies.write import WritePolicy
from gooddata_a2a_client.render.markdown import to_markdown

DEFAULT_NAME = "ask_analytics"
DEFAULT_DESCRIPTION = (
    "Answer a business question from GoodData analytics, as the current user and with that user's "
    "data permissions. Returns the answer as text, with any charts and their data. Ask in plain "
    "language; when the answer asks back, call again with the user's reply."
)
RESERVED_ARGS: frozenset[str] = frozenset({"user", "user_id", "email", "identity", "token", "as_user"})
"""Argument names that would choose the user; a call carrying any of them is refused."""


@dataclass(frozen=True)
class ToolSpec:
    """The tool as a model sees it.

    Attributes:
        name: The tool's name.
        description: What the tool does; it says that answers come as the current user.
        parameters: The JSON schema of the arguments: `question`, and `workspace` when allowed.
    """

    name: str
    description: str
    parameters: Mapping[str, JsonValue]

    @property
    def takes_workspace(self) -> bool:
        """Whether the model may choose the workspace."""
        properties = self.parameters.get("properties")
        return isinstance(properties, Mapping) and "workspace" in properties


def tool_spec(
    *, name: str = DEFAULT_NAME, description: str = DEFAULT_DESCRIPTION, workspace_arg: bool = False
) -> ToolSpec:
    """Return the tool's spec.

    Args:
        name: The tool's name.
        description: What the tool does, as the model reads it.
        workspace_arg: Let the model pass a workspace id; off by default, so the caller's code
            decides where questions go.

    Raises:
        ConfigError: `name` is empty.
    """
    if not name:
        raise ConfigError(detail="The tool needs a name.")
    properties: dict[str, JsonValue] = {
        "question": {"type": "string", "description": "The question, in the user's words."}
    }
    if workspace_arg:
        properties["workspace"] = {"type": "string", "description": "The GoodData workspace id to ask."}
    parameters: dict[str, JsonValue] = {
        "type": "object",
        "properties": properties,
        "required": ["question"],
        "additionalProperties": False,
    }
    return ToolSpec(name=name, description=description, parameters=parameters)


@dataclass(frozen=True)
class ToolOutput:
    """The result of one tool call.

    Attributes:
        text: The answer as markdown, charts included as tables; on failure, why.
        charts: The answer's charts; for a federated answer, every workspace's.
        needs_input: Whether GoodData asked back; the model should ask the user and call again.
        questions: What GoodData asked, when `needs_input`.
        workspaces: The workspaces that answered or asked back (federated), or the one asked.
        error: Why the call failed, or None.
        answer: The full answer, for code that wants more than the model sees.
    """

    text: str
    charts: tuple[Chart, ...] = ()
    needs_input: bool = False
    questions: tuple[ClarifyingQuestion, ...] = ()
    workspaces: tuple[str, ...] = ()
    error: ErrorInfo | None = None
    answer: Answer | FederatedAnswer | None = field(default=None, repr=False)

    @property
    def is_error(self) -> bool:
        """Whether the call failed."""
        return self.error is not None

    def to_json(self) -> dict[str, JsonValue]:
        """Return the output as plain JSON, for a tool artifact or MCP structured content.

        A federated answer's charts carry `workspace_id` and `workspace_title`.
        """
        result: dict[str, JsonValue] = {"text": self.text, "needs_input": self.needs_input}
        if isinstance(self.answer, FederatedAnswer):
            result["charts"] = [
                {
                    **c.chart.model_dump(mode="json"),
                    "workspace_id": c.workspace_id,
                    "workspace_title": c.workspace_title,
                }
                for c in self.answer.charts
            ]
        else:
            result["charts"] = [c.model_dump(mode="json") for c in self.charts]
        result["questions"] = [q.model_dump(mode="json") for q in self.questions]
        result["workspaces"] = list(self.workspaces)
        result["error"] = self.error.model_dump(mode="json") if self.error else None
        return result


class AskTarget(Protocol):
    """What an adapter wraps: `GoodDataAgent` or `FederatedAgent`."""

    @property
    def write_policy(self) -> WritePolicy | None:
        """What checks a follow-up to a change the agent proposed."""
        ...

    async def ask(
        self,
        question: str,
        *,
        user: str | None = None,
        thread: str | None = None,
        workspace: str | None = None,
        safe: bool = False,
    ) -> Answer | FederatedAnswer:
        """Ask one question and return the answer."""
        ...


def require_write_guard(target: AskTarget, *, allow_writes: bool) -> None:
    """Refuse to build a model-facing tool over an agent that lets proposed changes through unchecked.

    In a tool call, the follow-up that carries out a change GoodData proposed ("yes, create the
    alert") is written by a model. Unless `allow_writes` is set, the agent must have a
    `WritePolicy` that is read-only or asks `confirm`.

    Args:
        target: The agent the tool will wrap.
        allow_writes: The caller's explicit statement that a model may carry out proposed changes.

    Raises:
        ConfigError: The agent has no write policy, or one that allows every proposed change.
    """
    if allow_writes:
        return
    policy = target.write_policy
    if policy is not None and (policy.read_only or policy.confirm is not None):
        return
    raise ConfigError(
        detail=(
            "A model-facing tool needs a guarded write policy: pass write=WritePolicy(read_only=True) "
            "or WritePolicy(confirm=...) to the agent, or allow_writes=True to the tool."
        )
    )


def check_arguments(spec: ToolSpec, arguments: Mapping[str, object]) -> tuple[str, str | None]:
    """Return the call's question and workspace, after checking them against `spec`.

    Raises:
        IdentityArgumentRejected: The call names the user.
        ToolArgumentError: An argument is missing, unknown or of the wrong type.
    """
    reserved = sorted(RESERVED_ARGS.intersection(arguments))
    if reserved:
        raise IdentityArgumentRejected(detail=f"The call passed {', '.join(reserved)}.")
    allowed = {"question", "workspace"} if spec.takes_workspace else {"question"}
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise ToolArgumentError(detail=f"Unknown arguments: {', '.join(unknown)}.")
    question = arguments.get("question")
    if not isinstance(question, str) or not question.strip():
        raise ToolArgumentError(detail="The call needs a non-empty question.")
    workspace = arguments.get("workspace")
    if workspace is not None and (not isinstance(workspace, str) or not workspace):
        raise ToolArgumentError(detail="workspace must be a non-empty string.")
    return question, workspace


async def run_tool(
    target: AskTarget,
    arguments: Mapping[str, object],
    *,
    user: str | None,
    thread: str | None = None,
    spec: ToolSpec | None = None,
) -> ToolOutput:
    """Run one tool call and return its output; a failure is an error output, never an exception.

    The turn goes through the agent's `ask()`, so its `WritePolicy`, hooks and clarification
    policy apply exactly as for any other question.

    Args:
        target: The agent to ask.
        arguments: The call's arguments, as the model wrote them.
        user: The end user, from the framework's run context or the caller's code.
        thread: The conversation to continue, such as the framework's session id.
        spec: The tool's spec; `tool_spec()` when None.
    """
    try:
        question, workspace = check_arguments(spec or tool_spec(), arguments)
    except ToolArgumentError as error:
        return error_output(error)
    try:
        answer = await target.ask(question, user=user, thread=thread, workspace=workspace, safe=True)
    except GoodDataAgentError as error:
        # `safe` covers the turn; this is for a failure before it starts, such as a bad router.
        return error_output(error)
    return answer_output(answer, workspace)


def error_output(error: GoodDataAgentError) -> ToolOutput:
    """Return the output that stands in for `error`: its `user_message` as the text."""
    info = ErrorInfo(code=type(error).__name__, user_message=error.user_message)
    return ToolOutput(text=error.user_message, error=info)


def answer_output(answer: Answer | FederatedAnswer, workspace: str | None) -> ToolOutput:
    """Return the tool output for a finished answer; `workspace` is the one asked, if any."""
    text = to_markdown(answer)
    if isinstance(answer, FederatedAnswer):
        questions = answer.pending.questions if answer.pending else ()
        return ToolOutput(
            text=text,
            charts=tuple(c.chart for c in answer.charts),
            needs_input=answer.needs_input,
            questions=questions,
            workspaces=answer.coverage.answered + answer.coverage.needs_input,
            error=federated_error(answer),
            answer=answer,
        )
    return ToolOutput(
        text=text,
        charts=answer.charts,
        needs_input=answer.needs_input,
        questions=answer.questions,
        workspaces=(workspace,) if workspace else (),
        error=answer.error if answer.state == "failed" else None,
        answer=answer,
    )


def federated_error(answer: FederatedAnswer) -> ErrorInfo | None:
    """Return why a federated answer failed: the first workspace's error, else a generic failure."""
    if answer.state != "failed":
        return None
    first = next((w.error for w in answer.workspaces if w.error is not None), None)
    return first or ErrorInfo(code=TurnFailed.__name__, user_message=TurnFailed.default_message)
