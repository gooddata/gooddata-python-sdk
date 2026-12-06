# (C) 2026 GoodData Corporation
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from gooddata_a2a_client import (
    AgentConfig,
    AuthRejected,
    ConfigError,
    GoodDataAgent,
    MappingUserResolver,
    PerUserJwt,
    ProtocolError,
    TransientError,
)
from gooddata_a2a_client.rest import entity_client
from gooddata_a2a_client.store import conversation_key

from tests.conftest import KeyPair

pytestmark = pytest.mark.anyio

HOST = "https://example.gooddata.com"


def agent_with(handler: Callable[[httpx.Request], httpx.Response], **kwargs: Any) -> GoodDataAgent:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GoodDataAgent(AgentConfig(host=HOST, token="tok", workspace="ws"), http=http, **kwargs)


def page(items: list[dict[str, Any]], following: str | None = None) -> httpx.Response:
    links = {"self": "x"} | ({"next": following} if following else {})
    return httpx.Response(200, json={"data": items, "links": links})


async def test_list_follows_next_links_on_the_host_with_the_users_credential() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("page") == "0":
            return page([{"id": "a"}, {"id": "b"}], f"{HOST}/api/v1/entities/workspaces?page=1&size=2")
        return page([{"id": "c"}])

    agent = agent_with(handler)
    items = await entity_client(agent).list_all("/api/v1/entities/workspaces", page_size=2)
    assert [item["id"] for item in items] == ["a", "b", "c"]
    assert [r.url.params["page"] for r in seen] == ["0", "1"]
    assert all(r.headers["authorization"] == "Bearer tok" for r in seen)
    assert seen[0].headers["accept"] == "application/vnd.gooddata.api+json"


async def test_list_never_follows_a_link_to_another_host_and_stops_at_max_items() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return page([{"id": "a"}, {"id": "b"}], "https://elsewhere.example.com/steal")

    agent = agent_with(handler)
    assert len(await entity_client(agent).list_all("/api/v1/entities/workspaces", page_size=2)) == 2
    assert len(seen) == 1
    assert len(await entity_client(agent).list_all("/api/v1/entities/workspaces", max_items=1)) == 1


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(401), AuthRejected),
        (httpx.Response(403), AuthRejected),
        (httpx.Response(404), ConfigError),
        (httpx.Response(429), TransientError),
        (httpx.Response(503), TransientError),
        (httpx.Response(200, text="<html>"), ProtocolError),
        (httpx.Response(200, json=[1]), ProtocolError),
        (httpx.Response(200, json={"data": "x"}), ProtocolError),
    ],
)
async def test_errors_map_to_the_packages_errors(response: httpx.Response, error: type[Exception]) -> None:
    agent = agent_with(lambda request: response)
    with pytest.raises(error):
        await entity_client(agent).list_all("/api/v1/entities/workspaces")


async def test_a_refused_connection_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(TransientError):
        await entity_client(agent_with(handler)).get("/api/v1/entities/workspaces/ws")


async def test_each_call_signs_with_its_own_users_jwt(rsa_keypair: KeyPair) -> None:
    subjects: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        subjects.append(request.headers["authorization"])
        return httpx.Response(200, json={"data": {"id": "ws"}})

    auth = PerUserJwt(
        private_key=rsa_keypair.private_pem,
        kid="k",
        users=MappingUserResolver({"jane@example.com": "jane", "joe@example.com": "joe"}),
    )
    agent = agent_with(handler, auth=auth)
    await entity_client(agent).get("/api/v1/entities/workspaces/ws", user="jane@example.com")
    await entity_client(agent).get("/api/v1/entities/workspaces/ws", user="joe@example.com")
    assert subjects[0] != subjects[1]


async def test_conversation_user_is_the_user_part_of_the_conversation_key(rsa_keypair: KeyPair) -> None:
    auth = PerUserJwt(
        private_key=rsa_keypair.private_pem, kid="k", users=MappingUserResolver({"jane@example.com": "jane"})
    )
    per_user = agent_with(lambda request: httpx.Response(500), auth=auth)
    assert await per_user.conversation_user("jane@example.com") == "jane"
    static = agent_with(lambda request: httpx.Response(500))
    assert await static.conversation_user("slack:U1") == "slack:U1"
    assert conversation_key(thread="t", workspace="ws", agent=None, user_id="jane") == conversation_key(
        thread="t", workspace="ws", agent=None, user_id=await per_user.conversation_user("jane@example.com")
    )


async def test_list_stops_at_a_short_page_although_gooddata_links_a_next_one() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("page", "next"))
        return page([{"id": "a"}], f"{HOST}/api/v1/entities/workspaces?page=1&size=2")

    assert len(await entity_client(agent_with(handler)).list_all("/api/v1/entities/workspaces", page_size=2)) == 1
    assert seen == ["0"]
