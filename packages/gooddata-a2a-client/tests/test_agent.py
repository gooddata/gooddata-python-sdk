# (C) 2026 GoodData Corporation
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from gooddata_a2a_client import (
    A2ANotEnabled,
    AgentConfig,
    AuthRejected,
    ConfigError,
    Final,
    GoodDataAgent,
    GoodDataAgentError,
    InMemoryStore,
    MappingUserResolver,
    PerUserJwt,
    Progress,
    RedisStore,
    StaticToken,
    StreamClosed,
    TransientError,
    TurnFailed,
    WritePolicy,
)
from gooddata_a2a_client._http import USER_AGENT, new_trace, shared_trace
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.readers import default_registry
from gooddata_a2a_client.testing import FakeGoodDataServer, FakeRedis
from gooddata_a2a_client.testing.fake_server import CardMode
from pydantic import BaseModel, JsonValue

from tests.conftest import KeyPair

pytestmark = pytest.mark.anyio

TITLES = {"metric/net_sales": "Net Sales"}


def make(server: FakeGoodDataServer, http: Any, **kwargs: Any) -> GoodDataAgent:
    no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, agent="a", retry=no_wait)
    return GoodDataAgent(config, http=http, **kwargs)


def context_ids(server: FakeGoodDataServer) -> list[str | None]:
    return [p.body["params"]["message"].get("contextId") for p in server.posts]


@pytest.mark.parametrize("card", ["dual", "v03"])
async def test_ask_returns_the_answer_with_titles_and_charts(card: CardMode) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], card=card, titles=TITLES)
    async with server.client() as http:
        answer = await make(server, http).ask("Top 5 products")
    assert answer.state == "completed"
    assert "Net Sales" in answer.text
    assert "{metric/" not in answer.text
    assert answer.charts[0].formatted_rows[0] == ("$8.3 M",)
    assert answer.provenance is not None
    assert answer.provenance.protocol_version == ("1.0" if card == "dual" else "0.3")
    assert answer.provenance.agent_id == "a"
    assert all(r.authorization == "Bearer tok" for r in server.requests)


async def test_a_thread_continues_its_conversation_until_forgotten() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "search_results"])
    async with server.client() as http:
        agent = make(server, http)
        first = await agent.ask("Top 5", thread="t1")
        await agent.ask("And the bottom 3?", thread="t1")
        await agent.forget("t1")
        await agent.ask("Which metrics?", thread="t1")
    assert first.context_id
    assert context_ids(server) == [None, first.context_id, None]


async def test_no_thread_means_no_conversation() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http)
        await agent.ask("Top 5")
        await agent.ask("And the bottom 3?")
    assert context_ids(server) == [None, None]


async def test_two_users_on_one_thread_keep_separate_conversations(rsa_keypair: KeyPair) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "search_results"])
    users = MappingUserResolver({"jane@example.com": "jane", "joe@example.com": "joe"})
    auth = PerUserJwt(kid="k", private_key=rsa_keypair.private_pem, users=users)
    async with server.client() as http:
        agent = make(server, http, auth=auth)
        jane = await agent.ask("Top 5", thread="shared", user="jane@example.com")
        await agent.ask("Top 5", thread="shared", user="joe@example.com")
        await agent.ask("And the bottom 3?", thread="shared", user="jane@example.com")
    assert context_ids(server) == [None, None, jane.context_id]
    assert len({p.authorization for p in server.posts[:2]}) == 2


async def test_with_a_static_token_the_callers_user_still_separates_conversations() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "search_results"])
    async with server.client() as http:
        agent = make(server, http)
        await agent.ask("Top 5", thread="shared", user="jane")
        await agent.ask("Top 5", thread="shared", user="joe")
    assert context_ids(server) == [None, None]


async def test_a_second_agent_on_the_same_redis_continues_the_conversation() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    redis = FakeRedis()
    async with server.client() as http:
        first = await make(server, http, store=RedisStore(client=redis)).ask("Top 5", thread="t1")
        await make(server, http, store=RedisStore(client=redis)).ask("And the bottom 3?", thread="t1")
    assert context_ids(server) == [None, first.context_id]


async def test_stream_yields_progress_then_one_final() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with server.client() as http:
        events = [e async for e in make(server, http).stream("Top 5")]
    assert any(isinstance(e, Progress) for e in events)
    assert isinstance(events[-1], Final)
    assert sum(isinstance(e, Final) for e in events) == 1


@pytest.mark.parametrize(
    ("server_kwargs", "error"),
    [
        ({"card": "unauthorized"}, AuthRejected),
        ({"card": "flag_off"}, A2ANotEnabled),
        ({"streams": ["closed_before_terminal"]}, StreamClosed),
        ({"streams": ["failed"], "post_failures": [503, 503, 503]}, TransientError),
        ({"streams": ["failed"]}, TurnFailed),
    ],
)
async def test_safe_turns_answer_with_the_error_instead_of_raising(
    server_kwargs: dict[str, Any], error: type[GoodDataAgentError]
) -> None:
    raising = FakeGoodDataServer(**server_kwargs)
    async with raising.client() as http:
        with pytest.raises(error):
            await make(raising, http).ask("q")
    server = FakeGoodDataServer(**server_kwargs)
    async with server.client() as http:
        answer = await make(server, http).ask("q", safe=True)
    assert answer.state == "failed"
    assert answer.error is not None
    assert answer.error.code == error.__name__
    assert answer.text
    assert "tok" not in answer.text


async def test_safe_failed_turn_keeps_gooddatas_explanation() -> None:
    server = FakeGoodDataServer(streams=["failed"])
    async with server.client() as http:
        answer = await make(server, http).ask("q", safe=True)
    assert answer.text == "I could not run the query for this question."
    assert answer.provenance is not None


async def test_safe_stream_ends_with_a_final_after_a_failure() -> None:
    server = FakeGoodDataServer(streams=["closed_before_terminal"])
    async with server.client() as http:
        events = [e async for e in make(server, http).stream("q", safe=True)]
    assert isinstance(events[-1], Final)
    assert events[-1].answer.error is not None
    assert sum(isinstance(e, Final) for e in events) == 1


async def test_a_workspace_is_required() -> None:
    server = FakeGoodDataServer(streams=["failed"])
    async with server.client() as http:
        agent = GoodDataAgent(AgentConfig(host=server.host, token="tok"), http=http)
        with pytest.raises(ConfigError, match="workspace"):
            await agent.ask("q")
        answer = await agent.ask("q", safe=True)
    assert answer.error is not None
    assert answer.error.code == "ConfigError"


async def test_failed_turns_still_remember_the_conversation() -> None:
    server = FakeGoodDataServer(streams=["failed", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http)
        failed = await agent.ask("q", thread="t", safe=True)
        await agent.ask("again", thread="t")
    assert failed.context_id
    assert context_ids(server) == [None, failed.context_id]


async def test_agent_readers_stay_on_the_agent() -> None:
    class Drivers(BaseModel):
        parts: int

    def read(parts: tuple[JsonValue, ...]) -> Drivers:
        return Drivers(parts=len(parts))

    server = FakeGoodDataServer(streams=["suggestions_and_unknown"])
    async with server.client() as http:
        agent = make(server, http)
        agent.register_reader("key-driver-analysis", read)
        answer = await agent.ask("q")
    assert answer.extra("key-driver-analysis") == Drivers(parts=1)
    assert "key-driver-analysis" not in default_registry


async def test_card_from_env_and_closing() -> None:
    server = FakeGoodDataServer()
    environ = {"GOODDATA_HOST": server.host, "GOODDATA_TOKEN": "tok", "GOODDATA_WORKSPACE": server.workspace}
    async with server.client() as http:
        async with GoodDataAgent.from_env(environ, http=http, agent="a") as agent:
            resolved = await agent.card()
        assert not http.is_closed
    assert resolved.protocol_version == "1.0"
    assert resolved.endpoint == server.endpoint("a")

    owned = GoodDataAgent(AgentConfig(host=server.host, token="tok"))
    async with owned:
        pass
    assert owned._http.is_closed


def test_the_factories_pass_a_write_policy_to_the_agent(tmp_path: Path) -> None:
    environ = {"GOODDATA_HOST": "https://gd.example.com", "GOODDATA_TOKEN": "tok"}
    with pytest.raises(ConfigError, match="guarded write policy"):
        GoodDataAgent.from_env(environ).openai_tool()
    GoodDataAgent.from_env(environ, write=WritePolicy(read_only=True)).openai_tool()
    profiles = tmp_path / "profiles.yaml"
    profiles.write_text("default_profile: dev\nprofiles:\n  dev:\n    host: https://gd.example.com\n    token: tok\n")
    agent = GoodDataAgent.create_from_profile(
        "dev", profiles_path=profiles, environ={}, write=WritePolicy(read_only=True)
    )
    agent.anthropic_tool()


async def test_a_custom_store_and_auth_are_used() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    store = InMemoryStore()
    async with server.client() as http:
        await make(server, http, store=store, auth=StaticToken("other")).ask("q", thread="t")
    assert len(store) == 1
    assert server.posts[0].authorization == "Bearer other"


async def test_every_request_names_the_client_and_the_turn_sends_a_traceparent() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], titles=TITLES)
    async with server.client() as http:
        answer = await make(server, http).ask("Top 5 products")
    assert {r.headers.get("user-agent") for r in server.requests} == {USER_AGENT}
    assert answer.provenance is not None
    assert server.posts[0].headers.get("traceparent", "").split("-")[1] == answer.provenance.trace_id


def trace_parts(server: FakeGoodDataServer) -> list[tuple[str, str]]:
    parts = [p.headers["traceparent"].split("-") for p in server.posts]
    return [(trace, span) for _, trace, span, _ in parts]


async def test_turns_in_a_shared_trace_join_it_with_their_own_span_ids() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "search_results"])
    async with server.client() as http:
        agent = make(server, http)
        with shared_trace() as trace_id:
            first = await agent.ask("q1")
            second = await agent.ask("q2")
    (trace_a, span_a), (trace_b, span_b) = trace_parts(server)
    assert trace_a == trace_b == trace_id
    assert span_a != span_b
    assert first.provenance is not None and second.provenance is not None
    assert first.provenance.trace_id == second.provenance.trace_id == trace_id


async def test_turns_outside_a_shared_trace_each_start_their_own() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "search_results"])
    async with server.client() as http:
        agent = make(server, http)
        await agent.ask("q1")
        await agent.ask("q2")
    (trace_a, _), (trace_b, _) = trace_parts(server)
    assert trace_a != trace_b


def test_a_trace_context_from_instrumentation_wins_and_nested_shared_traces_keep_the_outer_id() -> None:
    trace_id, traceparent = new_trace(("a" * 32, "b" * 16))
    assert (trace_id, traceparent) == ("a" * 32, f"00-{'a' * 32}-{'b' * 16}-01")
    with shared_trace() as outer, shared_trace() as inner:
        assert inner == outer
        assert new_trace()[0] == outer
    assert new_trace()[0] != outer


async def test_a_conversation_is_put_back_only_into_an_empty_key_and_only_while_fresh() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    async with server.client() as http:
        agent = make(server, http)
        key = await agent._thread_key("t", user="jane", workspace=None, agent=None)
        assert await agent._saved(key) is None
        first = await agent.ask("Top 5", thread="t", user="jane")
        saved = await agent._saved(key)
        assert saved is not None
        assert saved.context_id == first.context_id
        assert await agent._restore(key, saved) is False
        await agent.forget("t", user="jane")
        assert await agent._restore(key, saved.model_copy(update={"updated_at": 1.0})) is False
        assert await agent._restore(key, saved) is True
        await agent.ask("And the bottom 3?", thread="t", user="jane")
        # Another user on the same thread has a key of their own.
        assert await agent._thread_key("t", user="joe", workspace=None, agent=None) != key
    assert context_ids(server) == [None, first.context_id]


# What GoodData's error responses and an artifact may quote: the user's question.
QUESTION = "Why did revenue fall 12% in Q3?"


@dataclass
class QuotingServer(FakeGoodDataServer):
    """Refuses every question with a response body that quotes it: 503 first, which is retried, then 400."""

    def _post(self, request: httpx.Request, body: Any) -> httpx.Response:
        status = 503 if len(self.posts) == 1 else 400
        return httpx.Response(status, json={"title": "Refused", "detail": f"Cannot answer {QUESTION!r}"})


async def test_logs_never_quote_gooddatas_response(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        server = QuotingServer()
        async with server.client() as http:
            with pytest.raises(GoodDataAgentError) as info:
                await make(server, http).ask(QUESTION)
        server = QuotingServer()
        async with server.client() as http:
            answer = await make(server, http).ask(QUESTION, safe=True)

    # The response stays on the error for the caller, and out of every log line.
    assert QUESTION in (info.value.detail or "")
    assert answer.error is not None
    assert "Retrying the turn" in caplog.text
    assert "A2A turn failed: trace=" in caplog.text
    assert f"Turn failed ({answer.error.code})" in caplog.text
    assert "12%" not in caplog.text


async def test_a_failing_reader_is_logged_without_its_message(caplog: pytest.LogCaptureFixture) -> None:
    def read(parts: tuple[JsonValue, ...]) -> BaseModel:
        raise ValueError(f"cannot read the drivers of {QUESTION!r}")

    server = FakeGoodDataServer(streams=["suggestions_and_unknown"])
    with caplog.at_level(logging.DEBUG):
        async with server.client() as http:
            agent = make(server, http)
            agent.register_reader("key-driver-analysis", read)
            answer = await agent.ask("q")

    assert [u.name for u in answer.unhandled] == ["key-driver-analysis"]
    assert "The reader for 'key-driver-analysis' failed: ValueError" in caplog.text
    assert "12%" not in caplog.text
