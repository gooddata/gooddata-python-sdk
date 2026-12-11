# (C) 2026 GoodData Corporation
"""`GoodDataAgent`: ask GoodData's AI agent a question as one of your users."""

from __future__ import annotations

import asyncio
import hashlib
import time
import weakref
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, aclosing
from pathlib import Path
from types import TracebackType
from typing import Any

import httpx

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client._relay import relay
from gooddata_a2a_client._tool_methods import ToolMethods
from gooddata_a2a_client.answer import Answer, ErrorInfo, WriteIntent
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.discovery import Discovery, ResolvedAgent, endpoint_url
from gooddata_a2a_client.enrich import TitleResolver
from gooddata_a2a_client.errors import ClarificationLimit, ConfigError, GoodDataAgentError, WriteRefused
from gooddata_a2a_client.identity import AuthProvider, Credential, IdentityContext
from gooddata_a2a_client.observability.base import NO_INSTRUMENTATION, AttributeValue, Instrumentation
from gooddata_a2a_client.policies.clarification import ClarificationPolicy
from gooddata_a2a_client.policies.hooks import HookContext, Hooks
from gooddata_a2a_client.policies.write import WritePolicy, detect_write_intent
from gooddata_a2a_client.readers import Reader, default_registry
from gooddata_a2a_client.rest import EntityClient
from gooddata_a2a_client.store import DEFAULT_TTL_S, ConversationState, ConversationStore, InMemoryStore
from gooddata_a2a_client.store import conversation_key as make_key
from gooddata_a2a_client.transport import A2ATransport
from gooddata_a2a_client.turn import Final, TurnEvent, TurnRunner

_logger = get_logger(__name__)

_CONNECT_TIMEOUT_S = 30.0


class GoodDataAgent(ToolMethods):
    """Ask GoodData's AI agent questions on behalf of your users, over A2A.

    One instance serves every user: the credential is made per call from the `user` you pass, and
    one HTTP connection pool is shared. Use it as an async context manager, or call `aclose()`.

    Example:
        ```python
        async with GoodDataAgent.from_env() as agent:
            answer = await agent.ask("Top 5 products by net sales", user="jane@example.com", thread="t-1")
            print(answer.text)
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
        """Create the agent.

        Args:
            config: Host, default workspace and agent, protocol, deadlines and retries.
            auth: How each call gets its credential; `config.auth_provider()` when None.
            store: Where conversations are remembered; an `InMemoryStore` when None.
            http: The HTTP client to use; one is created, and closed by `aclose()`, when None.
            conversation_ttl_s: How long a thread's conversation is remembered after its last turn.
            instrumentation: Receives spans and measurements of each turn, such as
                `OtelInstrumentation()`; nothing is recorded when None.
            clarification: Limits how many times in a row the agent may ask back, and may answer
                for the user; no limit when None.
            hooks: Your checks before each question is sent and on each final answer.
            write: Checks a follow-up to a change the agent proposed, such as creating an alert,
                before it is sent; any follow-up is sent when None.

        Raises:
            ConfigError: The configuration has no usable credential.
        """
        self.config = config
        self._auth = auth or config.auth_provider()
        self._store: ConversationStore = store if store is not None else InMemoryStore()
        self._owns_http = http is None
        # The read timeout is only a backstop: TurnRunner enforces the turn's deadlines itself.
        read_s = max(config.deadlines.first_event_s, config.deadlines.idle_s)
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(_CONNECT_TIMEOUT_S, read=read_s))
        self._ttl_s = conversation_ttl_s
        self._registry = default_registry.copy()
        self._instrumentation = instrumentation or NO_INSTRUMENTATION
        self._clarification = clarification
        self._hooks = hooks
        self._write = write
        self._thread_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._discovery = Discovery(self._http)
        self._entities = EntityClient(self._http, config.host, self._auth)
        self._runner = TurnRunner(
            A2ATransport(self._http, retry=config.retry),
            titles=TitleResolver(self._http, config.host),
            deadlines=config.deadlines,
            registry=self._registry,
            instrumentation=self._instrumentation,
        )

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        auth: AuthProvider | None = None,
        store: ConversationStore | None = None,
        http: httpx.AsyncClient | None = None,
        write: WritePolicy | None = None,
        **overrides: Any,
    ) -> GoodDataAgent:
        """Create the agent from `GOODDATA_*` environment variables; see `AgentConfig.from_env()`.

        `auth`, `store`, `http` and `write` go to the agent, as in `GoodDataAgent()`; `write` is
        what the tool builders check. Every other keyword overrides an `AgentConfig` field.
        """
        return cls(AgentConfig.from_env(environ, **overrides), auth=auth, store=store, http=http, write=write)

    @classmethod
    def create_from_profile(
        cls,
        profile: str = "default",
        profiles_path: str | Path | None = None,
        *,
        auth: AuthProvider | None = None,
        store: ConversationStore | None = None,
        http: httpx.AsyncClient | None = None,
        write: WritePolicy | None = None,
        **overrides: Any,
    ) -> GoodDataAgent:
        """Create the agent from a GoodData SDK profile; see `AgentConfig.create_from_profile()`.

        `auth`, `store`, `http` and `write` go to the agent, as in `GoodDataAgent()`; every other
        keyword overrides an `AgentConfig` field.
        """
        return cls(
            AgentConfig.create_from_profile(profile, profiles_path, **overrides),
            auth=auth,
            store=store,
            http=http,
            write=write,
        )

    async def ask(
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
        """Ask one question and return GoodData's answer.

        Args:
            question: The end user's question.
            user: Who asks: an email or a GoodData user id, as your `UserResolver` understands it.
                Not needed with a static token.
            thread: Your chat thread or session id. Questions on the same thread continue one
                GoodData conversation; None asks without one.
            workspace: The workspace; `config.workspace` when None.
            agent: The agent id; `config.agent` when None.
            safe: Return an answer with state `failed` and `error` set instead of raising.
            keep_raw: Put the folded A2A task in `Answer.raw`.

        Returns:
            The answer.

        Raises:
            GoodDataAgentError: Any of its subclasses, unless `safe` is set.
        """
        events = self.stream(
            question, user=user, thread=thread, workspace=workspace, agent=agent, safe=safe, keep_raw=keep_raw
        )
        final: Answer | None = None
        async with aclosing(events):
            async for event in events:
                if isinstance(event, Final):
                    final = event.answer
        if final is None:
            raise AssertionError("A turn always ends with a Final event.")
        return final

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
    ) -> AsyncGenerator[TurnEvent]:
        """Ask one question and yield progress while the agent works, then the answer.

        Takes the same arguments as `ask()`.

        Yields:
            `Progress`, `StateChange` and `ArtifactUpdate` events, then exactly one `Final`.

        Raises:
            GoodDataAgentError: Any of its subclasses, unless `safe` is set; with `safe`, the
                failure arrives as a `Final` whose answer has state `failed`.
        """
        # The turn runs in a task of its own, so its spans never stay open in your task when
        # you stop reading early.
        return relay(
            self._stream(
                question, user=user, thread=thread, workspace=workspace, agent=agent, safe=safe, keep_raw=keep_raw
            ),
            name="gooddata-a2a-turn",
        )

    async def _stream(
        self,
        question: str,
        *,
        user: str | None,
        thread: str | None,
        workspace: str | None,
        agent: str | None,
        safe: bool,
        keep_raw: bool,
    ) -> AsyncGenerator[TurnEvent]:
        agent_id = agent if agent is not None else self.config.agent
        instrumentation = self._instrumentation
        attributes: dict[str, AttributeValue] = {"gooddata.workspace": workspace or self.config.workspace or ""}
        if agent_id:
            attributes["gooddata.agent"] = agent_id
        if instrumentation.record_prompts:
            attributes["gooddata.prompt"] = question
        failure: GoodDataAgentError | None = None
        context: HookContext | None = None
        with instrumentation.span("gooddata.a2a.turn", attributes) as span:
            try:
                workspace_id = self._workspace(workspace)
                context = HookContext(workspace=workspace_id, agent=agent_id, user=user, thread=thread)
                if self._hooks is not None:
                    question = await self._hooks.prepare(question, context)
                with instrumentation.span("auth"):
                    credential = await self._credential(user)
                user_key = _user_key(credential, user)
                if user_key:
                    span.set_attribute("gooddata.user.hash", user_hash(user_key))
                with instrumentation.span("resolve"):
                    resolved = await self._discovery.resolve(
                        endpoint_url(self.config.host, workspace_id, agent_id), credential, self.config.protocol
                    )
                span.set_attribute("a2a.protocol_version", resolved.protocol_version)
                key = (
                    make_key(thread=thread, workspace=workspace_id, agent=agent_id, user_id=user_key)
                    if thread
                    else None
                )
                # One turn at a time per conversation in this process: a follow-up sent while
                # the turn before it runs would miss that turn's proposal and its write check.
                async with AsyncExitStack() as held:
                    if key:
                        await held.enter_async_context(self._thread_lock(key))
                    state = await self._store.get(key) if key else None
                    context_id = state.context_id if state else None
                    rounds = state.input_rounds if state else 0
                    pending = state.pending_write if state else None
                    while True:
                        if pending is not None and not await self._check_write(question, pending):
                            # The proposal stays behind in the old conversation, out of reach.
                            context_id = None
                            rounds = 0
                        final: Answer | None = None
                        try:
                            async for event in self._runner.run(
                                resolved,
                                question=question,
                                credential=credential,
                                workspace=workspace_id,
                                context_id=context_id,
                                agent_id=agent_id,
                                auth=self._auth.describe(),
                                keep_raw=keep_raw,
                                span=span,
                            ):
                                if isinstance(event, Final):
                                    final = event.answer
                                else:
                                    yield event
                        except GoodDataAgentError as error:
                            if key and error.answer is not None:
                                # A proposal that arrived before the failure still waits on that conversation.
                                proposed = detect_write_intent(error.answer) if self._write is not None else None
                                await self._remember(key, error.answer, resolved, rounds=0, pending_write=proposed)
                            raise
                        if final is None:
                            raise AssertionError("A turn always ends with a Final event.")
                        rounds = rounds + 1 if final.needs_input else 0
                        context_id = final.context_id or context_id
                        pending = detect_write_intent(final) if self._write is not None else None
                        if key:
                            await self._remember(key, final, resolved, rounds=rounds, pending_write=pending)
                        # Never answer a proposal for the user: the reply could carry the change out.
                        reply = await self._clarify(final, rounds, key, auto_answer=pending is None)
                        if reply is None:
                            break
                        question = reply
                if self._hooks is not None:
                    final = await self._hooks.receive(final, context)
                yield Final(answer=final)
            except GoodDataAgentError as error:
                span.record_error(error)
                if not safe:
                    raise
                failure = error
        if failure is not None:
            # The turn has logged its ids; the detail holds GoodData's response and stays on the answer's error.
            _logger.warning("Turn failed (%s)", type(failure).__name__)
            failed = failed_answer(failure)
            if self._hooks is not None and context is not None:
                # A failed answer can carry a partial chart and GoodData's own text: check it too.
                failed = await self._hooks.receive(failed, context)
            yield Final(answer=failed)

    def _thread_lock(self, key: str) -> asyncio.Lock:
        """Return the lock of one conversation; it lives only while a turn holds or awaits it."""
        lock = self._thread_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._thread_locks[key] = lock
        return lock

    async def forget(
        self, thread: str, *, user: str | None = None, workspace: str | None = None, agent: str | None = None
    ) -> None:
        """Forget the conversation of `thread`, so its next question starts a new one.

        Args:
            thread: Your chat thread or session id.
            user: Who asked on the thread, as passed to `ask()`.
            workspace: The workspace; `config.workspace` when None.
            agent: The agent id; `config.agent` when None.
        """
        await self._store.delete(await self._thread_key(thread, user=user, workspace=workspace, agent=agent))

    async def _saved(self, key: str) -> ConversationState | None:
        """Return the conversation the store keeps under `key` (from `_thread_key()`), or None."""
        return await self._store.get(key)

    def _fresh(self, state: ConversationState) -> bool:
        """Whether `state` was saved within this agent's conversation TTL."""
        return state.updated_at + self._ttl_s > time.time()

    async def _restore(self, key: str, state: ConversationState) -> bool:
        """Put back a conversation kept outside the store, such as in a LangGraph checkpoint.

        Only into an empty key, and only a state saved within the conversation TTL. Best-effort:
        the store has no conditional write, so a turn that saves under the same key between the
        read and the write is overwritten.

        Returns:
            Whether the state was put back.
        """
        if not self._fresh(state) or await self._store.get(key) is not None:
            return False
        await self._store.set(key, state, self._ttl_s)
        return True

    async def _thread_key(self, thread: str, *, user: str | None, workspace: str | None, agent: str | None) -> str:
        agent_id = agent if agent is not None else self.config.agent
        return make_key(
            thread=thread,
            workspace=self._workspace(workspace),
            agent=agent_id,
            user_id=await self.conversation_user(user),
        )

    async def card(
        self, *, user: str | None = None, workspace: str | None = None, agent: str | None = None
    ) -> ResolvedAgent:
        """Fetch the agent card and return the agent with the protocol version that will be used.

        Args:
            user: Whose credential fetches the card.
            workspace: The workspace; `config.workspace` when None.
            agent: The agent id; `config.agent` when None.

        Returns:
            The resolved agent: endpoint, card, protocol version, and whether the card fell back.
        """
        credential = await self._credential(user)
        agent_id = agent if agent is not None else self.config.agent
        endpoint = endpoint_url(self.config.host, self._workspace(workspace), agent_id)
        return await self._discovery.resolve(endpoint, credential, self.config.protocol)

    @property
    def store(self) -> ConversationStore:
        """Where this agent remembers conversations."""
        return self._store

    @property
    def instrumentation(self) -> Instrumentation:
        """Where this agent reports spans and measurements."""
        return self._instrumentation

    @property
    def write_policy(self) -> WritePolicy | None:
        """What checks a follow-up to a change the agent proposed; None lets any follow-up through."""
        return self._write

    async def conversation_user(self, user: str | None) -> str | None:
        """Return the user part of `user`'s conversation keys.

        The GoodData user id when per-user identity knows it; with a static token, `user` itself.
        Federation keys its own state the same way, so two users on one thread never share it.
        """
        return _user_key(await self._credential(user), user)

    def register_reader(self, name: str, reader: Reader) -> None:
        """Read artifacts called `name` with `reader` in this agent's answers; see `register_reader()`."""
        self._registry.register(name, reader)

    async def aclose(self) -> None:
        """Close the HTTP client, if the agent created it."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> GoodDataAgent:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    def _workspace(self, workspace: str | None) -> str:
        workspace_id = workspace or self.config.workspace
        if not workspace_id:
            raise ConfigError(detail="No workspace: pass workspace= or set GOODDATA_WORKSPACE.")
        return workspace_id

    async def _credential(self, user: str | None) -> Credential:
        return await self._auth.credential_for(user, IdentityContext(http=self._http, host=self.config.host))

    async def _remember(
        self,
        key: str,
        answer: Answer,
        resolved: ResolvedAgent,
        *,
        rounds: int,
        pending_write: WriteIntent | None = None,
    ) -> None:
        if not answer.context_id:
            return
        state = ConversationState(
            context_id=answer.context_id,
            protocol_version=resolved.protocol_version,
            updated_at=time.time(),
            input_rounds=rounds,
            pending_write=pending_write,
        )
        await self._store.set(key, state, self._ttl_s)

    async def _check_write(self, question: str, pending: WriteIntent) -> bool:
        """Return whether `question` may go on the conversation that holds the proposal `pending`.

        When the policy does not allow the change, a follow-up that plainly asks to go ahead raises
        `WriteRefused` before anything is sent; any other is to start a new conversation.
        """
        policy = self._write
        if policy is None or await policy.allows(pending):
            return True
        attributes: dict[str, AttributeValue] = {"gooddata.write.kind": pending.kind}
        if policy.is_execution(question, pending):
            self._instrumentation.add("gooddata.a2a.write.refused", 1, attributes)
            raise WriteRefused(detail=f"Refused to carry out the proposed {pending.kind} change ({pending.artifact}).")
        self._instrumentation.add("gooddata.a2a.write.new_conversations", 1, attributes)
        return False

    async def _clarify(self, answer: Answer, rounds: int, key: str | None, *, auto_answer: bool = True) -> str | None:
        """Return the reply to send for the user, or None to end the turn; raise at the round limit."""
        policy = self._clarification
        if policy is None or not answer.needs_input:
            return None
        if rounds > policy.max_rounds:
            if key:
                await self._store.delete(key)
            self._instrumentation.add("gooddata.a2a.clarification.limits")
            error = ClarificationLimit(detail=f"The agent asked back {rounds} times in a row.")
            error.answer = answer
            raise error
        if not auto_answer:
            return None
        reply = await policy.reply(answer)
        if reply is not None:
            self._instrumentation.add("gooddata.a2a.clarification.rounds")
        return reply


def failed_answer(error: GoodDataAgentError) -> Answer:
    """Return the answer that stands in for `error` when a turn runs with `safe=True`.

    What arrived before the failure, such as a chart, is kept; the text is the error's
    `user_message` unless GoodData explained the failure itself.
    """
    info = ErrorInfo(code=type(error).__name__, user_message=error.user_message)
    partial = error.answer
    if partial is None:
        return Answer(text=error.user_message, raw_text=error.user_message, state="failed", error=info)
    text = partial.text if partial.state == "failed" and partial.text else error.user_message
    return partial.model_copy(update={"text": text, "state": "failed", "error": info})


def user_hash(user_key: str) -> str:
    """Return the first 16 hex digits of the SHA-256 of `user_key`: enough to group a user's spans, not to name them."""
    return hashlib.sha256(user_key.encode()).hexdigest()[:16]


def _user_key(credential: Credential, user: str | None) -> str | None:
    # The GoodData user id when per-user identity knows it; with a static token, the caller's own
    # user name, so two chat users on one thread still keep separate conversations.
    return credential.user_id or user
