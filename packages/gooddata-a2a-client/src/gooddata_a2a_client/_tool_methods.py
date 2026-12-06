# (C) 2026 GoodData Corporation
"""The `*_tool()` methods of `GoodDataAgent` and `FederatedAgent`.

Each method imports its adapter only when called, so importing the package never imports a
framework, and an adapter whose extra is not installed fails with a `ConfigError` naming the extra.
Nothing here imports the `adapters` package at import time: it imports `federation`, which imports
the agent this mixin is part of.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from types import ModuleType
from typing import TYPE_CHECKING, Literal

from gooddata_a2a_client.errors import ConfigError

if TYPE_CHECKING:
    from langchain_core.tools import StructuredTool

    from gooddata_a2a_client.adapters._core import AskTarget, ToolSpec
    from gooddata_a2a_client.adapters.anthropic_tools import AnthropicTool
    from gooddata_a2a_client.adapters.langchain import ConfigReader
    from gooddata_a2a_client.adapters.langgraph import Node
    from gooddata_a2a_client.adapters.openai_tools import OpenAITool

_PACKAGE = "gooddata_a2a_client"


@contextmanager
def requires_extra(extra: str) -> Generator[None]:
    """Turn a missing third-party module, imported inside the block, into a `ConfigError` naming `extra`.

    A missing module of this package itself is a bug, not a missing extra, and is raised as it is.

    Raises:
        ConfigError: A third-party module imported in the block is not installed.
    """
    try:
        yield
    except ModuleNotFoundError as error:
        if error.name is None or error.name == _PACKAGE or error.name.startswith(f"{_PACKAGE}."):
            raise
        raise ConfigError(
            detail=f"This adapter needs {error.name}: pip install 'gooddata-a2a-client[{extra}]'."
        ) from None


def load_adapter(module: str, *, extra: str | None = None) -> ModuleType:
    """Import `gooddata_a2a_client.adapters.<module>` when an adapter is built, not when the package is.

    Args:
        module: The adapter module, such as `openai_tools`.
        extra: The extra that installs the adapter's framework; None when it needs none.

    Raises:
        ConfigError: The adapter's framework is not installed.
    """
    with requires_extra(extra or module):
        return importlib.import_module(f"{_PACKAGE}.adapters.{module}")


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
        back, and a mirror of the conversation, put back after a restart); see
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
        build: Callable[..., Node] = module.gooddata_node
        return build(
            self,
            user_from=user_from or module.default_user,
            thread_from=thread_from or module.default_thread,
            question_key=question_key,
            workspace=workspace,
            allow_writes=allow_writes,
        )
