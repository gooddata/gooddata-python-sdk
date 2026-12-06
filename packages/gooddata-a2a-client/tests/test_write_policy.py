# (C) 2026 GoodData Corporation
import asyncio
from typing import Any

import pytest
from gooddata_a2a_client import (
    AgentConfig,
    Answer,
    ClarificationPolicy,
    GoodDataAgent,
    InMemoryStore,
    UnhandledArtifact,
    WriteIntent,
    WritePolicy,
    WriteRefused,
    detect_write_intent,
)
from gooddata_a2a_client._wire import TaskFolder, from_json
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.federation import FederatedAgent, RuleRouter, WorkspaceSet
from gooddata_a2a_client.policies import default_is_execution
from gooddata_a2a_client.readers import read_task
from gooddata_a2a_client.testing import FakeGoodDataServer, load_stream

pytestmark = pytest.mark.anyio

ALERT = WriteIntent(kind="alert", artifact="alert-proposal", summary="Net Sales Alert - Below 1,000,000")


def context_ids(server: FakeGoodDataServer) -> list[str | None]:
    return [p.body["params"]["message"].get("contextId") for p in server.posts]


def make(server: FakeGoodDataServer, http: Any, **kwargs: Any) -> GoodDataAgent:
    no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, agent="a", retry=no_wait)
    return GoodDataAgent(config, http=http, **kwargs)


def test_the_recorded_alert_proposal_is_a_write_intent_and_its_question_is_the_text() -> None:
    for protocol in ("1.0", "0.3"):
        folder = TaskFolder()
        for event in load_stream("alert_proposal", protocol)[0].events:
            folder.apply(from_json(event))
        answer = read_task(folder.task)
        assert answer.state == "input-required"
        assert answer.text == "Net Sales Alert - Below 1,000,000\n\nShould I create this alert?"
        assert detect_write_intent(answer) == ALERT


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("alert-proposal", "alert"),
        ("dashboard-proposal", "dashboard"),
        ("metric_proposal", "metric"),
        ("change-proposal", "other"),
        ("Alert-Proposal", "alert"),
        ("alertProposal", "other"),
    ],
)
def test_proposal_artifacts_by_name(name: str, kind: str) -> None:
    intent = detect_write_intent(Answer(unhandled=(UnhandledArtifact(name=name, parts=()),)))
    assert intent is not None
    assert (intent.kind, intent.artifact) == (kind, name)


def test_answers_without_a_proposal_have_no_intent() -> None:
    assert detect_write_intent(Answer(unhandled=(UnhandledArtifact(name="key-driver-analysis", parts=()),))) is None


@pytest.mark.parametrize(
    ("question", "executes"),
    [
        ("yes", True),
        ("Yes, create it.", True),
        ("OK", True),
        ("go ahead", True),
        ("create it", True),
        ("no", False),
        ("yes but change the threshold to 2M", False),
        ("don't create it", False),
        ("Change the threshold to 2,000,000 and send it to the whole team instead", False),
        ("What does this alert watch?", False),
        ("", False),
    ],
)
def test_default_is_execution(question: str, executes: bool) -> None:
    assert default_is_execution(question, ALERT) is executes


async def test_read_only_refuses_the_yes_and_sends_nothing() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, write=WritePolicy(read_only=True))
        proposal = await agent.ask("Alert me when net sales fall below 1M", thread="t")
        assert proposal.needs_input
        with pytest.raises(WriteRefused) as refused:
            await agent.ask("Yes, create it", thread="t")
    assert len(server.posts) == 1
    assert "alert" in (refused.value.detail or "")


class SlowReads(InMemoryStore):
    """Holds every read long enough for a second turn to start meanwhile, and counts overlaps."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = 0
        self.most_at_once = 0

    async def get(self, key: str) -> Any:
        self.reading += 1
        self.most_at_once = max(self.most_at_once, self.reading)
        try:
            state = await super().get(key)
            await asyncio.sleep(0.05)
            return state
        finally:
            self.reading -= 1


async def test_a_go_ahead_sent_while_the_proposal_is_still_coming_waits_and_is_refused() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        store = SlowReads()
        agent = make(server, http, write=WritePolicy(read_only=True), store=store)
        proposal, go_ahead = await asyncio.gather(
            agent.ask("Alert me when net sales fall below 1M", thread="t", safe=True),
            agent.ask("Yes, create it", thread="t", safe=True),
        )
    assert proposal.needs_input
    assert go_ahead.error is not None and go_ahead.error.code == "WriteRefused"
    assert len(server.posts) == 1
    assert store.most_at_once == 1


async def test_turns_on_different_threads_do_not_wait_for_each_other() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    store = SlowReads()
    async with server.client() as http:
        agent = make(server, http, store=store)
        await asyncio.gather(agent.ask("Top 5", thread="a"), agent.ask("Top 5", thread="b"))
    assert len(server.posts) == 2
    assert store.most_at_once == 2


async def test_safe_maps_the_refusal_to_a_failed_answer() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal"])
    async with server.client() as http:
        agent = make(server, http, write=WritePolicy(read_only=True))
        await agent.ask("Alert me when net sales fall below 1M", thread="t")
        answer = await agent.ask("yes", thread="t", safe=True)
    assert answer.state == "failed"
    assert answer.error is not None
    assert answer.error.code == "WriteRefused"
    assert answer.text == WriteRefused.default_message
    assert len(server.posts) == 1


@pytest.mark.parametrize(("allowed", "posts"), [(True, 2), (False, 1)])
async def test_confirm_decides_and_is_asked_about_the_proposal(allowed: bool, posts: int) -> None:
    asked: list[WriteIntent] = []

    async def confirm(intent: WriteIntent) -> bool:
        asked.append(intent)
        return allowed

    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, write=WritePolicy(confirm=confirm))
        await agent.ask("Alert me when net sales fall below 1M", thread="t")
        answer = await agent.ask("yes", thread="t", safe=True)
    assert asked == [ALERT]
    assert (answer.state != "failed") is allowed
    assert len(server.posts) == posts


@pytest.mark.parametrize(
    "question",
    [
        "Yes please go ahead and create the alert now",
        "yes but make it daily",
        "Create the alert",
        "ja",
        "What does this alert watch?",
    ],
)
async def test_read_only_never_sends_a_follow_up_on_the_conversation_with_the_proposal(question: str) -> None:
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, write=WritePolicy(read_only=True))
        proposal = await agent.ask("Alert me when net sales fall below 1M", thread="t")
        await agent.ask(question, thread="t")
    assert proposal.context_id
    assert context_ids(server) == [None, None]


@pytest.mark.parametrize(("allowed", "continues"), [(True, True), (False, False)])
async def test_confirm_is_asked_about_any_follow_up_while_a_proposal_is_pending(allowed: bool, continues: bool) -> None:
    asked: list[WriteIntent] = []

    def confirm(intent: WriteIntent) -> bool:
        asked.append(intent)
        return allowed

    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, write=WritePolicy(confirm=confirm))
        proposal = await agent.ask("Alert me when net sales fall below 1M", thread="t")
        await agent.ask("Make it daily and create it", thread="t")
    assert asked == [ALERT]
    assert context_ids(server) == [None, proposal.context_id if continues else None]


async def test_after_a_new_conversation_the_old_proposal_is_out_of_reach() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, store=store, write=WritePolicy(read_only=True))
        proposal = await agent.ask("Alert me when net sales fall below 1M", thread="t")
        moved_on = await agent.ask("Actually, show me the top 5 products", thread="t")
        await agent.ask("yes", thread="t")
    assert moved_on.context_id
    assert moved_on.context_id != proposal.context_id
    assert context_ids(server) == [None, None, moved_on.context_id]


async def test_an_auto_answer_never_answers_a_proposal() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        policy = ClarificationPolicy(auto_answer=lambda answer: "yes")
        agent = make(server, http, clarification=policy, write=WritePolicy())
        answer = await agent.ask("Alert me when net sales fall below 1M", thread="t")
    assert answer.needs_input
    assert len(server.posts) == 1


async def test_without_a_policy_the_yes_is_sent_and_nothing_is_tracked() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, store=store)
        await agent.ask("Alert me when net sales fall below 1M", thread="t")
        await agent.ask("yes", thread="t")
    assert len(server.posts) == 2


async def test_a_proposal_that_arrived_before_the_turn_failed_stays_pending() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal_closed", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, write=WritePolicy(read_only=True))
        cut = await agent.ask("Alert me when net sales fall below 1M", thread="t", safe=True)
        assert cut.state == "failed"
        with pytest.raises(WriteRefused):
            await agent.ask("yes", thread="t")
        await agent.ask("Create the alert", thread="t")
    assert context_ids(server) == [None, None]


async def test_the_write_policy_is_readable_on_the_agent_and_its_federated_agent() -> None:
    server = FakeGoodDataServer(streams=[])
    guarded = WritePolicy(read_only=True)
    async with make(server, server.client(), write=guarded) as agent:
        assert agent.write_policy is guarded
        assert FederatedAgent(agent, WorkspaceSet.of("sales"), router=RuleRouter([])).write_policy is guarded
    async with make(server, server.client()) as agent:
        assert agent.write_policy is None
        assert FederatedAgent(agent, WorkspaceSet.of("sales"), router=RuleRouter([])).write_policy is None
