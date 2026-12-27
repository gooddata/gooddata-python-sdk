# (C) 2026 GoodData Corporation
"""What this package relies on from a2a-sdk 1.x, checked against the fake server.

If an a2a-sdk upgrade breaks one of these, the transport needs to change with it.
"""

import asyncio
import uuid

import httpx
import pytest
from a2a.client import Client, ClientCallContext, ClientConfig, ClientFactory
from a2a.client.card_resolver import parse_agent_card
from a2a.types import Message, Part, Role, SendMessageRequest, StreamResponse, TaskState
from gooddata_a2a_client.testing import FakeGoodDataServer
from gooddata_a2a_client.testing.fake_server import CardMode

pytestmark = pytest.mark.anyio


async def sdk_client(server: FakeGoodDataServer, http: httpx.AsyncClient) -> Client:
    card = parse_agent_card((await http.get(server.endpoint())).json())
    return ClientFactory(ClientConfig(httpx_client=http, streaming=True)).create(card)


async def ask(client: Client, question: str, token: str, context_id: str | None = None) -> list[StreamResponse]:
    message = Message(role=Role.ROLE_USER, message_id=uuid.uuid4().hex, parts=[Part(text=question)])
    if context_id:
        message.context_id = context_id
    context = ClientCallContext(service_parameters={"Authorization": f"Bearer {token}"}, timeout=30)
    return [event async for event in client.send_message(SendMessageRequest(message=message), context=context)]


def final_state(events: list[StreamResponse]) -> int:
    return events[-1].status_update.status.state


def question_of(body: dict) -> str:
    return body["params"]["message"]["parts"][0]["text"]


@pytest.mark.parametrize(
    ("card", "version", "method"),
    [("dual", "1.0", "SendStreamingMessage"), ("v03", "0.3", "message/stream")],
)
async def test_card_decides_protocol_and_token_goes_per_call(card: CardMode, version: str, method: str) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], card=card)
    async with server.client() as http:
        client = await sdk_client(server, http)
        first = await ask(client, "top 5 products", "token-jane")
        context_id = first[-1].status_update.context_id
        second = await ask(client, "by month", "token-joe", context_id)

    assert final_state(first) == final_state(second) == TaskState.TASK_STATE_COMPLETED
    assert [p.a2a_version for p in server.posts] == [version, version]
    assert [p.body["method"] for p in server.posts] == [method, method]
    assert [p.authorization for p in server.posts] == ["Bearer token-jane", "Bearer token-joe"]
    assert "authorization" not in {k.lower() for k in http.headers}
    assert server.posts[1].body["params"]["message"]["contextId"] == context_id


async def test_concurrent_calls_on_one_client_never_mix_tokens() -> None:
    users = [f"user{i}" for i in range(5)]
    server = FakeGoodDataServer(streams=["search_results"] * 20)
    async with server.client() as http:
        client = await sdk_client(server, http)
        await asyncio.gather(*(ask(client, f"question for {users[i % 5]}", f"token-{users[i % 5]}") for i in range(20)))

    assert len(server.posts) == 20
    for post in server.posts:
        user = question_of(post.body).removeprefix("question for ")
        assert post.authorization == f"Bearer token-{user}"


async def test_input_required_arrives_as_a_status_update_with_text() -> None:
    server = FakeGoodDataServer(streams=["input_required_prose_only"])
    async with server.client() as http:
        events = await ask(await sdk_client(server, http), "top products by revenue", "t")
    last = events[-1].status_update.status
    assert last.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert "{metric/net_sales}" in last.message.parts[0].text
