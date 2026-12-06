# (C) 2026 GoodData Corporation
import httpx
import pytest
from gooddata_a2a_client import (
    AgentConfig,
    AuthRejected,
    BearerPassthrough,
    GoodDataAgent,
    IdentityContext,
    IdentityMissing,
    ProfileLookup,
    ProtocolError,
    TransientError,
)
from gooddata_a2a_client.testing import FakeGoodDataServer
from pydantic import SecretStr

pytestmark = pytest.mark.anyio

TOKENS = {"tok-jane": "jane", "tok-joe": "joe"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def profile_requests(server: FakeGoodDataServer) -> int:
    return sum(r.path == "/api/v1/profile" for r in server.requests)


async def test_the_user_id_is_looked_up_once_per_token_and_cached_by_its_hash() -> None:
    server = FakeGoodDataServer(profiles=TOKENS)
    lookup = ProfileLookup()
    async with server.client() as http:
        context = IdentityContext(http=http, host=server.host)
        assert await lookup.user_id(SecretStr("tok-jane"), context) == "jane"
        assert await lookup.user_id(SecretStr("tok-jane"), context) == "jane"
        assert await lookup.user_id(SecretStr("tok-joe"), context) == "joe"
    assert profile_requests(server) == 2
    assert "tok-jane" not in repr(vars(lookup))


async def test_a_cached_user_expires_and_the_least_recently_used_token_is_dropped() -> None:
    server = FakeGoodDataServer(profiles={**TOKENS, "tok-bob": "bob"})
    clock = Clock()
    lookup = ProfileLookup(ttl_s=60, max_entries=2, clock=clock)
    async with server.client() as http:
        context = IdentityContext(http=http, host=server.host)

        async def look_up(token: str) -> None:
            await lookup.user_id(SecretStr(token), context)

        await look_up("tok-jane")
        await look_up("tok-joe")
        await look_up("tok-jane")  # a hit makes jane the most recently used
        await look_up("tok-bob")  # so joe is dropped, not jane
        await look_up("tok-jane")
        assert profile_requests(server) == 3
        await look_up("tok-joe")
        assert profile_requests(server) == 4
        clock.now += 61
        await look_up("tok-joe")
        assert profile_requests(server) == 5


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(401), AuthRejected),
        (httpx.Response(503), TransientError),
        (httpx.Response(200, json={"organizationId": "org"}), ProtocolError),
        (httpx.Response(200, text="<html>"), ProtocolError),
    ],
)
async def test_lookup_failures_raise_and_are_not_cached(response: httpx.Response, error: type[Exception]) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return response

    lookup = ProfileLookup()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        context = IdentityContext(http=http, host="https://h")
        for _ in range(2):
            with pytest.raises(error):
                await lookup.user_id(SecretStr("tok"), context)
    assert calls == 2


def make(server: FakeGoodDataServer, auth: BearerPassthrough) -> GoodDataAgent:
    config = AgentConfig(host=server.host, token="unused", workspace=server.workspace, agent="a")
    return GoodDataAgent(config, auth=auth, http=server.client())


async def test_each_call_runs_with_the_users_own_token_asked_for_every_time() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"] * 3, profiles=TOKENS)
    asked: list[str | None] = []

    def token_from(user: str | None) -> str:
        asked.append(user)
        return {"jane@example.com": "tok-jane", "joe@example.com": "tok-joe"}[user or ""]

    async with make(server, BearerPassthrough(token_from)) as agent:
        await agent.ask("Top 5", user="jane@example.com")
        await agent.ask("Top 5", user="joe@example.com")
        await agent.ask("Top 5", user="jane@example.com")
    assert [p.authorization for p in server.posts] == ["Bearer tok-jane", "Bearer tok-joe", "Bearer tok-jane"]
    assert asked.count("jane@example.com") >= 2
    # The profile is looked up once per token, however many calls use it.
    assert profile_requests(server) == 2


async def test_conversations_are_kept_per_gooddata_user_from_the_profile() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"] * 2, profiles=TOKENS)

    async def token_from(user: str | None) -> SecretStr:
        return SecretStr("tok-jane")

    async with make(server, BearerPassthrough(token_from)) as agent:
        first = await agent.ask("Top 5", user="jane@portal", thread="t")
        # Another login of the same GoodData user continues the same conversation.
        await agent.ask("And the bottom 3?", user="jane@mobile", thread="t")
        saved = await agent._saved(await agent._thread_key("t", user="jane@mobile", workspace=None, agent=None))
    assert saved is not None
    assert saved.context_id == first.context_id


async def test_without_user_lookup_no_profile_is_requested() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], profiles=TOKENS)
    async with make(server, BearerPassthrough(lambda user: "tok-jane", resolve_user=False)) as agent:
        await agent.ask("Top 5", user="jane")
    assert profile_requests(server) == 0


@pytest.mark.parametrize("token", [None, "", "  "])
async def test_no_token_for_the_user_is_identity_missing(token: str | None) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    async with make(server, BearerPassthrough(lambda user: token)) as agent:
        with pytest.raises(IdentityMissing):
            await agent.ask("Top 5", user="jane")
    assert server.posts == []


async def test_a_token_gooddata_refuses_is_auth_rejected_before_the_question_is_sent() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], profiles=TOKENS)
    async with make(server, BearerPassthrough(lambda user: "tok-revoked")) as agent:
        with pytest.raises(AuthRejected):
            await agent.ask("Top 5", user="jane")
    assert server.posts == []


def test_descriptions_never_show_a_token() -> None:
    provider = BearerPassthrough(lambda user: "tok-secret")
    assert provider.describe() == "bearer passthrough"
    assert "tok-secret" not in repr(provider)
