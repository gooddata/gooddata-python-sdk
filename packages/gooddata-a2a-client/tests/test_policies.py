# (C) 2026 GoodData Corporation
from typing import Any

import pytest
from gooddata_a2a_client import AgentConfig, GoodDataAgent, InMemoryStore
from gooddata_a2a_client.answer import Answer, ClarifyingQuestion
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.errors import ClarificationLimit, GuardrailBlocked
from gooddata_a2a_client.policies import ClarificationPolicy, HookContext, Hooks, single_option
from gooddata_a2a_client.testing import FakeGoodDataServer

pytestmark = pytest.mark.anyio

ASKS_BACK = "input_required_prose_only"


def make(server: FakeGoodDataServer, http: Any, **kwargs: Any) -> GoodDataAgent:
    no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, retry=no_wait)
    return GoodDataAgent(config, http=http, **kwargs)


def sent_texts(server: FakeGoodDataServer) -> list[str]:
    return [part["text"] for p in server.posts for part in p.body["params"]["message"]["parts"] if "text" in part]


async def test_before_send_rewrites_the_question_that_reaches_gooddata() -> None:
    seen: list[HookContext] = []

    async def rewrite(question: str, context: HookContext) -> str:
        seen.append(context)
        return f"{question} (fiscal year)"

    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with server.client() as http:
        await make(server, http, hooks=Hooks(before_send=rewrite)).ask("Revenue?", user="u", thread="t")
    assert sent_texts(server) == ["Revenue? (fiscal year)"]
    assert seen == [HookContext(workspace=server.workspace, agent=None, user="u", thread="t")]


async def test_a_blocked_question_sends_nothing_and_is_a_failed_answer_when_safe() -> None:
    def block(question: str, context: HookContext) -> str:
        raise GuardrailBlocked("Not about salaries.")

    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, hooks=Hooks(before_send=block))
        with pytest.raises(GuardrailBlocked):
            await agent.ask("salaries")
        answer = await agent.ask("salaries", safe=True)
    assert server.requests == []
    assert answer.state == "failed"
    assert answer.error is not None
    assert (answer.error.code, answer.text) == ("GuardrailBlocked", "Not about salaries.")


async def test_after_receive_changes_what_the_caller_gets_not_the_remembered_conversation() -> None:
    def redact(answer: Answer, context: HookContext) -> Answer:
        return answer.model_copy(update={"text": "[redacted]", "context_id": "replaced"})

    store = InMemoryStore()
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, store=store, hooks=Hooks(after_receive=redact))
        answer = await agent.ask("q", thread="t")
        await agent.ask("follow-up", thread="t")
    assert answer.text == "[redacted]"
    first, second = (p.body["params"]["message"].get("contextId") for p in server.posts)
    assert first is None
    assert second not in (None, "replaced")


async def test_after_receive_also_sees_the_failed_answer_of_a_safe_turn() -> None:
    seen: list[str] = []

    def redact(answer: Answer, context: HookContext) -> Answer:
        seen.append(answer.state)
        return answer.model_copy(update={"text": "[redacted]"})

    server = FakeGoodDataServer(streams=["alert_proposal_closed"])
    async with server.client() as http:
        answer = await make(server, http, hooks=Hooks(after_receive=redact)).ask("q", safe=True)
    assert seen == ["failed"]
    assert (answer.state, answer.text) == ("failed", "[redacted]")


async def test_the_turn_past_max_rounds_raises_and_forgets_the_conversation() -> None:
    store = InMemoryStore()
    server = FakeGoodDataServer(streams=[ASKS_BACK] * 3 + ["chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, store=store, clarification=ClarificationPolicy(max_rounds=2))
        for _ in range(2):
            assert (await agent.ask("q", thread="t")).needs_input
        with pytest.raises(ClarificationLimit) as raised:
            await agent.ask("q", thread="t")
        assert raised.value.answer is not None and raised.value.answer.needs_input
        assert len(store) == 0
        await agent.ask("fresh", thread="t")
    assert server.posts[-1].body["params"]["message"].get("contextId") is None


async def test_a_completed_turn_resets_the_round_count_and_safe_returns_a_failed_answer() -> None:
    server = FakeGoodDataServer(streams=[ASKS_BACK, "search_results", ASKS_BACK, ASKS_BACK])
    async with server.client() as http:
        agent = make(server, http, clarification=ClarificationPolicy(max_rounds=1))
        assert (await agent.ask("q", thread="t")).needs_input
        assert (await agent.ask("q", thread="t")).state == "completed"
        assert (await agent.ask("q", thread="t")).needs_input
        limited = await agent.ask("q", thread="t", safe=True)
    assert limited.state == "failed"
    assert limited.error is not None and limited.error.code == "ClarificationLimit"


async def test_auto_answer_sends_the_reply_within_one_ask_and_counts_a_round() -> None:
    replies: list[str] = []

    async def answer_yes(answer: Answer) -> str | None:
        replies.append(answer.text)
        return "yes"

    server = FakeGoodDataServer(streams=[ASKS_BACK, ASKS_BACK, "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, clarification=ClarificationPolicy(max_rounds=1, auto_answer=answer_yes))
        with pytest.raises(ClarificationLimit):
            await agent.ask("q", thread="t")
    assert sent_texts(server) == ["q", "yes"]
    assert len(replies) == 1
    first, second = (p.body["params"]["message"].get("contextId") for p in server.posts)
    assert first is None and second is not None


async def test_auto_answer_continues_the_conversation_without_a_thread() -> None:
    server = FakeGoodDataServer(streams=[ASKS_BACK, "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http, clarification=ClarificationPolicy(auto_answer=lambda answer: "yes"))
        answer = await agent.ask("q")
    assert answer.state == "completed"
    assert server.posts[1].body["params"]["message"].get("contextId") is not None


def test_single_option_picks_only_an_unambiguous_option() -> None:
    def asking(*questions: ClarifyingQuestion) -> Answer:
        return Answer(state="input-required", questions=questions)

    assert single_option(asking(ClarifyingQuestion(text="Which?", options=("Revenue",)))) == "Revenue"
    assert single_option(asking(ClarifyingQuestion(text="Which?", options=("A", "B")))) is None
    two = (ClarifyingQuestion(text="1?", options=("A",)), ClarifyingQuestion(text="2?", options=("B",)))
    assert single_option(asking(*two)) is None
    assert single_option(asking()) is None
