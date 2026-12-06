# (C) 2026 GoodData Corporation
"""`GoodDataAgentSync`: the same agent for code without an event loop, such as scripts and notebooks."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar

import httpx

from gooddata_a2a_client._loop import LoopThread
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.discovery import ResolvedAgent
from gooddata_a2a_client.identity import AuthProvider
from gooddata_a2a_client.observability.base import Instrumentation
from gooddata_a2a_client.policies.clarification import ClarificationPolicy
from gooddata_a2a_client.policies.hooks import Hooks
from gooddata_a2a_client.readers import Reader
from gooddata_a2a_client.store import DEFAULT_TTL_S, ConversationStore
from gooddata_a2a_client.turn import TurnEvent

T = TypeVar("T")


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
