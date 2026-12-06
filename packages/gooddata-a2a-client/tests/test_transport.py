# (C) 2026 GoodData Corporation
import asyncio
from collections.abc import Sequence

import httpx
import pytest
from a2a.utils.errors import InternalError, MethodNotFoundError
from gooddata_a2a_client import (
    AgentNotFound,
    AuthRejected,
    Credential,
    GoodDataAgentError,
    ProtocolError,
    TransientError,
    TurnTimeout,
)
from gooddata_a2a_client._wire import TaskFolder, WireEvent
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.discovery import Discovery, ResolvedAgent
from gooddata_a2a_client.testing import FakeGoodDataServer
from gooddata_a2a_client.testing.fake_server import CardMode, Failure
from gooddata_a2a_client.transport import A2ATransport, map_a2a_error
from pydantic import SecretStr

pytestmark = pytest.mark.anyio


def credential(token: str) -> Credential:
    return Credential(token=SecretStr(token))


class Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


async def run(
    server: FakeGoodDataServer,
    *,
    token: str = "tok",
    context_id: str | None = None,
    retry: RetryPolicy | None = None,
    sleeps: Sleeps | None = None,
) -> list[WireEvent]:
    async with server.client() as http:
        agent = await Discovery(http).resolve(server.endpoint("a"), credential(token))
        transport = A2ATransport(http, retry=retry, sleep=sleeps or Sleeps(), jitter=lambda: 0.0)
        return [
            e async for e in transport.stream(agent, question="q", credential=credential(token), context_id=context_id)
        ]


@pytest.mark.parametrize("card", ["dual", "v03"])
async def test_stream_yields_canonical_events_with_the_callers_token(card: CardMode) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], card=card)
    events = await run(server, token="jane-token", context_id="ctx-1")
    folder = TaskFolder()
    for event in events:
        folder.apply(event)
    assert folder.state == "completed"
    assert server.posts[0].authorization == "Bearer jane-token"
    assert server.posts[0].body["params"]["message"]["contextId"] == "ctx-1"


async def test_interleaved_users_on_one_transport_keep_their_own_tokens() -> None:
    server = FakeGoodDataServer(streams=["search_results"] * 20)
    async with server.client() as http:
        discovery = Discovery(http)
        transport = A2ATransport(http)

        async def ask(user: str) -> None:
            agent: ResolvedAgent = await discovery.resolve(server.endpoint("a"), credential(f"token-{user}"))
            question = f"from {user}"
            async for _ in transport.stream(agent, question=question, credential=credential(f"token-{user}")):
                pass

        await asyncio.gather(*(ask(f"u{i % 5}") for i in range(20)))
    for post in server.posts:
        user = post.body["params"]["message"]["parts"][0]["text"].removeprefix("from ")
        assert post.authorization == f"Bearer token-{user}"


@pytest.mark.parametrize(
    ("failures", "retries"),
    [([503, 503], [0.5, 1.0]), ([429], [0.5]), ([503, httpx.ConnectError], [0.5, 1.0])],
)
async def test_transient_failures_before_the_stream_are_retried(
    failures: Sequence[Failure], retries: list[float]
) -> None:
    server = FakeGoodDataServer(streams=["failed"], post_failures=failures)
    sleeps = Sleeps()
    events = await run(server, sleeps=sleeps)
    assert events[-1].state == "failed"
    assert sleeps.delays == retries
    assert len(server.posts) == len(failures) + 1


async def test_retries_stop_after_the_limit() -> None:
    server = FakeGoodDataServer(streams=["failed"], post_failures=[503, 503, 503])
    with pytest.raises(TransientError):
        await run(server)
    assert len(server.posts) == 3


async def test_retry_can_be_switched_off() -> None:
    server = FakeGoodDataServer(streams=["failed"], post_failures=[503])
    with pytest.raises(TransientError):
        await run(server, retry=RetryPolicy(enabled=False))
    assert len(server.posts) == 1


async def test_the_turn_keeps_the_http_client_timeouts() -> None:
    server = FakeGoodDataServer(streams=["failed"])
    timeouts: list[dict[str, float | None]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            timeouts.append(request.extensions["timeout"])
        return server.handle(request)

    timeout = httpx.Timeout(30.0, read=90.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=timeout) as http:
        agent = await Discovery(http).resolve(server.endpoint("a"), credential("tok"))
        transport = A2ATransport(http, sleep=Sleeps(), jitter=lambda: 0.0)
        [e async for e in transport.stream(agent, question="q", credential=credential("tok"))]
    assert timeouts == [timeout.as_dict()]


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (401, AuthRejected),
        (403, AuthRejected),
        (404, AgentNotFound),
        (400, ProtocolError),
        (502, TransientError),
        (504, TransientError),
        (httpx.ReadTimeout, TurnTimeout),
    ],
)
async def test_non_transient_failures_are_never_retried(failure: Failure, error: type[GoodDataAgentError]) -> None:
    server = FakeGoodDataServer(streams=["failed"], post_failures=[failure])
    with pytest.raises(error):
        await run(server)
    assert len(server.posts) == 1


async def test_json_rpc_internal_error_is_transient_and_not_retried() -> None:
    server = FakeGoodDataServer(streams=[])
    with pytest.raises(TransientError, match="no more recorded turns"):
        await run(server)
    assert len(server.posts) == 1


def test_other_json_rpc_errors_are_protocol_errors_with_a_short_detail() -> None:
    internal = map_a2a_error(InternalError("deadlock detected " + "SQL " * 1000))
    assert isinstance(internal, TransientError)
    assert internal.detail is not None
    assert len(internal.detail) < 400
    assert isinstance(map_a2a_error(MethodNotFoundError("nope")), ProtocolError)


def test_retry_delay_uses_backoff_jitter_and_retry_after() -> None:
    policy = RetryPolicy()
    assert [policy.delay(n) for n in (1, 2, 3, 4, 5)] == [0.5, 1.0, 2.0, 4.0, 4.0]
    assert policy.delay(1, jitter=1.0) == 0.625
    assert policy.delay(1, retry_after_s=2) == 2
    assert policy.delay(1, retry_after_s=60) == 4.0
