# (C) 2026 GoodData Corporation
import threading
from typing import Any

import pytest
from gooddata_a2a_client import AgentConfig, AuthRejected, ConfigError, Final, GoodDataAgentSync, Progress
from gooddata_a2a_client.testing import FakeGoodDataServer


def make(server: FakeGoodDataServer, **kwargs: Any) -> GoodDataAgentSync:
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, agent="a")
    return GoodDataAgentSync(config, http=server.client(), **kwargs)


def worker_threads() -> int:
    return sum(t.name == "gooddata-a2a-client" for t in threading.enumerate())


def test_ask_blocks_and_continues_the_thread() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], titles={"metric/net_sales": "Net Sales"})
    with make(server) as agent:
        first = agent.ask("Top 5", thread="t")
        agent.ask("And the bottom 3?", thread="t")
        assert agent.card().protocol_version == "1.0"
        agent.forget("t")
    assert "Net Sales" in first.text
    assert first.charts[0].row_count == 5
    assert server.posts[1].body["params"]["message"]["contextId"] == first.context_id


def test_stream_yields_events_and_one_final() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    with make(server) as agent:
        events = list(agent.stream("Top 5"))
    assert any(isinstance(e, Progress) for e in events)
    assert isinstance(events[-1], Final)
    assert sum(isinstance(e, Final) for e in events) == 1


def test_leaving_the_stream_early_cancels_the_turn_and_the_agent_keeps_working() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    with make(server) as agent:
        for _ in agent.stream("Top 5"):
            break
        assert agent.ask("And the bottom 3?").state == "completed"


def test_errors_raise_unless_safe() -> None:
    server = FakeGoodDataServer(card="unauthorized")
    with make(server) as agent:
        with pytest.raises(AuthRejected):
            agent.ask("q")
        with pytest.raises(AuthRejected):
            list(agent.stream("q"))
        answer = agent.ask("q", safe=True)
    assert answer.error is not None
    assert answer.error.code == "AuthRejected"


@pytest.mark.anyio
async def test_works_inside_a_running_event_loop() -> None:
    server = FakeGoodDataServer(streams=["search_results"])
    with make(server) as agent:
        answer = agent.ask("Which metrics?")
    assert len(answer.objects) == 10


def test_close_stops_the_worker_and_is_idempotent() -> None:
    before = worker_threads()
    agent = make(FakeGoodDataServer())
    assert worker_threads() == before + 1
    agent.close()
    agent.close()
    assert worker_threads() == before
    with pytest.raises(RuntimeError, match="closed"):
        agent.ask("q")
    with pytest.raises(RuntimeError, match="closed"):
        list(agent.stream("q"))


def test_a_bad_configuration_fails_before_any_thread_starts() -> None:
    before = worker_threads()
    with pytest.raises(ConfigError):
        GoodDataAgentSync(AgentConfig(host="https://h"))
    assert worker_threads() == before


def test_from_env() -> None:
    server = FakeGoodDataServer(streams=["failed"])
    environ = {"GOODDATA_HOST": server.host, "GOODDATA_TOKEN": "tok", "GOODDATA_WORKSPACE": server.workspace}
    with GoodDataAgentSync.from_env(environ, http=server.client()) as agent:
        assert agent.config.workspace == server.workspace
        assert agent.ask("q", safe=True).state == "failed"
