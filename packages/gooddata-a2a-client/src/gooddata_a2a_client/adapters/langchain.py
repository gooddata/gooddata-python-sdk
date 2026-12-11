# (C) 2026 GoodData Corporation
"""GoodData's agent as a LangChain tool.

Needs the `langchain` extra: `pip install gooddata-a2a-client[langchain]`. Build it with
`agent.as_langchain_tool()`, which imports this module only then.

The tool reads the end user and the thread from the `RunnableConfig` of the run, by default
`config["configurable"]["user"]` and `config["configurable"]["thread_id"]`, never from the model's
arguments. It answers with `response_format="content_and_artifact"`: the model reads the markdown
text, and your code gets `ToolOutput.to_json()` (charts with their rows) as the message's artifact.
"""

# No `from __future__ import annotations`: LangChain finds the config parameter by its annotation,
# and a string annotation would hide it.
from collections.abc import Callable
from typing import Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import StructuredTool, ToolException

from gooddata_a2a_client.adapters._core import AskTarget, ToolSpec, require_write_guard, run_tool, tool_spec
from gooddata_a2a_client.errors import IdentityMissing

ConfigReader = Callable[[RunnableConfig], str | None]


def default_user(config: RunnableConfig) -> str | None:
    """Return `config["configurable"]["user"]`, or None."""
    value = (config.get("configurable") or {}).get("user")
    return value if isinstance(value, str) and value else None


def default_thread(config: RunnableConfig) -> str | None:
    """Return `config["configurable"]["thread_id"]`, the id LangGraph checkpoints use, or None."""
    value = (config.get("configurable") or {}).get("thread_id")
    return str(value) if value else None


def build_langchain_tool(
    target: AskTarget,
    *,
    user_from: ConfigReader = default_user,
    thread_from: ConfigReader = default_thread,
    spec: ToolSpec | None = None,
    allow_writes: bool = False,
) -> StructuredTool:
    """Build the LangChain tool over `target`.

    Args:
        target: The agent to ask.
        user_from: Reads the end user from the run's config.
        thread_from: Reads the conversation to continue from the run's config; None starts a new
            conversation on every call.
        spec: The tool's name, description and schema; `tool_spec()` when None.
        allow_writes: Let a model carry out changes GoodData proposes; see `require_write_guard()`.

    Raises:
        ConfigError: The agent's write policy is not guarded and `allow_writes` is not set.
    """
    require_write_guard(target, allow_writes=allow_writes)
    tool = spec or tool_spec()

    async def ask_analytics(config: RunnableConfig, **arguments: Any) -> tuple[str, dict[str, Any]]:
        user = user_from(config)
        if user is None:
            # Your code did not put the user in the run's config: a setup error, not the model's.
            raise IdentityMissing(detail="The run's config has no user for the GoodData tool.")
        output = await run_tool(target, arguments, user=user, thread=thread_from(config), spec=tool)
        if output.is_error:
            raise ToolException(output.text)
        return output.text, output.to_json()

    return StructuredTool.from_function(
        coroutine=ask_analytics,
        name=tool.name,
        description=tool.description,
        args_schema=dict(tool.parameters),
        response_format="content_and_artifact",
        handle_tool_error=True,
    )
