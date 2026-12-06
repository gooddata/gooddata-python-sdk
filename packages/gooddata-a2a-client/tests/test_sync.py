# (C) 2026 GoodData Corporation
import asyncio
import threading
from typing import Any

import httpx
import pytest
from gooddata_a2a_client import (
    AgentConfig,
    AuthRejected,
    ConfigError,
    Final,
    GoodDataAgentSync,
    Progress,
    WritePolicy,
)
from gooddata_a2a_client.federation import FederatedFinal, RuleRouter, WorkspaceSet
from gooddata_a2a_client.sync import FederatedAgentSync, WorkspaceDirectorySync
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario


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


@pytest.mark.parametrize("call", ["ask", "stream"])
def test_close_ends_calls_still_waiting_in_other_threads(call: str) -> None:
    server = FakeGoodDataServer()
    posted = threading.Event()

    async def hang_on_the_question(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.set()
            await asyncio.sleep(3600)
        return server.handle(request)

    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, agent="a")
    agent = GoodDataAgentSync(config, http=httpx.AsyncClient(transport=httpx.MockTransport(hang_on_the_question)))
    raised: list[BaseException] = []

    def waiting_caller() -> None:
        try:
            agent.ask("q") if call == "ask" else list(agent.stream("q"))
        except BaseException as error:
            raised.append(error)

    caller = threading.Thread(target=waiting_caller)
    caller.start()
    assert posted.wait(5)
    agent.close()
    caller.join(5)
    assert not caller.is_alive()
    assert [type(e) for e in raised] == [RuntimeError]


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


FEDERATION = {
    "sales": WorkspaceScenario(streams=["chart_follow_up"], title="Sales", parent="tenant"),
    "support": WorkspaceScenario(streams=["search_results"], title="Support", parent="tenant"),
}


def federated(agent: GoodDataAgentSync) -> FederatedAgentSync:
    router = RuleRouter([(r"revenue", "sales"), (r"tickets", "support")], mode="all")
    return FederatedAgentSync(agent, WorkspaceSet.of("sales", "support"), router=router)


def test_federated_and_directory_facades_share_the_agents_loop() -> None:
    server = FakeGoodDataServer(scenarios=FEDERATION)
    with make(server) as agent:
        answer = federated(agent).ask("revenue and tickets", thread="t")
        events = list(federated(agent).stream("revenue", thread="t2"))
        directory = WorkspaceDirectorySync(agent)
        assert [w.id for w in directory.list()] == ["sales", "support"]
        assert directory.get("sales").parent_id == "tenant"
        children = WorkspaceSet.children_of(directory.directory, "tenant")
        assert len(agent.run(children.resolve())) == 2
        federated(agent).forget("t")
    assert list(answer.answers_by_workspace) == ["sales", "support"]
    assert isinstance(events[-1], FederatedFinal)
    with pytest.raises(RuntimeError, match="closed"):
        federated(agent).ask("revenue")
    with pytest.raises(RuntimeError, match="closed"):
        directory.list()
    assert worker_threads() == 0


def test_federated_facade_works_inside_a_running_loop() -> None:
    server = FakeGoodDataServer(scenarios=FEDERATION)

    async def notebook_cell() -> list[str]:
        with make(server) as agent:
            return list(federated(agent).ask("tickets").answers_by_workspace)

    assert asyncio.run(notebook_cell()) == ["support"]


def test_the_sync_facades_expose_the_write_policy() -> None:
    guarded = WritePolicy(read_only=True)
    with make(FakeGoodDataServer(streams=[]), write=guarded) as agent:
        assert agent.write_policy is guarded
        assert federated(agent).write_policy is guarded
