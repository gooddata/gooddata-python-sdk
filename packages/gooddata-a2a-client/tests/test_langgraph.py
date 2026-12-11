# (C) 2026 GoodData Corporation
from typing import TYPE_CHECKING, Any

import pytest
from gooddata_a2a_client import ConfigError, IdentityMissing, WriteRefused
from gooddata_a2a_client.federation import FederatedAgent, RuleRouter, WorkspaceSet
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario

from tests.adapter_contract import READ_ONLY, make_agent

pytestmark = pytest.mark.anyio

graph_module = pytest.importorskip("langgraph.graph")
checkpoint = pytest.importorskip("langgraph.checkpoint.memory")
adapter = pytest.importorskip("gooddata_a2a_client.adapters.langgraph")
runnables = pytest.importorskip("langchain_core.runnables")

if TYPE_CHECKING:
    from gooddata_a2a_client.adapters.langgraph import GoodDataGraphState
else:
    GoodDataGraphState = adapter.GoodDataGraphState


class State(GoodDataGraphState, total=False):
    question: str
    asked_user: bool


def build_graph(node: Any, saver: Any) -> Any:
    graph = graph_module.StateGraph(State)
    graph.add_node("gooddata", node)
    graph.add_node("ask_user", lambda state: {"asked_user": True})
    graph.add_edge(graph_module.START, "gooddata")
    graph.add_conditional_edges(
        "gooddata", adapter.route_on_clarification, {"ask_user": "ask_user", "done": graph_module.END}
    )
    graph.add_edge("ask_user", graph_module.END)
    return graph.compile(checkpointer=saver)


def config(thread: str = "t", user: str | None = "jane") -> Any:
    return runnables.RunnableConfig(configurable={"thread_id": thread, "user": user})


def contexts(server: FakeGoodDataServer) -> list[str | None]:
    return [p.body["params"]["message"].get("contextId") for p in server.posts]


def only_copy(result: dict[str, Any]) -> dict[str, Any]:
    copies = result["gd_conversations"]
    assert len(copies) == 1
    return next(iter(copies.values()))


async def test_two_turns_keep_the_conversation_text_and_charts() -> None:
    server = FakeGoodDataServer(
        streams=["chart_follow_up", "chart_follow_up"], titles={"metric/net_sales": "Net Sales"}
    )
    graph = build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), checkpoint.InMemorySaver())
    first = await graph.ainvoke({"question": "Top 5"}, config=config())
    second = await graph.ainvoke({"question": "And the bottom 3?"}, config=config())
    assert "Net Sales" in first["gd_text"]
    assert first["gd_charts"][0]["row_count"] == 5
    assert only_copy(first)["context_id"] == contexts(server)[1]
    assert second["gd_pending"] is None
    assert second["gd_error"] is None
    assert contexts(server)[0] is None


async def test_after_a_restart_the_checkpoint_puts_the_conversation_back() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    saver = checkpoint.InMemorySaver()
    first = await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "Top 5"}, config=config()
    )
    # A new process: a new agent with an empty InMemoryStore, the same checkpointer.
    await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "And the bottom 3?"}, config=config()
    )
    assert contexts(server) == [None, only_copy(first)["context_id"]]


async def test_another_user_on_the_thread_never_gets_the_first_users_conversation() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"] * 3)
    saver = checkpoint.InMemorySaver()
    graph = build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver)
    jane = await graph.ainvoke({"question": "Top 5"}, config=config(user="jane"))
    joe = await graph.ainvoke({"question": "Top 5"}, config=config(user="joe"))
    assert contexts(server) == [None, None]
    assert len(joe["gd_conversations"]) == 2
    # After a restart each user continues their own conversation.
    await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "And the bottom 3?"}, config=config(user="jane")
    )
    assert contexts(server)[2] == only_copy(jane)["context_id"]


async def test_a_copy_older_than_the_ttl_or_unreadable_is_not_put_back() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"] * 3)
    saver = checkpoint.InMemorySaver()
    graph = build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver)
    first = await graph.ainvoke({"question": "Top 5"}, config=config())
    ((key, copy),) = first["gd_conversations"].items()
    graph.update_state(config(), {"gd_conversations": {key: {**copy, "updated_at": 1.0}}})
    await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "And the bottom 3?"}, config=config()
    )
    graph.update_state(config(), {"gd_conversations": {key: {"context_id": 5}}})
    await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "And the bottom 3?"}, config=config()
    )
    assert contexts(server) == [None, None, None]


async def test_a_proposed_change_survives_the_restart_and_its_go_ahead_is_still_refused() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    saver = checkpoint.InMemorySaver()
    proposed = await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "Alert me when net sales drop"}, config=config()
    )
    assert only_copy(proposed)["pending_write"]["kind"] == "alert"
    refused = await build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), saver).ainvoke(
        {"question": "yes, create it"}, config=config()
    )
    assert refused["gd_error"]["code"] == "WriteRefused"
    assert refused["gd_text"] == WriteRefused.default_message
    assert len(server.posts) == 1


async def test_a_question_back_routes_to_the_user() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal"])
    result = await build_graph(
        make_agent(server, write=READ_ONLY).as_langgraph_node(), checkpoint.InMemorySaver()
    ).ainvoke({"question": "Alert me"}, config=config())
    assert result["gd_pending"]["question"] == result["gd_text"]
    assert result["asked_user"] is True


async def test_progress_goes_to_the_custom_stream() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    graph = build_graph(make_agent(server, write=READ_ONLY).as_langgraph_node(), checkpoint.InMemorySaver())
    chunks = [c async for c in graph.astream({"question": "Top 5"}, config=config(), stream_mode="custom")]
    assert chunks
    assert all(set(c) == {"gooddata"} and c["gooddata"]["progress"] for c in chunks)


async def test_a_federated_node_attributes_its_charts() -> None:
    server = FakeGoodDataServer(
        scenarios={
            "sales": WorkspaceScenario(streams=["chart_follow_up"], title="Sales"),
            "support": WorkspaceScenario(streams=["search_results"], title="Support"),
        }
    )
    router = RuleRouter([(r"revenue", "sales"), (r"tickets", "support")], mode="all")
    target = FederatedAgent(
        make_agent(server, workspace="sales", write=READ_ONLY), WorkspaceSet.of("sales", "support"), router=router
    )
    result = await build_graph(target.as_langgraph_node(), checkpoint.InMemorySaver()).ainvoke(
        {"question": "revenue and tickets"}, config=config()
    )
    assert {c["workspace_id"] for c in result["gd_charts"]} == {"sales"}
    assert result["gd_conversations"] is None


async def test_a_node_needs_a_question_and_a_user() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    node = make_agent(server, write=READ_ONLY).as_langgraph_node()
    with pytest.raises(ConfigError, match="question"):
        await node(State(), config())
    with pytest.raises(IdentityMissing):
        await node(State(question="Top 5"), config(user=None))
    assert server.posts == []


def test_building_refuses_an_unguarded_agent_and_a_workspace_for_a_federated_one() -> None:
    server = FakeGoodDataServer(streams=[])
    with pytest.raises(ConfigError, match="allow_writes"):
        make_agent(server).as_langgraph_node()
    federated = FederatedAgent(make_agent(server, write=READ_ONLY), WorkspaceSet.of("sales"), router=RuleRouter([]))
    with pytest.raises(ConfigError, match="workspace"):
        federated.as_langgraph_node(workspace="sales")
