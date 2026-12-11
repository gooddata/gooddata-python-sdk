# (C) 2026 GoodData Corporation
"""The `*_tool()` methods of `GoodDataAgent` and `FederatedAgent`.

Each method imports its adapter only when called, so importing the package never imports a
framework, and an adapter whose extra is not installed fails with a `ConfigError` naming the extra.
Nothing here imports the `adapters` package at import time: it imports `federation`, which imports
the agent this mixin is part of.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from types import ModuleType
from typing import TYPE_CHECKING, Any, Literal

from gooddata_a2a_client._extras import PACKAGE, requires_extra

if TYPE_CHECKING:
    from langchain_core.tools import StructuredTool

    from gooddata_a2a_client.adapters._core import AskTarget, ToolSpec
    from gooddata_a2a_client.adapters.anthropic_tools import AnthropicTool
    from gooddata_a2a_client.adapters.langchain import ConfigReader
    from gooddata_a2a_client.adapters.langgraph import Node
    from gooddata_a2a_client.adapters.mcp_server import IdentityFrom, ThreadFrom
    from gooddata_a2a_client.adapters.openai_tools import OpenAITool


def load_adapter(module: str, *, extra: str | None = None) -> ModuleType:
    """Import `gooddata_a2a_client.adapters.<module>` when an adapter is built, not when the package is.

    Args:
        module: The adapter module, such as `openai_tools`.
        extra: The extra that installs the adapter's framework; None when it needs none.

    Raises:
        ConfigError: The adapter's framework is not installed.
    """
    name = f"{PACKAGE}.adapters.{module}"
    if extra is None:
        return importlib.import_module(name)
    with requires_extra(extra, what=f"The {extra} adapter"):
        return importlib.import_module(name)


class ToolMethods:
    """Builders of model-facing tools over this agent; see `gooddata_a2a_client.adapters`."""

    def openai_tool(
        self: AskTarget,
        *,
        flavor: Literal["chat", "responses"] = "chat",
        spec: ToolSpec | None = None,
        allow_writes: bool = False,
    ) -> OpenAITool:
        """Return this agent as an OpenAI function tool: `definition` and `dispatch()`; needs no extra.

        Args:
            flavor: `chat` for Chat Completions, `responses` for the Responses API.
            spec: The tool's name, description and schema; the default `ask_analytics` when None.
            allow_writes: Let a model carry out changes GoodData proposes, such as creating an alert.

        Raises:
            ConfigError: This agent's `WritePolicy` lets proposed changes through unchecked and
                `allow_writes` is not set.
        """
        build: Callable[..., OpenAITool] = load_adapter("openai_tools").build_openai_tool
        return build(self, flavor=flavor, spec=spec, allow_writes=allow_writes)

    def anthropic_tool(self: AskTarget, *, spec: ToolSpec | None = None, allow_writes: bool = False) -> AnthropicTool:
        """Return this agent as an Anthropic Messages API tool: `definition` and `dispatch()`; needs no extra.

        Args:
            spec: The tool's name, description and schema; the default `ask_analytics` when None.
            allow_writes: Let a model carry out changes GoodData proposes, such as creating an alert.

        Raises:
            ConfigError: This agent's `WritePolicy` lets proposed changes through unchecked and
                `allow_writes` is not set.
        """
        build: Callable[..., AnthropicTool] = load_adapter("anthropic_tools").build_anthropic_tool
        return build(self, spec=spec, allow_writes=allow_writes)

    def as_langchain_tool(
        self: AskTarget,
        *,
        user_from: ConfigReader | None = None,
        thread_from: ConfigReader | None = None,
        spec: ToolSpec | None = None,
        allow_writes: bool = False,
    ) -> StructuredTool:
        """Return this agent as a LangChain tool; needs the `langchain` extra.

        The end user and thread come from the run's `RunnableConfig`, by default
        `configurable["user"]` and `configurable["thread_id"]`, never from the model's arguments.
        The model reads the answer's text; the `ToolMessage` artifact holds `ToolOutput.to_json()`.

        Args:
            user_from: Reads the end user from the run's config; `configurable["user"]` when None.
            thread_from: Reads the thread from the run's config; `configurable["thread_id"]` when None.
            spec: The tool's name, description and schema; the default `ask_analytics` when None.
            allow_writes: Let a model carry out changes GoodData proposes, such as creating an alert.

        Raises:
            ConfigError: The `langchain` extra is not installed, or this agent's `WritePolicy` lets
                proposed changes through unchecked and `allow_writes` is not set.
        """
        module = load_adapter("langchain", extra="langchain")
        build: Callable[..., StructuredTool] = module.build_langchain_tool
        return build(
            self,
            user_from=user_from or module.default_user,
            thread_from=thread_from or module.default_thread,
            spec=spec,
            allow_writes=allow_writes,
        )

    def as_langgraph_node(
        self: AskTarget,
        *,
        user_from: ConfigReader | None = None,
        thread_from: ConfigReader | None = None,
        question_key: str = "question",
        workspace: str | None = None,
        allow_writes: bool = False,
    ) -> Node:
        """Return a LangGraph node that asks `state[question_key]`; needs the `langgraph` extra.

        The node returns `GoodDataGraphState` updates (text, charts, the question GoodData asked
        back, and copies of the conversations, put back after a restart); see
        `gooddata_a2a_client.adapters.langgraph`.

        Args:
            user_from: Reads the end user from the node's config; `configurable["user"]` when None.
            thread_from: Reads the thread from the node's config; `configurable["thread_id"]` when None.
            question_key: The state key holding the question.
            workspace: The workspace to ask; the agent's own when None. Not for a federated agent.
            allow_writes: Let the graph carry out changes GoodData proposes, such as creating an alert.

        Raises:
            ConfigError: The `langgraph` extra is not installed, or this agent's `WritePolicy` lets
                proposed changes through unchecked and `allow_writes` is not set.
        """
        module = load_adapter("langgraph", extra="langgraph")
        build: Callable[..., Node] = module.build_langgraph_node
        return build(
            self,
            user_from=user_from or module.default_user,
            thread_from=thread_from or module.default_thread,
            question_key=question_key,
            workspace=workspace,
            allow_writes=allow_writes,
        )

    def as_mcp_server(
        self: AskTarget,
        *,
        identity_from: IdentityFrom,
        thread_from: ThreadFrom | None = None,
        spec: ToolSpec | None = None,
        allow_writes: bool = False,
        **options: Any,
    ) -> Any:
        """Return an MCP server (`mcp.server.mcpserver.MCPServer`) with `ask_analytics` and `list_workspaces`.

        Needs the `mcp` extra. Mount `server.streamable_http_app()` in your ASGI app behind your
        MCP auth. The user comes from `identity_from(ctx)`, reading the verified request context
        (for example `adapters.mcp_server.verified_subject`), never from tool arguments; a call
        with any undeclared argument is refused before anything is sent. Follow-ups continue within
        one MCP session the transport created; on the sessionless protocol and on stdio each
        question stands alone unless `thread_from` reads a conversation id from the request.

        Args:
            identity_from: Returns the end user from the request context, sync or async.
            thread_from: Returns the thread from the request context; `session_thread` when None.
            spec: The ask tool's name, description and schema; the default takes only the question
                and tells the model to make each question stand on its own (`ASK_DESCRIPTION`).
                `tool_spec(workspace_arg=True)` lets the model name a workspace for a single agent.
            allow_writes: Let a model carry out changes GoodData proposes, such as creating an alert.
            options: `directory`, `name`, `progress_interval_s`, `token_verifier` and `auth`; see
                `adapters.mcp_server.build_mcp_server`.

        Raises:
            ConfigError: The `mcp` extra is not installed, this agent's `WritePolicy` lets
                proposed changes through unchecked and `allow_writes` is not set, or `spec` lets
                the model name a workspace for a `FederatedAgent`.
        """
        module = load_adapter("mcp_server", extra="mcp")
        if thread_from is not None:
            options["thread_from"] = thread_from
        return module.build_mcp_server(
            self, identity_from=identity_from, spec=spec, allow_writes=allow_writes, **options
        )

    async def serve_mcp(
        self: AskTarget,
        *,
        transport: Literal["streamable-http", "stdio"] = "streamable-http",
        identity_from: IdentityFrom | None = None,
        user: str | None = None,
        host: str = "127.0.0.1",
        port: int = 8000,
        path: str = "/mcp",
        **options: Any,
    ) -> None:
        """Run the MCP server until cancelled; needs the `mcp` extra.

        Streamable HTTP serves many users and needs `identity_from`. stdio has no verified caller:
        it runs only with a fixed `user=`, for single-user local use. For anything beyond one
        process, mount `as_mcp_server().streamable_http_app()` in your own ASGI app instead.

        Args:
            transport: `streamable-http` or `stdio`.
            identity_from: Returns the end user from the request context; HTTP only.
            user: The one user a stdio server asks as.
            host: The HTTP host to bind.
            port: The HTTP port.
            path: The HTTP path of the MCP endpoint.
            options: Further `as_mcp_server()` arguments.

        Raises:
            ConfigError: The `mcp` extra is not installed, the identity arguments do not fit the
                transport, or the write policy is unguarded and `allow_writes` is not set.
        """
        module = load_adapter("mcp_server", extra="mcp")
        await module.serve_mcp(
            self,
            transport=transport,
            identity_from=identity_from,
            user=user,
            host=host,
            port=port,
            path=path,
            **options,
        )
