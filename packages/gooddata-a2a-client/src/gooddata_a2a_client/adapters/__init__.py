# (C) 2026 GoodData Corporation
"""Use GoodData's agent as a tool in agent frameworks, one call each.

Every adapter takes the end user from the framework's run context, never from the model's
arguments, and wraps `GoodDataAgent` or `FederatedAgent`. Build them with the agent's methods
(`openai_tool()`, `anthropic_tool()`, `as_langchain_tool()`, `as_langgraph_node()`); each imports
its module, and its framework, only when called. This package exports the types those return.
"""

from gooddata_a2a_client.adapters._core import (
    DEFAULT_DESCRIPTION,
    DEFAULT_NAME,
    RESERVED_ARGS,
    ToolOutput,
    ToolSpec,
    tool_spec,
)

__all__ = [
    "DEFAULT_DESCRIPTION",
    "DEFAULT_NAME",
    "RESERVED_ARGS",
    "ToolOutput",
    "ToolSpec",
    "tool_spec",
]
