# (C) 2026 GoodData Corporation
import asyncio
from typing import Any, Literal

import pytest
from gooddata_a2a_client import AgentConfig, GoodDataAgent, InMemoryStore
from gooddata_a2a_client.answer import Answer, ErrorInfo
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.discovery import WorkspaceDirectory
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.federation import (
    FanOut,
    FederatedAgent,
    FederatedAnswer,
    FederatedFinal,
    KeywordRouter,
    LlmPrompt,
    LlmRouter,
    LlmSynthesizer,
    RouteDecided,
    RouteDecision,
    RuleRouter,
    TemplateSynthesizer,
    WorkspaceAnswer,
    WorkspaceEvent,
    WorkspaceRef,
    WorkspaceSet,
    WorkspaceTurn,
    call_llm,
    extract_json,
    match_choice,
)
from gooddata_a2a_client.store import conversation_key
from gooddata_a2a_client.testing import DirectoryEntry, FakeGoodDataServer, WorkspaceScenario

pytestmark = pytest.mark.anyio

REFS = (
    WorkspaceRef(id="sales", title="Sales", covers="Orders, revenue, discounts"),
    WorkspaceRef(id="support", title="Support", covers="Tickets, response times"),
    WorkspaceRef(id="marketing", title="Marketing", covers="Campaigns, leads"),
    WorkspaceRef(id="finance", title="Finance", covers="Invoices, costs"),
)
ANSWERS = ("chart_follow_up", "search_results", "search_results", "search_results")
RULES = RuleRouter([(r"revenue|orders", "sales"), (r"tickets", "support"), (r"campaign", "marketing")], mode="all")


def scenarios(**overrides: WorkspaceScenario) -> dict[str, WorkspaceScenario]:
    base = {ref.id: WorkspaceScenario(streams=ANSWERS, title=ref.title, delay_s=0.02) for ref in REFS}
    return {**base, **overrides}


def make_agent(server: FakeGoodDataServer, http: Any, **kwargs: Any) -> GoodDataAgent:
    no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
    config = AgentConfig(host=server.host, token="tok", workspace="sales", retry=no_wait)
    return GoodDataAgent(config, http=http, **kwargs)


def federated(server: FakeGoodDataServer, http: Any, **kwargs: Any) -> FederatedAgent:
    kwargs.setdefault("router", RULES)
    return FederatedAgent(make_agent(server, http), WorkspaceSet.of(*REFS), **kwargs)


def context_of(server: FakeGoodDataServer, workspace: str) -> list[str | None]:
    return [p.body["params"]["message"].get("contextId") for p in server.posts_to(workspace)]


# --- models and LLM helpers ---------------------------------------------------------------------


def test_federated_answer_round_trips_as_json_and_exposes_answers_by_workspace() -> None:
    answer = FederatedAnswer(
        merged_text="x",
        state="partial",
        workspaces=(
            WorkspaceAnswer(workspace_id="sales", title="Sales", status="answered", answer=Answer(text="a")),
            WorkspaceAnswer(
                workspace_id="support", title="Support", status="failed", error=ErrorInfo(code="T", user_message="m")
            ),
        ),
    )
    assert FederatedAnswer.model_validate_json(answer.model_dump_json()) == answer
    assert dict(answer.answers_by_workspace) == {"sales": Answer(text="a")}
    assert (answer.text, answer.needs_input) == ("x", False)
    read_only: Any = answer.answers_by_workspace  # what a caller might try, despite the Mapping type
    with pytest.raises(TypeError):
        read_only["x"] = Answer()


async def test_call_llm_takes_plain_and_coroutine_functions() -> None:
    prompt = LlmPrompt(system="s", user="u", purpose="route")

    async def coroutine(p: LlmPrompt) -> str:
        return f"async {p.purpose}"

    assert await call_llm(lambda p: f"sync {p.purpose}", prompt) == "sync route"
    assert await call_llm(coroutine, prompt) == "async route"

    def not_text(p: LlmPrompt) -> Any:  # a user's LLM function that breaks its contract
        return 42

    with pytest.raises(TypeError):
        await call_llm(not_text, prompt)


def test_extract_json_finds_the_value_in_noisy_text() -> None:
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('Sure!\n```json\n{"workspaces": ["sales"]}\n```') == {"workspaces": ["sales"]}
    assert extract_json('Here: ["sales", "support"] done') == ["sales", "support"]
    with pytest.raises(ValueError):
        extract_json("no json here")


# --- WorkspaceSet ---------------------------------------------------------------------------------


async def test_a_fixed_set_needs_no_requests_and_its_id_ignores_order() -> None:
    assert await WorkspaceSet.of(*REFS).resolve("anyone") == REFS
    assert WorkspaceSet.of("a", "b").set_id == WorkspaceSet.of("b", "a").set_id != WorkspaceSet.of("a").set_id
    with pytest.raises(ConfigError):
        WorkspaceSet.of("a", "a")


async def test_directory_sets_hold_only_the_users_workspaces_and_children_of_a_parent() -> None:
    server = FakeGoodDataServer(
        scenarios={
            "sales": WorkspaceScenario(title="Sales", parent="tenant", metrics=(DirectoryEntry("rev", "Revenue"),)),
            "support": WorkspaceScenario(title="Support", parent="tenant"),
            "other": WorkspaceScenario(title="Other"),
        },
        visible={"tok": ["sales", "other"]},
    )
    async with server.client() as http:
        directory = WorkspaceDirectory(make_agent(server, http))
        children = await WorkspaceSet.children_of(directory, "tenant").resolve()
        everything = await WorkspaceSet.from_directory(directory, name="all", agent="analyst").resolve()
    assert [(r.id, r.covers) for r in children] == [("sales", "Sales. Metrics: Revenue")]
    assert [(r.id, r.agent) for r in everything] == [("sales", "analyst"), ("other", "analyst")]
    assert WorkspaceSet.children_of(directory, "tenant").set_id == "dir:children:tenant"


# --- routers --------------------------------------------------------------------------------------


async def test_rule_router_first_all_and_default() -> None:
    assert [d.workspace_id for d in await RULES.route("revenue and tickets", REFS)] == ["sales", "support"]
    first = RuleRouter([(r"revenue", "sales"), (r"revenue", "finance")])
    assert [d.workspace_id for d in await first.route("Revenue?", REFS)] == ["sales"]
    fallback = RuleRouter([(r"x", "sales")], default=["finance", "unknown"])
    assert [d.workspace_id for d in await fallback.route("costs", REFS)] == ["finance"]
    assert await RuleRouter([(r"x", "sales")]).route("costs", REFS) == ()


async def test_keyword_router_ranks_by_hits_and_matches_whole_words() -> None:
    router = KeywordRouter({"sales": ["revenue", "net sales"], "support": ["tickets"], "finance": ["cost"]})
    decisions = await router.route("Net sales revenue and open tickets", REFS)
    assert [d.workspace_id for d in decisions] == ["sales", "support"]
    assert await router.route("costly", REFS) == ()
    capped = KeywordRouter({"sales": ["revenue"], "support": ["revenue"]}, max_workspaces=1)
    assert len(await capped.route("revenue", REFS)) == 1


async def test_llm_router_keeps_known_ids_and_asks_the_user_when_it_fails() -> None:
    prompts: list[LlmPrompt] = []

    def answering(text: str) -> Any:
        def llm(prompt: LlmPrompt) -> str:
            prompts.append(prompt)
            return text

        return llm

    chosen = await LlmRouter(
        answering('{"workspaces": [{"id": "sales", "question": "Revenue?"}, {"id": "ghost"}]}')
    ).route("q", REFS)
    assert chosen == (RouteDecision(workspace_id="sales", sub_question="Revenue?", reason="llm"),)
    assert prompts[0].purpose == "route"
    assert "Orders, revenue, discounts" in prompts[0].user
    for text in ('{"workspaces": []}', "not json", '["ghost"]'):
        assert await LlmRouter(answering(text)).route("q", REFS) == ()

    def broken(prompt: LlmPrompt) -> str:
        raise RuntimeError("model down")

    assert await LlmRouter(broken).route("q", REFS) == ()
    assert [d.workspace_id for d in await LlmRouter(broken, fallback=RULES).route("tickets", REFS)] == ["support"]
    assert len(await LlmRouter(answering('["sales", "support", "finance"]'), max_workspaces=2).route("q", REFS)) == 2


# --- fan-out --------------------------------------------------------------------------------------


async def test_fanout_respects_the_cap_and_reports_every_workspace() -> None:
    for cap, expected in ((1, 1), (4, 3)):
        server = FakeGoodDataServer(scenarios=scenarios())
        async with server.client() as http:
            fanout = FanOut(make_agent(server, http), max_concurrency=cap)
            turns = [WorkspaceTurn(workspace=ref, question="q") for ref in REFS[:3]]
            items = [item async for item in fanout.stream(turns)]
        results = [i for i in items if isinstance(i, WorkspaceAnswer)]
        assert sorted(r.workspace_id for r in results) == ["marketing", "sales", "support"]
        assert all(r.status == "answered" for r in results)
        assert any(isinstance(i, WorkspaceEvent) for i in items)
        assert server.max_in_flight == expected


async def test_a_stalled_workspace_times_out_and_a_queued_one_is_skipped() -> None:
    server = FakeGoodDataServer(scenarios=scenarios(sales=WorkspaceScenario(streams=ANSWERS, delay_s=5)))
    async with server.client() as http:
        fanout = FanOut(make_agent(server, http), workspace_timeout_s=0.2)
        turns = [WorkspaceTurn(workspace=ref, question="q") for ref in REFS[:2]]
        results = {i.workspace_id: i async for i in fanout.stream(turns) if isinstance(i, WorkspaceAnswer)}
    assert results["support"].status == "answered"
    assert results["sales"].status == "failed"
    assert results["sales"].error is not None and results["sales"].error.code == "TurnTimeout"
    assert server.cancelled == ["sales"]

    server = FakeGoodDataServer(scenarios=scenarios(sales=WorkspaceScenario(streams=ANSWERS, delay_s=5)))
    async with server.client() as http:
        fanout = FanOut(make_agent(server, http), max_concurrency=1, total_timeout_s=0.2)
        turns = [WorkspaceTurn(workspace=ref, question="q") for ref in REFS[:2]]
        results = {i.workspace_id: i async for i in fanout.stream(turns) if isinstance(i, WorkspaceAnswer)}
    assert (results["sales"].status, results["support"].status) == ("failed", "skipped")


async def test_leaving_the_fanout_early_cancels_its_turns() -> None:
    server = FakeGoodDataServer(scenarios=scenarios(sales=WorkspaceScenario(streams=ANSWERS, delay_s=5)))
    async with server.client() as http:
        fanout = FanOut(make_agent(server, http))
        stream = fanout.stream(
            [WorkspaceTurn(workspace=REFS[0], question="q"), WorkspaceTurn(workspace=REFS[1], question="q")]
        )
        async for item in stream:
            if isinstance(item, WorkspaceAnswer):
                break
        await stream.aclose()
    assert server.cancelled == ["sales"]
    assert [t for t in asyncio.all_tasks() if t.get_name().startswith("gooddata-a2a-fanout")] == []


# --- synthesis ------------------------------------------------------------------------------------


def results_of(
    *items: tuple[str, Literal["answered", "needs_input", "failed", "skipped"], str],
) -> list[WorkspaceAnswer]:
    out = []
    for ws, status, text in items:
        if status == "failed":
            out.append(
                WorkspaceAnswer(
                    workspace_id=ws, title=ws.title(), status="failed", error=ErrorInfo(code="T", user_message=text)
                )
            )
        else:
            out.append(WorkspaceAnswer(workspace_id=ws, title=ws.title(), status=status, answer=Answer(text=text)))
    return out


async def test_template_lists_each_answer_under_its_title_in_route_order() -> None:
    results = results_of(
        ("support", "answered", "12 open tickets."),
        ("sales", "answered", "Revenue 1,200."),
        ("finance", "failed", "Took too long."),
    )
    synthesis = await TemplateSynthesizer().synthesize("q", results)
    text = synthesis.text
    assert (
        text.index("**Support**")
        < text.index("12 open tickets.")
        < text.index("**Sales**")
        < text.index("Revenue 1,200.")
    )
    assert "_Took too long._" in text
    assert text.endswith("_Answered by Support, Sales; no answer from Finance._")
    assert (synthesis.kind, synthesis.sources) == ("template", ("support", "sales"))


async def test_llm_synthesizer_states_the_rules_and_falls_back_on_invented_numbers_or_missing_sources() -> None:
    results = results_of(("sales", "answered", "Revenue 1,200."), ("support", "answered", "12 open tickets."))
    seen: list[LlmPrompt] = []

    def replying(text: str) -> Any:
        def llm(prompt: LlmPrompt) -> str:
            seen.append(prompt)
            return text

        return llm

    good = await LlmSynthesizer(replying("Sales reports revenue of 1,200; Support has 12 open tickets.")).synthesize(
        "q", results
    )
    assert (good.kind, good.fell_back) == ("llm", False)
    assert "Never add, subtract, average, compare or join numbers from different workspaces" in seen[0].system
    assert "names the workspace" in seen[0].system
    assert seen[0].purpose == "synthesize"
    for text in ("Sales and Support together: 1,212.", "Revenue is 1,200 and there are 12 tickets."):
        fallback = await LlmSynthesizer(replying(text)).synthesize("q", results)
        assert (fallback.kind, fallback.fell_back) == ("template", True)
    single = await LlmSynthesizer(replying("never called")).synthesize("q", results[:1])
    assert (single.kind, single.fell_back) == ("template", False)


# --- FederatedAgent -------------------------------------------------------------------------------


async def test_two_routed_workspaces_answer_in_parallel_with_their_own_conversations() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(scenarios=scenarios())
    async with server.client() as http:
        agent = FederatedAgent(make_agent(server, http, store=store), WorkspaceSet.of(*REFS), router=RULES)
        answer = await agent.ask("Revenue and tickets last month", user="u", thread="t")
    assert answer.state == "completed"
    assert list(answer.answers_by_workspace) == ["sales", "support"]
    assert answer.answers_by_workspace["sales"].context_id == "ctx-sales-1"
    assert answer.answers_by_workspace["support"].context_id == "ctx-support-1"
    assert server.max_in_flight == 2
    assert answer.coverage.skipped == ("marketing", "finance")
    for ws, ws_answer in answer.answers_by_workspace.items():
        assert [c.chart for c in answer.charts if c.workspace_id == ws] == list(ws_answer.charts)
    for ws in ("sales", "support"):
        assert await store.get(conversation_key(thread="t", workspace=ws, agent=None, user_id="u")) is not None
    traces = {p.headers["traceparent"].split("-")[1] for p in server.posts}
    assert traces == {answer.trace_id}


async def test_one_workspace_timing_out_leaves_a_partial_answer() -> None:
    server = FakeGoodDataServer(scenarios=scenarios(sales=WorkspaceScenario(streams=ANSWERS, delay_s=5)))
    async with server.client() as http:
        answer = await federated(server, http, workspace_timeout_s=0.2).ask("Revenue and tickets")
    assert answer.state == "partial"
    assert (answer.coverage.answered, answer.coverage.failed) == (("support",), ("sales",))
    error = answer.workspaces[0].error
    assert error is not None
    assert f"_{error.user_message}_" in answer.merged_text


async def test_follow_ups_go_to_the_last_workspaces_without_routing_until_rerouted() -> None:
    calls: list[str] = []

    class Counting:
        async def route(self, question: str, workspaces: Any) -> tuple[RouteDecision, ...]:
            calls.append(question)
            return await RULES.route(question, workspaces)

    server = FakeGoodDataServer(scenarios=scenarios())
    async with server.client() as http:
        agent = federated(server, http, router=Counting())
        await agent.ask("Revenue and tickets", thread="t")
        follow = await agent.ask("and the month before?", thread="t")
        rerouted = await agent.ask("campaigns?", thread="t", reroute=True)
    assert calls == ["Revenue and tickets", "campaigns?"]
    assert follow.followed_up and follow.route == ()
    assert list(follow.answers_by_workspace) == ["sales", "support"]
    assert context_of(server, "sales") == [None, "ctx-sales-1"]
    assert list(rerouted.answers_by_workspace) == ["marketing"]


async def test_a_failed_workspace_drops_out_of_follow_ups_and_new_topics_reroute() -> None:
    server = FakeGoodDataServer(scenarios=scenarios(sales=WorkspaceScenario(streams=("failed",), delay_s=0.01)))
    async with server.client() as http:
        agent = federated(server, http, is_new_topic=lambda q: q.startswith("new:"))
        first = await agent.ask("Revenue and tickets", thread="t")
        follow = await agent.ask("more detail", thread="t")
        fresh = await agent.ask("new: campaigns", thread="t")
    assert first.coverage.failed == ("sales",)
    assert list(follow.answers_by_workspace) == ["support"]
    assert list(fresh.answers_by_workspace) == ["marketing"]


async def test_no_route_asks_the_user_to_choose_and_the_choice_asks_the_original_question() -> None:
    server = FakeGoodDataServer(scenarios=scenarios())
    async with server.client() as http:
        agent = federated(server, http)
        choose = await agent.ask("How are we doing?", thread="t")
        assert server.posts == []
        chosen = await agent.ask("finance please", thread="t")
    assert choose.state == "input-required"
    assert choose.pending is not None and choose.pending.kind == "choose_workspace"
    assert [c.id for c in choose.pending.choices] == [r.id for r in REFS]
    assert list(chosen.answers_by_workspace) == ["finance"]
    sent = server.posts_to("finance")[0].body["params"]["message"]["parts"][0]["text"]
    assert sent == "How are we doing?"


async def test_a_workspaces_clarifying_question_is_answered_only_by_that_workspace() -> None:
    asks_back = WorkspaceScenario(streams=("input_required_prose_only", "search_results"), delay_s=0.01)
    server = FakeGoodDataServer(scenarios=scenarios(sales=asks_back))
    async with server.client() as http:
        agent = federated(server, http)
        asked = await agent.ask("Revenue and tickets", thread="t")
        reply = await agent.ask("The last quarter", thread="t")
    assert asked.state == "input-required"
    assert asked.pending is not None and (asked.pending.kind, asked.pending.workspace_id) == (
        "workspace_question",
        "sales",
    )
    assert asked.coverage.needs_input == ("sales",)
    assert list(reply.answers_by_workspace) == ["sales"]
    assert context_of(server, "sales") == [None, "ctx-sales-1"]
    assert len(server.posts_to("support")) == 1


async def test_when_two_workspaces_ask_back_they_get_their_replies_in_turn() -> None:
    asks_back = ("input_required_prose_only", "chart_follow_up", "chart_follow_up")
    server = FakeGoodDataServer(
        scenarios=scenarios(
            sales=WorkspaceScenario(streams=asks_back, title="Sales", delay_s=0.01),
            support=WorkspaceScenario(streams=asks_back, title="Support", delay_s=0.02),
        )
    )
    async with server.client() as http:
        agent = federated(server, http)
        asked = await agent.ask("Revenue and tickets", thread="t")
        first_reply = await agent.ask("The last quarter", thread="t")
        second_reply = await agent.ask("The EMEA team", thread="t")
        follow_up = await agent.ask("And by month?", thread="t")
    assert asked.pending is not None and asked.pending.workspace_id == "sales"
    assert "Your reply goes to Sales. Support asked too" in asked.merged_text
    assert list(first_reply.answers_by_workspace) == ["sales"]
    assert first_reply.state == "input-required"
    assert first_reply.pending is not None and first_reply.pending.workspace_id == "support"
    assert "**Support** asked too" in first_reply.merged_text
    assert list(second_reply.answers_by_workspace) == ["support"]
    assert second_reply.state == "completed"
    assert sorted(follow_up.answers_by_workspace) == ["sales", "support"]
    assert follow_up.followed_up


async def test_stream_order_and_workspace_restriction_and_forget() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(scenarios=scenarios())
    async with server.client() as http:
        agent = FederatedAgent(make_agent(server, http, store=store), WorkspaceSet.of(*REFS), router=RULES)
        events = [e async for e in agent.stream("Revenue and tickets", thread="t")]
        only = await agent.ask("anything", workspace="finance", thread="t2")
        with pytest.raises(ConfigError):
            await agent.ask("q", workspace="ghost")
        await agent.forget("t")
        again = await agent.ask("and more?", thread="t")
    assert isinstance(events[0], RouteDecided)
    assert isinstance(events[-1], FederatedFinal)
    assert all(isinstance(e, WorkspaceEvent) for e in events[1:-1])
    assert list(only.answers_by_workspace) == ["finance"]
    assert not again.followed_up
    assert context_of(server, "sales")[-1] is None


async def test_errors_before_the_fanout_raise_or_become_a_failed_answer_when_safe() -> None:
    server = FakeGoodDataServer(scenarios=scenarios())
    async with server.client() as http:
        agent = federated(server, http)
        failed = await agent.ask("q", workspace="ghost", safe=True)
    assert failed.state == "failed"
    assert failed.trace_id


def test_match_choice_by_id_title_or_single_containment() -> None:
    assert match_choice("Sales", REFS) == REFS[0]
    assert match_choice("support", REFS) == REFS[1]
    assert match_choice("use finance please", REFS) == REFS[3]
    assert match_choice("sales or support", REFS) is None
    assert match_choice("nothing", REFS) is None
