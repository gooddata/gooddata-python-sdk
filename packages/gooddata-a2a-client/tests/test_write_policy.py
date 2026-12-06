# (C) 2026 GoodData Corporation
from typing import Any

import pytest
from gooddata_a2a_client import (
    AgentConfig,
    Answer,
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
from gooddata_a2a_client.policies import default_is_execution
from gooddata_a2a_client.readers import read_task
from gooddata_a2a_client.testing import FakeGoodDataServer, load_stream

pytestmark = pytest.mark.anyio

ALERT = WriteIntent(kind="alert", artifact="alert-proposal", summary="Net Sales Alert - Below 1,000,000")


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


async def test_a_follow_up_that_does_not_execute_is_sent_and_clears_the_proposal() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, store=store, write=WritePolicy(read_only=True))
        await agent.ask("Alert me when net sales fall below 1M", thread="t")
        await agent.ask("Actually, show me the top 5 products", thread="t")
        await agent.ask("yes", thread="t")
    assert len(server.posts) == 3


async def test_without_a_policy_the_yes_is_sent_and_nothing_is_tracked() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, store=store)
        await agent.ask("Alert me when net sales fall below 1M", thread="t")
        await agent.ask("yes", thread="t")
    assert len(server.posts) == 2
