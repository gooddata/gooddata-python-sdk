# (C) 2026 GoodData Corporation
"""`FederatedAgent`: one question across a tenant's workspaces, answered side by side."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client._http import shared_trace
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client._relay import relay
from gooddata_a2a_client._tool_methods import ToolMethods
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.errors import ConfigError, GoodDataAgentError
from gooddata_a2a_client.federation.fanout import FanOut, WorkspaceTurn
from gooddata_a2a_client.federation.models import (
    AttributedChart,
    Coverage,
    FederatedAnswer,
    FederatedEvent,
    FederatedFinal,
    RouteDecided,
    RouteDecision,
    Synthesis,
    WorkspaceAnswer,
    WorkspaceEvent,
)
from gooddata_a2a_client.federation.routing import Router
from gooddata_a2a_client.federation.synthesis import Synthesizer, TemplateSynthesizer
from gooddata_a2a_client.federation.workspaces import WorkspaceSet
from gooddata_a2a_client.policies.write import WritePolicy
from gooddata_a2a_client.store import DEFAULT_TTL_S, FederationStore, InMemoryStore, federation_key
from gooddata_a2a_client.store.federation import FederationState, PendingInput, WorkspaceRef

_logger = get_logger(__name__)

ANSWERING = "answering its question"
"""The reason of the turn that carries the user's reply to the workspace that asked back."""

CHOOSE_TEXT = "I could not tell which data this question is about. Which should I use: {choices}?"

NewTopic = Callable[[str], bool | Awaitable[bool]]
"""Return True when a question on a thread starts a new topic, so it is routed again."""


class FederatedAgent(ToolMethods):
    """Ask GoodData across several workspaces of a tenant, as one of your users.

    A router picks the workspaces, each is asked in parallel with the user's own credential, and
    the answers come back side by side with the workspace each came from. Numbers are never
    combined across workspaces. Follow-ups on a thread go to the workspaces that answered last,
    each continuing its own GoodData conversation.

    Example:
        ```python
        federated = FederatedAgent(
            agent,
            WorkspaceSet.of(
                WorkspaceRef(id="sales", title="Sales", covers="Orders, revenue, discounts"),
                WorkspaceRef(id="support", title="Support", covers="Tickets, response times"),
            ),
            router=KeywordRouter({"sales": ["revenue", "orders"], "support": ["tickets"]}),
        )
        answer = await federated.ask("Revenue and open tickets last month", user="jane@example.com", thread="t-1")
        print(answer.merged_text)
        ```
    """

    def __init__(
        self,
        agent: GoodDataAgent,
        workspaces: WorkspaceSet,
        *,
        router: Router,
        synthesizer: Synthesizer | None = None,
        max_concurrency: int = 4,
        workspace_timeout_s: float | None = None,
        total_timeout_s: float | None = None,
        state_store: FederationStore | None = None,
        state_ttl_s: int = DEFAULT_TTL_S,
        is_new_topic: NewTopic | None = None,
    ) -> None:
        """Create the federated agent.

        Args:
            agent: Runs each workspace's turn: host, credentials, conversations, policies.
            workspaces: The workspaces in scope.
            router: Chooses the workspaces of a new question.
            synthesizer: Combines the answers; `TemplateSynthesizer` (no LLM) when None.
            max_concurrency: How many workspaces are asked at once.
            workspace_timeout_s: A workspace's budget from when its turn starts.
            total_timeout_s: The whole question's budget; workspaces still waiting then are skipped.
            state_store: Where threads remember their workspaces; the agent's store when it can,
                else memory.
            state_ttl_s: How long a thread's workspaces are remembered after its last question.
            is_new_topic: Decides whether a question on a thread is routed again instead of
                following up; never when None.
        """
        self._agent = agent
        self._workspaces = workspaces
        self._router = router
        self._synthesizer = synthesizer or TemplateSynthesizer()
        self._fanout = FanOut(
            agent,
            max_concurrency=max_concurrency,
            workspace_timeout_s=workspace_timeout_s,
            total_timeout_s=total_timeout_s,
        )
        self._store = state_store or _federation_store(agent)
        self._ttl_s = state_ttl_s
        self._is_new_topic = is_new_topic

    @property
    def agent(self) -> GoodDataAgent:
        """The agent that runs each workspace's turn."""
        return self._agent

    @property
    def write_policy(self) -> WritePolicy | None:
        """The write policy of the agent that runs each workspace's turn."""
        return self._agent.write_policy

    async def workspaces_for(self, user: str | None = None) -> tuple[WorkspaceRef, ...]:
        """Return the workspaces a question from `user` can be routed to.

        Raises:
            GoodDataAgentError: Reading the user's directory failed.
        """
        return await self._workspaces.resolve(user)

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
        reroute: bool = False,
    ) -> FederatedAnswer:
        """Ask one question across the workspaces and return the answers side by side.

        Args:
            question: The end user's question.
            user: Who asks, as `GoodDataAgent.ask()` understands it.
            thread: Your chat thread or session id; follow-ups on it go to the last workspaces.
            workspace: Ask only this workspace of the set, without routing.
            agent: The agent id to ask in every workspace, instead of each workspace's own.
            safe: Return a failed answer instead of raising for errors before any workspace is
                asked, such as an unknown user. A workspace's own failure never raises: it is in
                `coverage`.
            keep_raw: Put each folded A2A task in its `Answer.raw`.
            reroute: Route the question again even when the thread could follow up.

        Returns:
            The federated answer.

        Raises:
            GoodDataAgentError: Before any workspace is asked, unless `safe` is set.
        """
        events = self.stream(
            question,
            user=user,
            thread=thread,
            workspace=workspace,
            agent=agent,
            safe=safe,
            keep_raw=keep_raw,
            reroute=reroute,
        )
        final: FederatedAnswer | None = None
        async with aclosing(events):
            async for event in events:
                if isinstance(event, FederatedFinal):
                    final = event.answer
        if final is None:
            raise AssertionError("A federated question always ends with a FederatedFinal event.")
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
        reroute: bool = False,
    ) -> AsyncGenerator[FederatedEvent]:
        """Ask one question across the workspaces and yield progress, then the answer.

        Takes the same arguments as `ask()`. Leaving the loop early cancels the workspaces' turns.

        Yields:
            `RouteDecided` once workspaces are chosen, `WorkspaceEvent`s as they work, then exactly
            one `FederatedFinal`. A question that needs the user to choose yields only the final.
        """
        # The ask runs in a task of its own, so its span and shared trace never stay set in your
        # task when you stop reading early.
        return relay(
            self._stream(
                question,
                user=user,
                thread=thread,
                workspace=workspace,
                agent=agent,
                safe=safe,
                keep_raw=keep_raw,
                reroute=reroute,
            ),
            name="gooddata-a2a-federated-ask",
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
        reroute: bool,
    ) -> AsyncGenerator[FederatedEvent]:
        started = time.monotonic()
        instrumentation = self._agent.instrumentation
        failure: GoodDataAgentError | None = None
        with instrumentation.span("gooddata.a2a.federated_ask", {"gooddata.federation.set": self._workspaces.set_id}):
            context = instrumentation.trace_context()
            with shared_trace(context[0] if context else None) as trace_id:
                try:
                    async for event in self._run(
                        question,
                        user=user,
                        thread=thread,
                        workspace=workspace,
                        agent=agent,
                        keep_raw=keep_raw,
                        reroute=reroute,
                        trace_id=trace_id,
                        started=started,
                    ):
                        yield event
                except GoodDataAgentError as error:
                    if not safe:
                        raise
                    failure = error
        if failure is not None:
            # The type only: the detail holds GoodData's response, which can quote the question.
            _logger.warning("Federated question failed (%s)", type(failure).__name__)
            yield FederatedFinal(
                answer=FederatedAnswer(
                    merged_text=failure.user_message,
                    state="failed",
                    synthesis=Synthesis(text=failure.user_message),
                    trace_id=trace_id,
                    latency_ms=_ms(started),
                )
            )

    async def forget(self, thread: str, *, user: str | None = None) -> None:
        """Forget the thread: which workspaces it talked to, and each workspace's conversation."""
        key = federation_key(
            set_id=self._workspaces.set_id, user_key=await self._agent.conversation_user(user), thread=thread
        )
        await self._store.delete_federation(key)
        for ref in await self._workspaces.resolve(user):
            await self._agent.forget(thread, user=user, workspace=ref.id, agent=ref.agent)

    async def _run(
        self,
        question: str,
        *,
        user: str | None,
        thread: str | None,
        workspace: str | None,
        agent: str | None,
        keep_raw: bool,
        reroute: bool,
        trace_id: str,
        started: float,
    ) -> AsyncGenerator[FederatedEvent]:
        instrumentation = self._agent.instrumentation
        refs = await self._workspaces.resolve(user)
        by_id = {ref.id: ref for ref in refs}
        key = (
            federation_key(
                set_id=self._workspaces.set_id, user_key=await self._agent.conversation_user(user), thread=thread
            )
            if thread
            else None
        )
        state = await self._store.get_federation(key) if key else None
        targets, followed_up, route = await self._targets(question, refs, by_id, state, workspace, reroute)
        if not targets:
            answer = _choose(refs, trace_id, started)
            if key:
                await self._save(
                    key, state, last=state.last_workspaces if state else (), answer=answer, question=question
                )
            yield FederatedFinal(answer=answer)
            return
        if agent is not None:
            targets = [
                WorkspaceTurn(
                    workspace=t.workspace.model_copy(update={"agent": agent}),
                    question=t.question,
                    reason=t.reason,
                    sub_question=t.sub_question,
                )
                for t in targets
            ]
        yield RouteDecided(
            decisions=tuple(
                RouteDecision(workspace_id=t.workspace.id, sub_question=t.sub_question, reason=t.reason)
                for t in targets
            ),
            followed_up=followed_up,
        )
        results: dict[str, WorkspaceAnswer] = {}
        with instrumentation.span("fanout"):
            async for item in self._fanout.stream(targets, user=user, thread=thread, keep_raw=keep_raw):
                if isinstance(item, WorkspaceEvent):
                    yield item
                else:
                    results[item.workspace_id] = item
        ordered = [results[t.workspace.id] for t in targets]
        with instrumentation.span("synthesize"):
            synthesis = await self._synthesizer.synthesize(question, ordered)
        answer, queued = _assemble(refs, ordered, route, followed_up, synthesis, trace_id, started)
        asked_back = answer.coverage.answered + answer.coverage.needs_input
        last = tuple(r.workspace_id for r in ordered if r.workspace_id in asked_back)
        if state is not None and targets[0].reason == ANSWERING:
            # The reply went to one workspace; the others of the conversation stay in it, and the
            # next workspace that asked back on the same turn gets its turn.
            failed = set(answer.coverage.failed)
            last = tuple(ws for ws in state.last_workspaces if ws not in failed and ws in by_id)
            waiting = tuple(p for p in state.queued if p.workspace_id in by_id)
            if answer.pending is None and waiting:
                answer = _next_question(answer, waiting[0], by_id)
                waiting = waiting[1:]
            queued = waiting + queued
        if key:
            await self._save(key, state, last=last, answer=answer, question=None, queued=queued)
        self._report(answer, len(refs))
        yield FederatedFinal(answer=answer)

    async def _targets(
        self,
        question: str,
        refs: Sequence[WorkspaceRef],
        by_id: dict[str, WorkspaceRef],
        state: FederationState | None,
        workspace: str | None,
        reroute: bool,
    ) -> tuple[list[WorkspaceTurn], bool, tuple[RouteDecision, ...]]:
        if workspace is not None:
            if workspace not in by_id:
                raise ConfigError(detail=f"Workspace {workspace!r} is not in the federated agent's set for this user.")
            return (
                [WorkspaceTurn(workspace=by_id[workspace], question=question, reason="chosen by the caller")],
                False,
                (),
            )
        pending = state.pending if state else None
        if pending is not None and not reroute:
            if pending.kind == "workspace_question" and pending.workspace_id in by_id:
                ref = by_id[pending.workspace_id]
                return [WorkspaceTurn(workspace=ref, question=question, reason=ANSWERING)], True, ()
            if pending.kind == "choose_workspace":
                chosen = match_choice(question, [c for c in pending.choices if c.id in by_id])
                if chosen is not None:
                    original = (state.pending_question if state else None) or question
                    return (
                        [WorkspaceTurn(workspace=by_id[chosen.id], question=original, reason="chosen by the user")],
                        False,
                        (),
                    )
        if state is not None and state.last_workspaces and not reroute:
            new_topic = bool(await settle(self._is_new_topic(question))) if self._is_new_topic else False
            last = [by_id[ws] for ws in state.last_workspaces if ws in by_id]
            if last and not new_topic:
                return [WorkspaceTurn(workspace=ref, question=question, reason="follow-up") for ref in last], True, ()
        with self._agent.instrumentation.span("route"):
            route = await self._router.route(question, refs)
        turns = [
            WorkspaceTurn(
                workspace=by_id[d.workspace_id],
                question=d.sub_question or question,
                reason=d.reason,
                sub_question=d.sub_question,
            )
            for d in route
            if d.workspace_id in by_id
        ]
        return turns, False, tuple(d for d in route if d.workspace_id in by_id)

    async def _save(
        self,
        key: str,
        state: FederationState | None,
        *,
        last: tuple[str, ...],
        answer: FederatedAnswer,
        question: str | None,
        queued: tuple[PendingInput, ...] = (),
    ) -> None:
        saved = FederationState(
            last_workspaces=last,
            pending=answer.pending,
            queued=queued,
            pending_question=question if answer.pending and answer.pending.kind == "choose_workspace" else None,
            turns=(state.turns if state else 0) + 1,
            updated_at=time.time(),
        )
        await self._store.set_federation(key, saved, self._ttl_s)

    def _report(self, answer: FederatedAnswer, set_size: int) -> None:
        coverage = answer.coverage
        instrumentation = self._agent.instrumentation
        for status, ids in (
            ("answered", coverage.answered),
            ("needs_input", coverage.needs_input),
            ("failed", coverage.failed),
            ("skipped", coverage.skipped),
        ):
            if ids:
                instrumentation.add("gooddata.a2a.federation.workspaces", len(ids), {"status": status})
        _logger.info(
            "Federated question: trace=%s set=%s workspaces=%d asked=%d answered=%d needs_input=%d failed=%d "
            "skipped=%d state=%s followed_up=%s latency_ms=%d",
            answer.trace_id,
            self._workspaces.set_id,
            set_size,
            len(answer.workspaces),
            len(coverage.answered),
            len(coverage.needs_input),
            len(coverage.failed),
            len(coverage.skipped),
            answer.state,
            answer.followed_up,
            answer.latency_ms,
        )


def match_choice(reply: str, choices: Sequence[WorkspaceRef]) -> WorkspaceRef | None:
    """Return the workspace a reply names: by id or title, exactly, then as the only one contained."""
    text = reply.strip().casefold()
    for ref in choices:
        if text in (ref.id.casefold(), ref.title.casefold()):
            return ref
    contained = [ref for ref in choices if ref.title.casefold() in text or ref.id.casefold() in text]
    return contained[0] if len(contained) == 1 else None


def _choose(refs: Sequence[WorkspaceRef], trace_id: str, started: float) -> FederatedAnswer:
    text = CHOOSE_TEXT.format(choices=", ".join(ref.title for ref in refs))
    return FederatedAnswer(
        merged_text=text,
        state="input-required",
        pending=PendingInput(kind="choose_workspace", text=text, choices=tuple(refs)),
        coverage=Coverage(skipped=tuple(ref.id for ref in refs)),
        synthesis=Synthesis(text=text),
        trace_id=trace_id,
        latency_ms=_ms(started),
    )


def _assemble(
    refs: Sequence[WorkspaceRef],
    ordered: Sequence[WorkspaceAnswer],
    route: tuple[RouteDecision, ...],
    followed_up: bool,
    synthesis: Synthesis,
    trace_id: str,
    started: float,
) -> tuple[FederatedAnswer, tuple[PendingInput, ...]]:
    """Return the federated answer and the questions of workspaces that asked back after the first."""
    asked = {r.workspace_id for r in ordered}
    answered = tuple(r.workspace_id for r in ordered if r.status == "answered")
    needs = [r for r in ordered if r.status == "needs_input"]
    failed = tuple(r.workspace_id for r in ordered if r.status == "failed")
    skipped = tuple(ref.id for ref in refs if ref.id not in asked) + tuple(
        r.workspace_id for r in ordered if r.status == "skipped"
    )
    asking = [r for r in needs if r.answer is not None]
    pending = _question_of(asking[0]) if asking else None
    queued = tuple(_question_of(r) for r in asking[1:])
    text = synthesis.text
    if queued:
        others = ", ".join(r.title for r in asking[1:])
        text = f"{text}\n\n_Your reply goes to {asking[0].title}. {others} asked too; they come next._"
    if pending is not None:
        state = "input-required"
    elif answered and failed:
        state = "partial"
    elif answered:
        state = "completed"
    else:
        state = "failed"
    charts = tuple(
        AttributedChart(workspace_id=r.workspace_id, workspace_title=r.title, chart=chart)
        for r in ordered
        if r.answer is not None and r.status in ("answered", "needs_input")
        for chart in r.answer.charts
    )
    answer = FederatedAnswer(
        merged_text=text,
        workspaces=tuple(ordered),
        charts=charts,
        coverage=Coverage(
            answered=answered,
            needs_input=tuple(r.workspace_id for r in needs),
            failed=failed,
            skipped=skipped,
        ),
        state=state,
        pending=pending,
        route=route,
        followed_up=followed_up,
        synthesis=synthesis,
        trace_id=trace_id,
        latency_ms=_ms(started),
    )
    return answer, queued


def _question_of(result: WorkspaceAnswer) -> PendingInput:
    answer = result.answer
    return PendingInput(
        kind="workspace_question",
        workspace_id=result.workspace_id,
        text=answer.text if answer else "",
        questions=answer.questions if answer else (),
    )


def _next_question(answer: FederatedAnswer, waiting: PendingInput, by_id: dict[str, WorkspaceRef]) -> FederatedAnswer:
    """Return `answer` asking the user the question a workspace asked on an earlier turn."""
    title = by_id[waiting.workspace_id].title if waiting.workspace_id in by_id else waiting.workspace_id
    return answer.model_copy(
        update={
            "merged_text": f"{answer.merged_text}\n\n**{title}** asked too:\n\n{waiting.text}",
            "state": "input-required",
            "pending": waiting,
        }
    )


def _federation_store(agent: GoodDataAgent) -> FederationStore:
    store = agent.store
    if isinstance(store, FederationStore):
        return store
    _logger.warning(
        "The agent's store cannot keep federation state; keeping it in memory: follow-ups will not survive "
        "a restart or reach other instances."
    )
    return InMemoryStore()


def _ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
