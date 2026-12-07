# (C) 2026 GoodData Corporation
import json

import httpx
import pytest
from gooddata_a2a_client import AgentConfig, GoodDataAgent
from gooddata_a2a_client.testing import (
    DEFAULT_HOST,
    DirectoryEntry,
    FakeGoodDataServer,
    WorkspaceScenario,
    load_stream,
    stream_names,
)
from gooddata_a2a_client.testing.fake_server import CardMode

pytestmark = pytest.mark.anyio

RECORDED = {"chart_follow_up", "input_required_prose_only", "search_results", "forecast_chart"}
DERIVED = {
    "chart_without_rows",
    "suggestions_and_unknown",
    "closed_before_terminal",
    "failed",
    "alert_proposal",
    "alert_proposal_closed",
}


def rpc(method: str, request_id: str = "1") -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {"message": {}}}


def sse_results(response: httpx.Response) -> list[dict]:
    return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]


def test_every_stream_exists_for_both_protocols() -> None:
    assert set(stream_names()) == RECORDED | DERIVED
    for name in stream_names():
        assert load_stream(name, "1.0")
        assert load_stream(name, "0.3")


async def test_card_is_served_from_the_endpoint_with_its_urls() -> None:
    server = FakeGoodDataServer()
    async with server.client() as http:
        card = (await http.get(server.endpoint("analyst"))).json()
    assert card["url"] == f"{DEFAULT_HOST}/api/v1/ai/workspaces/demo/a2a/agents/analyst"
    assert [i["protocolVersion"] for i in card["supportedInterfaces"]] == ["0.3.0", "1.0"]
    assert "{agentId}" in card["description"]


async def test_v03_card_has_no_supported_interfaces() -> None:
    server = FakeGoodDataServer(card="v03")
    async with server.client() as http:
        card = (await http.get(server.endpoint())).json()
    assert "supportedInterfaces" not in card
    assert card["protocolVersion"] == "0.3.0"


@pytest.mark.parametrize(
    ("card", "status"), [("unreachable", 503), ("flag_off", 400), ("unauthorized", 401), ("not_found", 404)]
)
async def test_card_failures(card: CardMode, status: int) -> None:
    server = FakeGoodDataServer(card=card)
    async with server.client() as http:
        response = await http.get(server.endpoint())
    assert response.status_code == status
    if card == "flag_off":
        assert "feature flag" in response.json()["detail"]


async def test_posts_replay_turns_in_order_with_the_request_id() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with server.client() as http:
        first = await http.post(
            server.endpoint(), json=rpc("SendStreamingMessage", "a"), headers={"A2A-Version": "1.0"}
        )
        second = await http.post(
            server.endpoint(), json=rpc("SendStreamingMessage", "b"), headers={"A2A-Version": "1.0"}
        )
        third = await http.post(
            server.endpoint(), json=rpc("SendStreamingMessage", "c"), headers={"A2A-Version": "1.0"}
        )

    assert first.headers["content-type"] == "text/event-stream"
    turns = load_stream("chart_follow_up", "1.0")
    assert [r["result"] for r in sse_results(first)] == list(turns[0].events)
    assert [r["result"] for r in sse_results(second)] == list(turns[1].events)
    assert {r["id"] for r in sse_results(first)} == {"a"}
    assert third.json()["error"]["message"] == "FakeGoodDataServer has no more recorded turns."


async def test_protocol_follows_the_header_and_wrong_method_is_refused() -> None:
    server = FakeGoodDataServer(streams=["failed"])
    async with server.client() as http:
        wrong = await http.post(server.endpoint(), json=rpc("SendStreamingMessage"))
        right = await http.post(server.endpoint(), json=rpc("message/stream"))
    assert wrong.json()["error"]["code"] == -32601
    assert sse_results(right)[-1]["result"]["status"]["state"] == "failed"


async def test_injected_post_failures_come_first() -> None:
    server = FakeGoodDataServer(streams=["failed"], post_failures=[503, httpx.ConnectError])
    async with server.client() as http:
        assert (await http.post(server.endpoint(), json=rpc("message/stream"))).status_code == 503
        with pytest.raises(httpx.ConnectError):
            await http.post(server.endpoint(), json=rpc("message/stream"))
        assert (await http.post(server.endpoint(), json=rpc("message/stream"))).status_code == 200


async def test_user_and_object_lookups() -> None:
    server = FakeGoodDataServer(users={"jane@acme.com": "jane"}, titles={"metric/net_sales": "Net Sales"})
    async with server.client(base_url=DEFAULT_HOST) as http:
        found = await http.get("/api/v1/entities/users", params={"filter": "email=='jane@acme.com'"})
        missing = await http.get("/api/v1/entities/users", params={"filter": "email=='joe@acme.com'"})
        metric = await http.get("/api/v1/entities/workspaces/demo/metrics/net_sales")
        unknown = await http.get("/api/v1/entities/workspaces/demo/metrics/gross")
    assert found.json()["data"] == [{"id": "jane", "type": "user", "attributes": {"email": "jane@acme.com"}}]
    assert missing.json()["data"] == []
    assert metric.json()["data"]["attributes"]["title"] == "Net Sales"
    assert unknown.status_code == 404


async def test_requests_are_recorded_with_headers_and_body() -> None:
    server = FakeGoodDataServer(streams=["failed"])
    async with server.client() as http:
        await http.post(server.endpoint(), json=rpc("message/stream"), headers={"Authorization": "Bearer t"})
    (post,) = server.posts
    assert post.authorization == "Bearer t"
    assert post.a2a_version is None
    assert post.body["method"] == "message/stream"


SCENARIOS = {
    "sales": WorkspaceScenario(
        streams=["chart_follow_up"],
        title="Sales",
        parent="tenant",
        metrics=(DirectoryEntry("revenue", "Revenue", "Net revenue"),),
        agents=({"id": "analyst", "name": "Analyst", "skills": ["visualization"]},),
    ),
    "support": WorkspaceScenario(streams=["search_results"], title="Support", delay_s=0.05),
}


async def test_scenario_workspaces_replay_their_own_streams_with_their_own_context_ids() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS, visible={"tok-b": ["support"]})
    async with server.client() as http:
        agent = GoodDataAgent(AgentConfig(host=server.host, token="tok", workspace="sales"), http=http)
        sales = await agent.ask("q", workspace="sales", thread="t")
        again = await agent.ask("q2", workspace="sales", thread="t")
        support = await agent.ask("q", workspace="support", thread="t")
    assert (sales.context_id, again.context_id, support.context_id) == ("ctx-sales-1", "ctx-sales-1", "ctx-support-1")
    assert len(server.posts_to("sales")) == 2
    assert server.max_in_flight == 1


async def test_scenario_directory_is_filtered_per_caller_and_links_a_next_page() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS, visible={"tok-b": ["support"]})
    async with server.client() as http:
        everyone = await http.get(
            f"{server.host}/api/v1/entities/workspaces",
            params={"include": "parent"},
            headers={"authorization": "Bearer tok"},
        )
        limited = await http.get(f"{server.host}/api/v1/entities/workspaces", headers={"authorization": "Bearer tok-b"})
        metrics = await http.get(
            f"{server.host}/api/v1/entities/workspaces/sales/metrics", headers={"authorization": "Bearer tok"}
        )
        refused = await http.get(
            f"{server.host}/api/v1/ai/workspaces/sales/agents", headers={"authorization": "Bearer tok-b"}
        )
    assert [w["id"] for w in everyone.json()["data"]] == ["sales", "support"]
    assert everyone.json()["included"][0]["id"] == "tenant"
    assert "next" in everyone.json()["links"]
    assert [w["id"] for w in limited.json()["data"]] == ["support"]
    assert metrics.json()["data"][0]["attributes"] == {"title": "Revenue", "description": "Net revenue"}
    assert refused.status_code == 403


async def test_scenario_workspaces_resolve_titles_from_the_server_and_their_own_listings() -> None:
    server = FakeGoodDataServer(
        scenarios=SCENARIOS, titles={"metric/net_sales": "Net Sales"}, visible={"tok-b": ["support"]}
    )
    async with server.client() as http:

        async def get(path: str, token: str = "tok") -> httpx.Response:
            return await http.get(f"{server.host}{path}", headers={"authorization": f"Bearer {token}"})

        shared = await get("/api/v1/entities/workspaces/support/metrics/net_sales")
        listed = await get("/api/v1/entities/workspaces/sales/metrics/revenue")
        not_listed = await get("/api/v1/entities/workspaces/support/metrics/revenue")
        unknown = await get("/api/v1/entities/workspaces/sales/metrics/gross")
        refused = await get("/api/v1/entities/workspaces/sales/metrics/net_sales", token="tok-b")
    assert shared.json()["data"]["attributes"]["title"] == "Net Sales"
    assert listed.json()["data"]["attributes"]["title"] == "Revenue"
    assert (not_listed.status_code, unknown.status_code, refused.status_code) == (404, 404, 403)
