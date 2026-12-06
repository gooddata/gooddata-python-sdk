# (C) 2026 GoodData Corporation
"""GoodData's agent as an OpenAI function tool: a JSON definition and a `dispatch()`.

Plain JSON in both directions, so it needs no `openai` package. The end user is passed by your
code to `dispatch()`, never read from the model's arguments.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import JsonValue

from gooddata_a2a_client.adapters._core import (
    AskTarget,
    ToolOutput,
    ToolSpec,
    error_output,
    require_write_guard,
    run_tool,
    tool_spec,
)
from gooddata_a2a_client.errors import ToolArgumentError

Flavor = Literal["chat", "responses"]


@dataclass(frozen=True)
class OpenAITool:
    """The tool for OpenAI's Chat Completions or Responses API.

    Attributes:
        definition: Pass it in the request's `tools` list.
        spec: The tool's name, description and argument schema.
    """

    definition: dict[str, JsonValue]
    spec: ToolSpec
    target: AskTarget = field(repr=False)

    async def run(self, call: object, *, user: str | None, thread: str | None = None) -> ToolOutput:
        """Run a tool call the model made and return the full output.

        Args:
            call: The tool call: a Chat Completions `tool_calls` item, a Responses `function_call`
                item, either as a mapping, or the raw JSON arguments string.
            user: The end user, from your session; never from the call.
            thread: The conversation to continue, such as your chat id.
        """
        try:
            arguments = _arguments(call)
        except ToolArgumentError as error:
            return error_output(error)
        return await run_tool(self.target, arguments, user=user, thread=thread, spec=self.spec)

    async def dispatch(self, call: object, *, user: str | None, thread: str | None = None) -> str:
        """Run a tool call and return the content of the tool message to send back to the model."""
        return content(await self.run(call, user=user, thread=thread))


@dataclass(frozen=True)
class OpenAIToolSync:
    """Blocking version of `OpenAITool`, running on a sync agent's loop.

    Attributes:
        definition: Pass it in the request's `tools` list.
    """

    tool: OpenAITool = field(repr=False)
    runner: Callable[[Coroutine[Any, Any, ToolOutput]], ToolOutput] = field(repr=False)

    @property
    def definition(self) -> dict[str, JsonValue]:
        """The tool definition for the request's `tools` list."""
        return self.tool.definition

    def run(self, call: object, *, user: str | None, thread: str | None = None) -> ToolOutput:
        """Run a tool call and return the full output; see `OpenAITool.run()`."""
        return self.runner(self.tool.run(call, user=user, thread=thread))

    def dispatch(self, call: object, *, user: str | None, thread: str | None = None) -> str:
        """Run a tool call and return the tool message content; see `OpenAITool.dispatch()`."""
        return content(self.run(call, user=user, thread=thread))


def build_openai_tool(
    target: AskTarget, *, flavor: Flavor = "chat", spec: ToolSpec | None = None, allow_writes: bool = False
) -> OpenAITool:
    """Build the OpenAI tool over `target`.

    Args:
        target: The agent to ask.
        flavor: `chat` for Chat Completions (nested `function`), `responses` for the Responses API
            (flat).
        spec: The tool's spec; `tool_spec()` when None.
        allow_writes: Let a model carry out changes GoodData proposes; see `require_write_guard()`.

    Raises:
        ConfigError: The agent's write policy is not guarded and `allow_writes` is not set.
    """
    require_write_guard(target, allow_writes=allow_writes)
    spec = spec or tool_spec()
    function: dict[str, JsonValue] = {
        "name": spec.name,
        "description": spec.description,
        "parameters": dict(spec.parameters),
        "strict": False,
    }
    definition: dict[str, JsonValue] = (
        {"type": "function", "function": function} if flavor == "chat" else {"type": "function", **function}
    )
    return OpenAITool(definition=definition, spec=spec, target=target)


def content(output: ToolOutput) -> str:
    """Return the tool message content for `output`: the text, marked as an error when it failed."""
    return f"Error: {output.text}" if output.is_error else output.text


def _arguments(call: object) -> Mapping[str, object]:
    raw: object = call
    if isinstance(call, Mapping):
        function = call.get("function")
        raw = function.get("arguments") if isinstance(function, Mapping) else call.get("arguments")
    elif not isinstance(call, str):
        function = getattr(call, "function", None)
        raw = getattr(function if function is not None else call, "arguments", None)
    if isinstance(raw, Mapping):
        return raw
    if not isinstance(raw, str):
        raise ToolArgumentError(detail="The tool call has no arguments.")
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        raise ToolArgumentError(detail="The tool call's arguments are not valid JSON.") from None
    if not isinstance(parsed, dict):
        raise ToolArgumentError(detail="The tool call's arguments are not a JSON object.")
    return parsed
