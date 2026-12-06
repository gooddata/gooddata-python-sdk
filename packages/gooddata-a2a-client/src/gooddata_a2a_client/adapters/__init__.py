# (C) 2026 GoodData Corporation
"""Use GoodData's agent as a tool in agent frameworks, one call each.

Every adapter takes the end user from the framework's run context, never from the model's
arguments, and wraps `GoodDataAgent` or `FederatedAgent`. Framework-specific adapters live in
their own modules and import their framework only when built.
"""

from gooddata_a2a_client.adapters._core import (
    DEFAULT_DESCRIPTION,
    DEFAULT_NAME,
    RESERVED_ARGS,
    AskTarget,
    ToolOutput,
    ToolSpec,
    check_arguments,
    error_output,
    require_write_guard,
    run_tool,
    tool_spec,
)

__all__ = [
    "DEFAULT_DESCRIPTION",
    "DEFAULT_NAME",
    "RESERVED_ARGS",
    "AskTarget",
    "ToolOutput",
    "ToolSpec",
    "check_arguments",
    "error_output",
    "require_write_guard",
    "run_tool",
    "tool_spec",
]
