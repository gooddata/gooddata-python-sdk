# (C) 2026 GoodData Corporation
import logging

import httpx
import pytest
from gooddata_a2a_client import A2ANotEnabled, AgentNotFound, AuthRejected, ConfigError, Credential
from gooddata_a2a_client.config import ProtocolVersion
from gooddata_a2a_client.discovery import Discovery, endpoint_url
from gooddata_a2a_client.testing import DEFAULT_HOST, FakeGoodDataServer
from gooddata_a2a_client.testing.fake_server import CardMode
from pydantic import SecretStr

pytestmark = pytest.mark.anyio

CREDENTIAL = Credential(token=SecretStr("tok"))


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_endpoint_url() -> None:
    assert endpoint_url(DEFAULT_HOST, "demo") == f"{DEFAULT_HOST}/api/v1/ai/workspaces/demo/a2a"
    assert endpoint_url(DEFAULT_HOST, "demo", "data analyst") == (
        f"{DEFAULT_HOST}/api/v1/ai/workspaces/demo/a2a/agents/data%20analyst"
    )
    for workspace, agent in (("", None), ("demo", " ")):
        with pytest.raises(ConfigError):
            endpoint_url(DEFAULT_HOST, workspace, agent)


@pytest.mark.parametrize(
    ("card", "protocol", "expected"),
    [("dual", "auto", "1.0"), ("dual", "0.3", "0.3"), ("dual", "1.0", "1.0"), ("v03", "auto", "0.3")],
)
async def test_protocol_choice(card: CardMode, protocol: ProtocolVersion, expected: str) -> None:
    server = FakeGoodDataServer(card=card)
    async with server.client() as http:
        agent = await Discovery(http).resolve(server.endpoint("a"), CREDENTIAL, protocol)
    assert agent.protocol_version == expected
    assert not agent.fallback
    (interface,) = agent.card.supported_interfaces
    assert interface.url == server.endpoint("a")
    assert interface.protocol_version.startswith(expected)
    assert server.requests[0].authorization == "Bearer tok"


async def test_asking_for_1_0_from_a_0_3_agent_is_a_config_error() -> None:
    server = FakeGoodDataServer(card="v03")
    async with server.client() as http:
        with pytest.raises(ConfigError, match="1.0"):
            await Discovery(http).resolve(server.endpoint("a"), CREDENTIAL, "1.0")


async def test_configured_endpoint_wins_over_the_card_url() -> None:
    server = FakeGoodDataServer()
    proxied = "https://public.example.com/api/v1/ai/workspaces/demo/a2a/agents/a"

    def handler(request: httpx.Request) -> httpx.Response:
        return server.handle(request.__class__(request.method, server.endpoint("a"), headers=request.headers))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        agent = await Discovery(http).resolve(proxied, CREDENTIAL)
    assert agent.card.supported_interfaces[0].url == proxied


@pytest.mark.parametrize(
    ("card", "error"),
    [("unauthorized", AuthRejected), ("flag_off", A2ANotEnabled), ("not_found", AgentNotFound)],
)
async def test_card_errors_are_raised_not_masked(card: CardMode, error: type[Exception]) -> None:
    server = FakeGoodDataServer(card=card)
    async with server.client() as http:
        with pytest.raises(error):
            await Discovery(http).resolve(server.endpoint("a"), CREDENTIAL)


async def test_unreachable_card_falls_back_to_0_3_and_is_not_cached() -> None:
    server = FakeGoodDataServer(card="unreachable")
    async with server.client() as http:
        discovery = Discovery(http)
        agent = await discovery.resolve(server.endpoint("a"), CREDENTIAL)
        await discovery.resolve(server.endpoint("a"), CREDENTIAL)
    assert agent.fallback
    assert agent.protocol_version == "0.3"
    assert agent.card.supported_interfaces[0].protocol_version == "0.3.0"
    assert len(server.requests) == 2


async def test_connection_error_on_the_card_falls_back() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        agent = await Discovery(http).resolve(endpoint_url(DEFAULT_HOST, "demo", "a"), CREDENTIAL)
        with pytest.raises(ConfigError):
            await Discovery(http).resolve(endpoint_url(DEFAULT_HOST, "demo", "a"), CREDENTIAL, "1.0")
    assert agent.fallback


async def test_cards_are_cached_per_endpoint_until_the_ttl() -> None:
    server = FakeGoodDataServer()
    clock = Clock()
    async with server.client() as http:
        discovery = Discovery(http, cache_ttl_s=60, clock=clock)
        await discovery.resolve(server.endpoint("a"), CREDENTIAL)
        await discovery.resolve(server.endpoint("a"), CREDENTIAL)
        await discovery.resolve(server.endpoint("b"), CREDENTIAL)
        clock.now = 61
        await discovery.resolve(server.endpoint("a"), CREDENTIAL)
        discovery.forget()
        await discovery.resolve(server.endpoint("a"), CREDENTIAL)
    assert [r.path.rsplit("/", 1)[-1] for r in server.requests] == ["a", "b", "a", "a"]


async def test_default_agent_warns_once_per_endpoint(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeGoodDataServer()
    async with server.client() as http:
        discovery = Discovery(http)
        with caplog.at_level(logging.WARNING):
            await discovery.resolve(server.endpoint(), CREDENTIAL)
            await discovery.resolve(server.endpoint(), CREDENTIAL)
            await discovery.resolve(server.endpoint("pinned"), CREDENTIAL)
    assert len([r for r in caplog.records if "No agent id set" in r.getMessage()]) == 1


async def test_a_cached_card_is_never_served_to_another_caller() -> None:
    server = FakeGoodDataServer()
    jane = Credential(token=SecretStr("jane-token"), user_id="jane")
    joe = Credential(token=SecretStr("joe-token"), user_id="joe")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == "Bearer joe-token":
            return httpx.Response(403, json={"status": 403})
        return server.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        discovery = Discovery(http)
        await discovery.resolve(server.endpoint("a"), jane)
        await discovery.resolve(server.endpoint("a"), jane)
        # Joe has no access: the card jane fetched must not answer for him.
        with pytest.raises(AuthRejected):
            await discovery.resolve(server.endpoint("a"), joe)
        # Static tokens without a user id are told apart by the token itself.
        await discovery.resolve(server.endpoint("a"), CREDENTIAL)
        await discovery.resolve(server.endpoint("a"), Credential(token=SecretStr("other")))
        discovery.forget(server.endpoint("a"))
        await discovery.resolve(server.endpoint("a"), jane)
    assert [r.authorization for r in server.requests] == [
        "Bearer jane-token",
        "Bearer tok",
        "Bearer other",
        "Bearer jane-token",
    ]
