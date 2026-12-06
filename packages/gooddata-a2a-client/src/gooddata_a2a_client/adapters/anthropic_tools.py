# (C) 2026 GoodData Corporation
"""GoodData's agent as an Anthropic Messages API tool: a JSON definition and a `dispatch()`.

Plain JSON in both directions, so it needs no `anthropic` package. The end user is passed by your
code to `dispatch()`, never read from the model's input.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from typing import Any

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


@dataclass(frozen=True)
class AnthropicTool:
    """The tool for Anthropic's Messages API.

    Attributes:
        definition: Pass it in the request's `tools` list.
        spec: The tool's name, description and input schema.
    """

    definition: dict[str, JsonValue]
    spec: ToolSpec
    target: AskTarget = field(repr=False)

    async def run(self, tool_use: object, *, user: str | None, thread: str | None = None) -> ToolOutput:
        """Run a `tool_use` block the model sent and return the full output.

        Args:
            tool_use: The `tool_use` content block, as the SDK's object or a mapping.
            user: The end user, from your session; never from the block.
            thread: The conversation to continue, such as your chat id.
        """
        tool_input = _field(tool_use, "input")
        if not isinstance(tool_input, Mapping):
            return error_output(ToolArgumentError(detail="The tool_use block has no input object."))
        return await run_tool(self.target, tool_input, user=user, thread=thread, spec=self.spec)

    async def dispatch(self, tool_use: object, *, user: str | None, thread: str | None = None) -> dict[str, JsonValue]:
        """Run a `tool_use` block and return the `tool_result` block to send back in the next user turn."""
        return tool_result(tool_use, await self.run(tool_use, user=user, thread=thread))


@dataclass(frozen=True)
class AnthropicToolSync:
    """Blocking version of `AnthropicTool`, running on a sync agent's loop.

    Attributes:
        definition: Pass it in the request's `tools` list.
    """

    tool: AnthropicTool = field(repr=False)
    runner: Callable[[Coroutine[Any, Any, ToolOutput]], ToolOutput] = field(repr=False)

    @property
    def definition(self) -> dict[str, JsonValue]:
        """The tool definition for the request's `tools` list."""
        return self.tool.definition

    def run(self, tool_use: object, *, user: str | None, thread: str | None = None) -> ToolOutput:
        """Run a `tool_use` block and return the full output; see `AnthropicTool.run()`."""
        return self.runner(self.tool.run(tool_use, user=user, thread=thread))

    def dispatch(self, tool_use: object, *, user: str | None, thread: str | None = None) -> dict[str, JsonValue]:
        """Run a `tool_use` block and return the `tool_result` block; see `AnthropicTool.dispatch()`."""
        return tool_result(tool_use, self.run(tool_use, user=user, thread=thread))


def build_anthropic_tool(
    target: AskTarget, *, spec: ToolSpec | None = None, allow_writes: bool = False
) -> AnthropicTool:
    """Build the Anthropic tool over `target`.

    Args:
        target: The agent to ask.
        spec: The tool's spec; `tool_spec()` when None.
        allow_writes: Let a model carry out changes GoodData proposes; see `require_write_guard()`.

    Raises:
        ConfigError: The agent's write policy is not guarded and `allow_writes` is not set.
    """
    require_write_guard(target, allow_writes=allow_writes)
    spec = spec or tool_spec()
    definition: dict[str, JsonValue] = {
        "name": spec.name,
        "description": spec.description,
        "input_schema": dict(spec.parameters),
    }
    return AnthropicTool(definition=definition, spec=spec, target=target)


def tool_result(tool_use: object, output: ToolOutput) -> dict[str, JsonValue]:
    """Return the `tool_result` block answering `tool_use` with `output`."""
    tool_use_id = _field(tool_use, "id")
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id if isinstance(tool_use_id, str) else "",
        "content": [{"type": "text", "text": output.text}],
        "is_error": output.is_error,
    }


def _field(block: object, name: str) -> object:
    if isinstance(block, Mapping):
        return block.get(name)
    return getattr(block, name, None)
