# (C) 2026 GoodData Corporation
from typing import Any

import pytest
from gooddata_a2a_client import AgentConfig, GoodDataAgent, StaticToken
from gooddata_a2a_client.discovery import WorkspaceDirectory, routing_description
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.testing import DirectoryEntry, FakeGoodDataServer, WorkspaceScenario

pytestmark = pytest.mark.anyio

SCENARIOS = {
    "sales": WorkspaceScenario(
        title="Sales",
        description="Orders and revenue",
        parent="tenant",
        datasets=(DirectoryEntry("orders", "Orders"), DirectoryEntry("customers", "Customers", "Who buys")),
        metrics=(
            DirectoryEntry("zeta", "Zeta"),
            DirectoryEntry("revenue", "Revenue", "Net revenue"),
            DirectoryEntry("alpha", "Alpha"),
        ),
        agents=({"id": "analyst", "name": "Analyst", "skills": ["visualization", "alert"], "isAvailableToAll": False},),
    ),
    "support": WorkspaceScenario(title="Support", metrics=(DirectoryEntry("tickets", "Tickets"),)),
}


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def agent_for(server: FakeGoodDataServer, http: Any) -> GoodDataAgent:
    config = AgentConfig(host=server.host, token="tok", workspace="sales")
    return GoodDataAgent(config, http=http, auth=StaticToken("tok"))


def listings(server: FakeGoodDataServer) -> int:
    return sum(1 for r in server.requests if r.path == "/api/v1/entities/workspaces")


async def test_each_profile_has_title_description_parent_and_top_objects_described_first() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS)
    async with server.client() as http:
        directory = WorkspaceDirectory(agent_for(server, http), top_n=2)
        sales, support = await directory.list()
    assert (sales.id, sales.title, sales.description, sales.parent_id) == (
        "sales",
        "Sales",
        "Orders and revenue",
        "tenant",
    )
    assert [d.title for d in sales.datasets] == ["Customers", "Orders"]
    assert [m.title for m in sales.metrics] == ["Revenue", "Alpha"]
    assert (
        sales.routing_description == "Sales: Orders and revenue. Datasets: Customers, Orders. Metrics: Revenue, Alpha"
    )
    assert (support.title, support.parent_id, support.agents) == ("Support", None, ())


async def test_users_get_their_own_directories_from_one_instance() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS, visible={"tok-b": ["support"]})
    async with server.client() as http:
        config = AgentConfig(host=server.host, token="tok", workspace="sales")
        jane = WorkspaceDirectory(GoodDataAgent(config, http=http))
        bob = WorkspaceDirectory(GoodDataAgent(config, http=http, auth=StaticToken("tok-b")))
        assert [w.id for w in await jane.list()] == ["sales", "support"]
        assert [w.id for w in await bob.list()] == ["support"]
        with pytest.raises(ConfigError):
            await bob.get("sales")


async def test_the_directory_is_cached_per_user_until_refresh_expiry_or_invalidation() -> None:
    clock = Clock()
    server = FakeGoodDataServer(scenarios=SCENARIOS)
    async with server.client() as http:
        directory = WorkspaceDirectory(agent_for(server, http), ttl_s=10, clock=clock)
        await directory.list(user="a")
        await directory.list(user="a")
        assert listings(server) == 1
        await directory.list(user="b")
        assert listings(server) == 2
        await directory.list(user="a", refresh=True)
        assert listings(server) == 3
        clock.now = 10
        await directory.list(user="a")
        assert listings(server) == 4
        await directory.list(user="b")
        assert listings(server) == 5
        await directory.invalidate(user="a")
        await directory.list(user="a")
        await directory.list(user="b")
        assert listings(server) == 6
        await directory.invalidate(everyone=True)
        await directory.list(user="b")
        assert listings(server) == 7


async def test_with_top_n_0_only_the_workspaces_are_read() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS)
    async with server.client() as http:
        profiles = await WorkspaceDirectory(agent_for(server, http), top_n=0).list()
    assert [(p.id, p.title, p.description) for p in profiles] == [
        ("sales", "Sales", "Orders and revenue"),
        ("support", "Support", ""),
    ]
    assert [r.path for r in server.requests] == ["/api/v1/entities/workspaces"]


async def test_the_cache_keeps_at_most_max_users_directories_dropping_the_least_recently_used() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS)
    async with server.client() as http:
        directory = WorkspaceDirectory(agent_for(server, http), top_n=0, max_users=2)
        for user in ("a", "b", "a", "c", "a", "b"):
            await directory.list(user=user)
    # a and b read; a hit; c read, dropping b; a hit; b read again
    assert listings(server) == 4


async def test_list_agents_maps_the_users_agents_with_their_skills() -> None:
    server = FakeGoodDataServer(scenarios=SCENARIOS)
    async with server.client() as http:
        directory = WorkspaceDirectory(agent_for(server, http), with_agents=True)
        (agent,) = await directory.list_agents("sales")
        listed = await directory.get("sales")
    assert (agent.id, agent.title, agent.skills, agent.available_to_all) == (
        "analyst",
        "Analyst",
        ("visualization", "alert"),
        False,
    )
    assert listed.agents == (agent,)


async def test_a_workspace_whose_model_cannot_be_read_stays_listed_by_name() -> None:
    server = FakeGoodDataServer(scenarios={"sales": WorkspaceScenario(title="Sales", model_readable=False)})
    async with server.client() as http:
        (sales,) = await WorkspaceDirectory(agent_for(server, http)).list()
    assert (sales.title, sales.datasets, sales.metrics, sales.routing_description) == ("Sales", (), (), "Sales")


async def test_a_workspace_whose_agents_cannot_be_listed_stays_listed_without_them() -> None:
    scenarios = {
        "sales": WorkspaceScenario(title="Sales", agents_readable=False),
        "support": WorkspaceScenario(title="Support", agents=({"id": "analyst", "name": "Analyst"},)),
    }
    server = FakeGoodDataServer(scenarios=scenarios)
    async with server.client() as http:
        sales, support = await WorkspaceDirectory(agent_for(server, http), with_agents=True).list()
    assert (sales.title, sales.agents) == ("Sales", ())
    assert [a.id for a in support.agents] == ["analyst"]


def test_the_routing_description_is_capped() -> None:
    assert len(routing_description("T", "x" * 1000, (), ())) == 600
    assert routing_description("T", "", (), ()) == "T"
