# (C) 2026 GoodData Corporation
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any, Literal

import anyio
import jwt
import pytest
from gooddata_a2a_client import (
    ConfigError,
    GoodDataAgent,
    IdentityArgumentRejected,
    IdentityMissing,
    MappingUserResolver,
    PerUserJwt,
    ToolArgumentError,
    WritePolicy,
)
from gooddata_a2a_client.adapters._core import AskTarget, tool_spec
from gooddata_a2a_client.federation import FederatedAgent, RuleRouter, WorkspaceSet
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario
from pydantic import JsonValue

from tests.adapter_contract import READ_ONLY, AdapterContract, CallResult, make_agent
from tests.conftest import KeyPair

pytestmark = pytest.mark.anyio

mcp = pytest.importorskip("mcp")
adapter = pytest.importorskip("gooddata_a2a_client.adapters.mcp_server")
httpx2 = pytest.importorskip("httpx2")
streamable_http = pytest.importorskip("mcp.client.streamable_http")
auth_provider = pytest.importorskip("mcp.server.auth.provider")
auth_settings = pytest.importorskip("mcp.server.auth.settings")
mcpserver = pytest.importorskip("mcp.server.mcpserver")

# Stand-ins for what a host's auth puts in the request context, set before the client connects.
CALLER: ContextVar[str | None] = ContextVar("caller", default=None)
THREAD: ContextVar[str | None] = ContextVar("thread", default=None)
URL = "http://localhost:8000"


def federated(server: FakeGoodDataServer, *workspaces: str) -> FederatedAgent:
    return FederatedAgent(
        make_agent(server, write=READ_ONLY), WorkspaceSet.of(*workspaces), router=RuleRouter([], default=workspaces[0])
    )


def contexts(server: FakeGoodDataServer) -> list[str | None]:
    return [p.body["params"]["message"].get("contextId") for p in server.posts]


async def call(built: Any, name: str, arguments: Mapping[str, Any], **kwargs: Any) -> Any:
    async with mcp.Client(built) as client:
        return await client.call_tool(name, dict(arguments), **kwargs)


async def schemas(built: Any) -> dict[str, Any]:
    async with mcp.Client(built) as client:
        return {t.name: t.input_schema for t in (await client.list_tools()).tools}


def text(result: Any) -> str:
    return result.content[0].text


SUBJECTS = {"good": "jane@example.com", "joe": "joe@example.com"}


class Verifier:
    """Accepts two tokens, one per user, as an OAuth resource server's verifier would."""

    async def verify_token(self, token: str) -> Any:
        subject = SUBJECTS.get(token)
        if subject is None:
            return None
        return auth_provider.AccessToken(token=token, client_id="c", scopes=[], subject=subject)


def http_client(app: Any, token: str | None = "good", **headers: str) -> Any:
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=URL, headers=headers)


def http_app(target: GoodDataAgent, **options: Any) -> Any:
    settings = auth_settings.AuthSettings(
        issuer_url="https://auth.example.com", resource_server_url=f"{URL}/mcp", validate_token_resource=False
    )
    server = target.as_mcp_server(
        identity_from=adapter.verified_subject, token_verifier=Verifier(), auth=settings, **options
    )
    return server.streamable_http_app()


class TestMcpContract(AdapterContract):
    def build(self, target: AskTarget, *, allow_writes: bool = False) -> Any:
        assert isinstance(target, GoodDataAgent | FederatedAgent)
        return target.as_mcp_server(
            identity_from=lambda ctx: CALLER.get(), thread_from=lambda ctx: THREAD.get(), allow_writes=allow_writes
        )

    def schema(self, built: Any) -> Mapping[str, JsonValue]:
        return anyio.run(schemas, built)["ask_analytics"]

    async def call(
        self, built: Any, arguments: Mapping[str, JsonValue], *, user: str | None, thread: str | None
    ) -> CallResult:
        CALLER.set(user)
        THREAD.set(thread)
        result = await call(built, "ask_analytics", arguments)
        return CallResult(is_error=result.is_error, text=text(result), data=result.structured_content)


async def test_the_default_description_says_each_question_must_stand_on_its_own() -> None:
    agent = make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)

    async def descriptions(built: Any) -> dict[str, str | None]:
        async with mcp.Client(built) as client:
            return {t.name: t.description for t in (await client.list_tools()).tools}

    default = await descriptions(agent.as_mcp_server(identity_from=lambda ctx: "jane"))
    assert default["ask_analytics"] == adapter.ASK_DESCRIPTION
    assert "stand on its own" in adapter.ASK_DESCRIPTION
    assert "original question and the user's reply" in adapter.ASK_DESCRIPTION
    own = tool_spec(description="Ask GoodData.")
    assert (await descriptions(agent.as_mcp_server(identity_from=lambda ctx: "jane", spec=own)))[
        "ask_analytics"
    ] == "Ask GoodData."


async def test_the_server_offers_the_ask_tool_and_list_workspaces_and_nothing_else() -> None:
    agent = make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)
    single = await schemas(agent.as_mcp_server(identity_from=lambda ctx: "jane"))
    across = await schemas(
        federated(FakeGoodDataServer(streams=[]), "sales").as_mcp_server(identity_from=lambda ctx: "jane")
    )
    assert set(single) == set(across) == {"ask_analytics", "list_workspaces"}
    assert single["ask_analytics"] == across["ask_analytics"] == tool_spec().parameters
    assert single["list_workspaces"] == {"type": "object", "properties": {}, "additionalProperties": False}


@pytest.mark.parametrize("found", [None, ""])
async def test_no_verified_caller_is_an_error_result_and_nothing_is_sent(found: str | None) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    built = make_agent(server, write=READ_ONLY).as_mcp_server(identity_from=lambda ctx: found)
    asked = await call(built, "ask_analytics", {"question": "Top 5"})
    listed = await call(built, "list_workspaces", {})
    assert asked.is_error and listed.is_error
    assert IdentityMissing.default_message in text(asked)
    assert server.posts == []


async def test_identity_from_may_be_async() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])

    async def caller(ctx: Any) -> str:
        return "jane"

    result = await call(
        make_agent(server, write=READ_ONLY).as_mcp_server(identity_from=caller), "ask_analytics", {"question": "Top 5"}
    )
    assert not result.is_error
    assert len(server.posts) == 1


@pytest.mark.parametrize(
    ("tool", "arguments", "error"),
    [
        ("list_workspaces", {"user": "ceo@example.com"}, IdentityArgumentRejected),
        ("list_workspaces", {"filter": "sales"}, ToolArgumentError),
        ("ask_analytics", {"question": "Top 5", "workspace": "other"}, ToolArgumentError),
    ],
)
@pytest.mark.parametrize("across", [False, True])
async def test_an_undeclared_argument_is_refused_before_anything_is_sent(
    tool: str, arguments: dict[str, str], error: type[ToolArgumentError], across: bool
) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    target = federated(server, "sales") if across else make_agent(server, write=READ_ONLY)
    result = await call(target.as_mcp_server(identity_from=lambda ctx: "jane"), tool, arguments)
    assert result.is_error
    assert error.default_message in text(result)
    assert server.posts == []


@pytest.mark.parametrize(("interval_s", "shown"), [(0.0, 4), (3600.0, 1)])
async def test_progress_is_reported_at_the_configured_pace(interval_s: float, shown: int) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    built = make_agent(server, write=READ_ONLY).as_mcp_server(
        identity_from=lambda ctx: "jane", progress_interval_s=interval_s
    )
    seen: list[tuple[float, str | None]] = []

    async def progress(value: float, total: float | None, message: str | None) -> None:
        seen.append((value, message))

    result = await call(built, "ask_analytics", {"question": "Top 5"}, progress_callback=progress)
    assert not result.is_error
    assert len(seen) == shown
    assert [v for v, _ in seen] == list(range(1, shown + 1))
    assert seen[0][1] == "Using skills: Object search, Data visualization"


async def test_list_workspaces_shows_a_federated_targets_workspaces() -> None:
    target = federated(FakeGoodDataServer(streams=[]), "sales", "hr")
    result = await call(target.as_mcp_server(identity_from=lambda ctx: "jane"), "list_workspaces", {})
    assert not result.is_error
    assert [w["id"] for w in result.structured_content["workspaces"]] == ["sales", "hr"]


async def test_list_workspaces_shows_only_the_workspaces_goodata_lets_the_caller_open() -> None:
    server = FakeGoodDataServer(
        scenarios={
            "sales": WorkspaceScenario(title="Sales"),
            "support": WorkspaceScenario(title="Support"),
            "other": WorkspaceScenario(title="Other"),
        },
        visible={"tok": ["sales", "other"]},
    )
    built = make_agent(server, workspace="sales", write=READ_ONLY).as_mcp_server(identity_from=lambda ctx: "jane")
    result = await call(built, "list_workspaces", {})
    assert [w["id"] for w in result.structured_content["workspaces"]] == ["sales", "other"]
    assert "Sales (`sales`)" in text(result)
    assert "support" not in text(result)
    # Only ids, titles and descriptions are shown, so no workspace's datasets or metrics are read.
    assert [r.path for r in server.requests] == ["/api/v1/entities/workspaces"]


async def test_with_the_workspace_argument_the_model_names_the_workspace_as_written() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    built = make_agent(server, write=READ_ONLY).as_mcp_server(
        identity_from=lambda ctx: "jane", spec=tool_spec(workspace_arg=True)
    )
    assert "workspace" in (await schemas(built))["ask_analytics"]["properties"]
    await call(built, "ask_analytics", {"question": "Top 5", "workspace": "null"})
    asked = {r.path.split("/")[5] for r in server.requests if r.path.startswith("/api/v1/ai/workspaces/")}
    assert asked == {"null"}  # the string the middleware checked, not JSON-decoded to None


def test_only_a_gooddata_agent_or_a_federated_agent_can_be_served() -> None:
    class Wrapper:
        write_policy = WritePolicy(read_only=True)

        async def ask(self, question: str, **kwargs: Any) -> Any:
            raise AssertionError("never called")

    with pytest.raises(ConfigError, match="GoodDataAgent"):
        adapter.build_mcp_server(Wrapper(), identity_from=lambda ctx: "jane")


def test_a_federated_target_with_a_workspace_argument_is_refused() -> None:
    target = federated(FakeGoodDataServer(streams=[]), "sales")
    with pytest.raises(ConfigError, match="federated"):
        target.as_mcp_server(identity_from=lambda ctx: "jane", spec=tool_spec(workspace_arg=True))


async def test_over_http_the_user_is_the_verified_token_subject(rsa_keypair: KeyPair) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    users = MappingUserResolver({"jane@example.com": "jane", "joe@example.com": "joe"})
    auth = PerUserJwt(kid="k", private_key=rsa_keypair.private_pem, users=users)
    app = http_app(make_agent(server, auth=auth, write=READ_ONLY))
    async with app.router.lifespan_context(app):
        for token in ("good", "joe"):
            transport = streamable_http.streamable_http_client(f"{URL}/mcp", http_client=http_client(app, token))
            async with mcp.Client(transport) as client:
                assert not (await client.call_tool("ask_analytics", {"question": "Top 5"})).is_error
        async with http_client(app, token=None) as anonymous:
            refused = await anonymous.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert refused.status_code == 401
    signed = [(p.authorization or "").removeprefix("Bearer ") for p in server.posts]
    assert [jwt.decode(t, options={"verify_signature": False})["sub"] for t in signed] == ["jane", "joe"]


@pytest.mark.parametrize(("mode", "follows_up"), [("legacy", True), ("auto", False)])
async def test_over_http_a_session_continues_the_conversation_and_sessionless_calls_stand_alone(
    mode: str, follows_up: bool
) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    app = http_app(make_agent(server, write=READ_ONLY))
    async with app.router.lifespan_context(app):
        transport = streamable_http.streamable_http_client(f"{URL}/mcp", http_client=http_client(app))
        async with mcp.Client(transport, mode=mode) as client:
            await client.call_tool("ask_analytics", {"question": "Top 5"})
            await client.call_tool("ask_analytics", {"question": "And the bottom 3?"})
    assert (contexts(server)[1] is not None) is follows_up


async def test_a_session_id_the_client_makes_up_continues_nothing() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    app = http_app(make_agent(server, write=READ_ONLY))
    async with app.router.lifespan_context(app):
        for _ in range(2):
            made_up = http_client(app, **{"Mcp-Session-Id": "client-chosen"})
            async with mcp.Client(streamable_http.streamable_http_client(f"{URL}/mcp", http_client=made_up)) as client:
                await client.call_tool("ask_analytics", {"question": "Top 5"})
    assert contexts(server) == [None, None]


@pytest.mark.parametrize(("thread", "follows_up"), [(None, False), ("chat-1", True)])
async def test_stdio_asks_as_the_fixed_user_and_each_question_stands_alone_without_thread_from(
    monkeypatch: pytest.MonkeyPatch, thread: str | None, follows_up: bool
) -> None:
    served: list[Any] = []

    async def run_stdio(self: Any) -> None:
        served.append(self)

    monkeypatch.setattr(mcpserver.MCPServer, "run_stdio_async", run_stdio)
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    options: dict[str, Any] = {"thread_from": lambda ctx: thread} if thread else {}
    await make_agent(server, write=READ_ONLY).serve_mcp(transport="stdio", user="jane", **options)
    async with mcp.Client(served[0]) as client:
        await client.call_tool("ask_analytics", {"question": "Top 5"})
        await client.call_tool("ask_analytics", {"question": "And the bottom 3?"})
    assert (contexts(server)[1] is not None) is follows_up


@pytest.mark.parametrize(
    ("transport", "identity", "user"),
    [
        ("stdio", None, None),
        ("stdio", True, "jane"),
        ("streamable-http", None, None),
        ("streamable-http", True, "jane"),
    ],
)
async def test_serve_mcp_refuses_identity_that_does_not_fit_the_transport(
    transport: Literal["streamable-http", "stdio"], identity: bool | None, user: str | None
) -> None:
    agent = make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)
    identity_from = (lambda ctx: "jane") if identity else None
    with pytest.raises(ConfigError, match="identity_from|user="):
        await agent.serve_mcp(transport=transport, identity_from=identity_from, user=user)
