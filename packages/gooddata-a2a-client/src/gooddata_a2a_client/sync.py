# (C) 2026 GoodData Corporation
"""Blocking facades for code without an event loop, such as scripts and notebooks."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar

import httpx

from gooddata_a2a_client._loop import LoopThread
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.discovery import AgentInfo, ResolvedAgent, WorkspaceDirectory, WorkspaceProfile
from gooddata_a2a_client.federation import FederatedAgent, FederatedAnswer, FederatedEvent, WorkspaceSet
from gooddata_a2a_client.identity import AuthProvider
from gooddata_a2a_client.observability.base import Instrumentation
from gooddata_a2a_client.policies.clarification import ClarificationPolicy
from gooddata_a2a_client.policies.hooks import Hooks
from gooddata_a2a_client.policies.write import WritePolicy
from gooddata_a2a_client.readers import Reader
from gooddata_a2a_client.store import DEFAULT_TTL_S, ConversationStore
from gooddata_a2a_client.turn import TurnEvent

if TYPE_CHECKING:
    from pydantic import JsonValue

    from gooddata_a2a_client.adapters import ToolOutput, ToolSpec
    from gooddata_a2a_client.adapters.anthropic_tools import AnthropicTool
    from gooddata_a2a_client.adapters.openai_tools import Flavor, OpenAITool

T = TypeVar("T")


class OpenAIToolSync:
    """Blocking version of `OpenAITool`, running on a sync agent's loop."""

    def __init__(self, tool: OpenAITool, runner: Callable[[Coroutine[Any, Any, Any]], Any]) -> None:
        self._tool = tool
        self._runner = runner

    @property
    def definition(self) -> dict[str, JsonValue]:
        """The tool definition for the request's `tools` list."""
        return self._tool.definition

    def run(self, call: object, *, user: str | None, thread: str | None = None) -> ToolOutput:
        """Run a tool call and return the full output; see `OpenAITool.run()`."""
        return self._runner(self._tool.run(call, user=user, thread=thread))

    def dispatch(self, call: object, *, user: str | None, thread: str | None = None) -> str:
        """Run a tool call and return the tool message content; see `OpenAITool.dispatch()`."""
        return self._runner(self._tool.dispatch(call, user=user, thread=thread))

    def __repr__(self) -> str:
        return f"OpenAIToolSync(name={self._tool.spec.name!r})"


class AnthropicToolSync:
    """Blocking version of `AnthropicTool`, running on a sync agent's loop."""

    def __init__(self, tool: AnthropicTool, runner: Callable[[Coroutine[Any, Any, Any]], Any]) -> None:
        self._tool = tool
        self._runner = runner

    @property
    def definition(self) -> dict[str, JsonValue]:
        """The tool definition for the request's `tools` list."""
        return self._tool.definition

    def run(self, tool_use: object, *, user: str | None, thread: str | None = None) -> ToolOutput:
        """Run a `tool_use` block and return the full output; see `AnthropicTool.run()`."""
        return self._runner(self._tool.run(tool_use, user=user, thread=thread))

    def dispatch(self, tool_use: object, *, user: str | None, thread: str | None = None) -> dict[str, JsonValue]:
        """Run a `tool_use` block and return the `tool_result` block; see `AnthropicTool.dispatch()`."""
        return self._runner(self._tool.dispatch(tool_use, user=user, thread=thread))

    def __repr__(self) -> str:
        return f"AnthropicToolSync(name={self._tool.spec.name!r})"


class GoodDataAgentSync:
    """Blocking version of `GoodDataAgent`.

    The async agent runs on a private event loop in a worker thread, so the methods block the
    caller and need no event loop. They also work where a loop already runs, such as Jupyter,
    though there `await` on `GoodDataAgent` is the better fit. Call `close()`, or use `with`.

    Example:
        ```python
        with GoodDataAgentSync.from_env() as agent:
            print(agent.ask("Top 5 products by net sales").text)
        ```
    """

    def __init__(
        self,
        config: AgentConfig,
        *,
        auth: AuthProvider | None = None,
        store: ConversationStore | None = None,
        http: httpx.AsyncClient | None = None,
        conversation_ttl_s: int = DEFAULT_TTL_S,
        instrumentation: Instrumentation | None = None,
        clarification: ClarificationPolicy | None = None,
        hooks: Hooks | None = None,
        write: WritePolicy | None = None,
    ) -> None:
        """Create the agent and start its worker thread; the arguments are those of `GoodDataAgent`.

        Raises:
            ConfigError: The configuration has no usable credential.
        """
        self._agent = GoodDataAgent(
            config,
            auth=auth,
            store=store,
            http=http,
            conversation_ttl_s=conversation_ttl_s,
            instrumentation=instrumentation,
            clarification=clarification,
            hooks=hooks,
            write=write,
        )
        self._loop = LoopThread("GoodDataAgentSync")

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        auth: AuthProvider | None = None,
        store: ConversationStore | None = None,
        http: httpx.AsyncClient | None = None,
        **overrides: Any,
    ) -> GoodDataAgentSync:
        """Create the agent from `GOODDATA_*` environment variables; see `AgentConfig.from_env()`."""
        return cls(AgentConfig.from_env(environ, **overrides), auth=auth, store=store, http=http)

    @classmethod
    def create_from_profile(
        cls,
        profile: str = "default",
        profiles_path: str | Path | None = None,
        *,
        auth: AuthProvider | None = None,
        store: ConversationStore | None = None,
        http: httpx.AsyncClient | None = None,
        **overrides: Any,
    ) -> GoodDataAgentSync:
        """Create the agent from a GoodData SDK profile; see `AgentConfig.create_from_profile()`."""
        return cls(
            AgentConfig.create_from_profile(profile, profiles_path, **overrides), auth=auth, store=store, http=http
        )

    @property
    def config(self) -> AgentConfig:
        """The agent's configuration."""
        return self._agent.config

    @property
    def write_policy(self) -> WritePolicy | None:
        """What checks a follow-up to a proposed change; see `GoodDataAgent.write_policy`."""
        return self._agent.write_policy

    def openai_tool(
        self, *, flavor: Flavor = "chat", spec: ToolSpec | None = None, allow_writes: bool = False
    ) -> OpenAIToolSync:
        """Return this agent as an OpenAI function tool with a blocking `dispatch()`; see `GoodDataAgent.openai_tool()`."""
        return OpenAIToolSync(self._agent.openai_tool(flavor=flavor, spec=spec, allow_writes=allow_writes), self._run)

    def anthropic_tool(self, *, spec: ToolSpec | None = None, allow_writes: bool = False) -> AnthropicToolSync:
        """Return this agent as an Anthropic tool with a blocking `dispatch()`; see `GoodDataAgent.anthropic_tool()`."""
        return AnthropicToolSync(self._agent.anthropic_tool(spec=spec, allow_writes=allow_writes), self._run)

    def ask(
        self,
        question: str,
        *,
        user: str | None = None,
        thread: str | None = None,
        workspace: str | None = None,
        agent: str | None = None,
        safe: bool = False,
        keep_raw: bool = False,
    ) -> Answer:
        """Ask one question and wait for the answer; see `GoodDataAgent.ask()`."""
        return self._run(
            self._agent.ask(
                question, user=user, thread=thread, workspace=workspace, agent=agent, safe=safe, keep_raw=keep_raw
            )
        )

    def stream(
        self,
        question: str,
        *,
        user: str | None = None,
        thread: str | None = None,
        workspace: str | None = None,
        agent: str | None = None,
        safe: bool = False,
        keep_raw: bool = False,
    ) -> Iterator[TurnEvent]:
        """Ask one question and iterate over its events as they arrive; see `GoodDataAgent.stream()`.

        Leaving the loop early cancels the turn.
        """
        return self._loop.iterate(
            lambda: self._agent.stream(
                question, user=user, thread=thread, workspace=workspace, agent=agent, safe=safe, keep_raw=keep_raw
            )
        )

    def forget(
        self, thread: str, *, user: str | None = None, workspace: str | None = None, agent: str | None = None
    ) -> None:
        """Forget the conversation of `thread`; see `GoodDataAgent.forget()`."""
        self._run(self._agent.forget(thread, user=user, workspace=workspace, agent=agent))

    def card(self, *, user: str | None = None, workspace: str | None = None, agent: str | None = None) -> ResolvedAgent:
        """Fetch the agent card; see `GoodDataAgent.card()`."""
        return self._run(self._agent.card(user=user, workspace=workspace, agent=agent))

    def register_reader(self, name: str, reader: Reader) -> None:
        """Read artifacts called `name` with `reader`; see `GoodDataAgent.register_reader()`."""
        self._agent.register_reader(name, reader)

    def close(self) -> None:
        """Close the HTTP client and stop the worker thread. Calling it again does nothing.

        Calls still running in other threads are cancelled and raise `RuntimeError`.
        """
        self._loop.close(self._agent.aclose)

    def __enter__(self) -> GoodDataAgentSync:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    @property
    def agent(self) -> GoodDataAgent:
        """The async agent this facade runs; use it only through coroutines passed to `run()`."""
        return self._agent

    def run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Run `coroutine` on this facade's loop, where the agent's HTTP client lives, and return its result.

        Other blocking facades built on this agent, such as `FederatedAgentSync`, use it.

        Raises:
            RuntimeError: The facade is closed.
        """
        return self._loop.run(coroutine)

    def iterate(self, make: Callable[[], AsyncIterator[T]]) -> Iterator[T]:
        """Iterate over the async iterator `make()` builds on this facade's loop; leaving early cancels it."""
        return self._loop.iterate(make)

    def _run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        return self._loop.run(coroutine)


class FederatedAgentSync:
    """Blocking version of `FederatedAgent`, running on a `GoodDataAgentSync`'s loop.

    Closing the `GoodDataAgentSync` closes this facade too.

    Example:
        ```python
        with GoodDataAgentSync.from_env() as agent:
            federated = FederatedAgentSync(agent, WorkspaceSet.of("sales", "support"), router=router)
            print(federated.ask("Revenue and open tickets").merged_text)
        ```
    """

    def __init__(self, agent: GoodDataAgentSync, workspaces: WorkspaceSet, **options: Any) -> None:
        """Create the facade; `options` are the keyword arguments of `FederatedAgent`."""
        self._sync = agent
        self._federated = FederatedAgent(agent.agent, workspaces, **options)

    @property
    def write_policy(self) -> WritePolicy | None:
        """The write policy of the agent that runs each workspace's turn."""
        return self._federated.write_policy

    def openai_tool(
        self, *, flavor: Flavor = "chat", spec: ToolSpec | None = None, allow_writes: bool = False
    ) -> OpenAIToolSync:
        """Return this agent as an OpenAI function tool with a blocking `dispatch()`; see `GoodDataAgent.openai_tool()`."""
        return OpenAIToolSync(
            self._federated.openai_tool(flavor=flavor, spec=spec, allow_writes=allow_writes), self._sync.run
        )

    def anthropic_tool(self, *, spec: ToolSpec | None = None, allow_writes: bool = False) -> AnthropicToolSync:
        """Return this agent as an Anthropic tool with a blocking `dispatch()`; see `GoodDataAgent.anthropic_tool()`."""
        return AnthropicToolSync(self._federated.anthropic_tool(spec=spec, allow_writes=allow_writes), self._sync.run)

    def ask(self, question: str, **options: Any) -> FederatedAnswer:
        """Ask one question across the workspaces; see `FederatedAgent.ask()`."""
        return self._sync.run(self._federated.ask(question, **options))

    def stream(self, question: str, **options: Any) -> Iterator[FederatedEvent]:
        """Iterate over a federated question's events; see `FederatedAgent.stream()`. Leaving early cancels it."""
        return self._sync.iterate(lambda: self._federated.stream(question, **options))

    def forget(self, thread: str, *, user: str | None = None) -> None:
        """Forget the thread; see `FederatedAgent.forget()`."""
        self._sync.run(self._federated.forget(thread, user=user))


class WorkspaceDirectorySync:
    """Blocking version of `WorkspaceDirectory`, running on a `GoodDataAgentSync`'s loop."""

    def __init__(self, agent: GoodDataAgentSync, **options: Any) -> None:
        """Create the facade; `options` are the keyword arguments of `WorkspaceDirectory`."""
        self._sync = agent
        self._directory = WorkspaceDirectory(agent.agent, **options)

    @property
    def directory(self) -> WorkspaceDirectory:
        """The async directory, for `WorkspaceSet.from_directory()` and `children_of()`."""
        return self._directory

    def list(self, *, user: str | None = None, refresh: bool = False) -> tuple[WorkspaceProfile, ...]:
        """Return the workspaces `user` can open; see `WorkspaceDirectory.list()`."""
        return self._sync.run(self._directory.list(user=user, refresh=refresh))

    def get(self, workspace_id: str, *, user: str | None = None) -> WorkspaceProfile:
        """Return one workspace of `user`'s directory; see `WorkspaceDirectory.get()`."""
        return self._sync.run(self._directory.get(workspace_id, user=user))

    def list_agents(self, workspace_id: str, *, user: str | None = None) -> tuple[AgentInfo, ...]:
        """Return the agents `user` can use in a workspace; see `WorkspaceDirectory.list_agents()`."""
        return self._sync.run(self._directory.list_agents(workspace_id, user=user))

    def invalidate(self, user: str | None = None, *, everyone: bool = False) -> None:
        """Drop cached directories; see `WorkspaceDirectory.invalidate()`."""
        self._sync.run(self._directory.invalidate(user, everyone=everyone))
