# (C) 2026 GoodData Corporation
"""`GoodDataAgentSync`: the same agent for code without an event loop, such as scripts and notebooks."""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import threading
from collections.abc import Coroutine, Iterator, Mapping
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar

import httpx

from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.discovery import ResolvedAgent
from gooddata_a2a_client.identity import AuthProvider
from gooddata_a2a_client.readers import Reader
from gooddata_a2a_client.store import DEFAULT_TTL_S, ConversationStore
from gooddata_a2a_client.turn import TurnEvent

T = TypeVar("T")
_DONE = object()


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
    ) -> None:
        """Create the agent and start its worker thread; the arguments are those of `GoodDataAgent`.

        Raises:
            ConfigError: The configuration has no usable credential.
        """
        self._agent = GoodDataAgent(config, auth=auth, store=store, http=http, conversation_ttl_s=conversation_ttl_s)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="gooddata-a2a-client", daemon=True)
        self._thread.start()
        self._closed = False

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
        self._check_open()
        events: queue.Queue[Any] = queue.Queue()

        async def pump() -> None:
            try:
                async for event in self._agent.stream(
                    question, user=user, thread=thread, workspace=workspace, agent=agent, safe=safe, keep_raw=keep_raw
                ):
                    events.put(event)
            except asyncio.CancelledError:
                events.put(_closed_error())
                raise
            except Exception as error:
                events.put(error)
            else:
                events.put(_DONE)

        future = asyncio.run_coroutine_threadsafe(pump(), self._loop)
        try:
            while True:
                item = events.get()
                if item is _DONE:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            if not future.done():
                future.cancel()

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
        if self._closed:
            return
        self._closed = True
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop).result()
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()
            self._loop.close()

    def __enter__(self) -> GoodDataAgentSync:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    async def _shutdown(self) -> None:
        # Cancel what other threads still wait on, so their calls end instead of hanging.
        running = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        await self._agent.aclose()

    def _run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        if self._closed:
            coroutine.close()
            self._check_open()
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result()
        except concurrent.futures.CancelledError:
            raise _closed_error() from None

    def _check_open(self) -> None:
        if self._closed:
            raise _closed_error()


def _closed_error() -> RuntimeError:
    return RuntimeError("This GoodDataAgentSync is closed.")
