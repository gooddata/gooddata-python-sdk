# (C) 2026 GoodData Corporation
import base64
import logging
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from gooddata_a2a_client import AgentConfig, MappingUserResolver, PerUserJwt, StaticToken
from gooddata_a2a_client.diagnostics import DoctorReport, doctor
from gooddata_a2a_client.testing import FakeGoodDataServer

from tests.conftest import KeyPair

pytestmark = pytest.mark.anyio

ORDER = ["host", "key", "user", "token", "workspace", "a2a_enabled", "llm_provider", "card", "agent", "smoke_turn"]
USERS = MappingUserResolver({"jane@example.com": "jane"})


def b64url(number: int) -> str:
    return base64.urlsafe_b64encode(number.to_bytes((number.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


def config(server: FakeGoodDataServer, **kwargs: Any) -> AgentConfig:
    return AgentConfig(host=server.host, token="admin-token", workspace=server.workspace, **kwargs)


async def run(server: FakeGoodDataServer, *, handler: Any = None, **kwargs: Any) -> DoctorReport:
    transport = httpx.MockTransport(handler or server.handle)
    cfg = kwargs.pop("cfg", None) or config(server, agent="a")
    async with httpx.AsyncClient(transport=transport) as http:
        return await doctor(cfg, http=http, **kwargs)


def summary(report: DoctorReport) -> list[tuple[str, str]]:
    return [(s.name, s.status) for s in report.steps]


def last(report: DoctorReport) -> tuple[str, str]:
    step = report.steps[-1]
    return step.name, step.status


async def test_static_token_setup_passes_with_per_user_steps_skipped() -> None:
    report = await run(FakeGoodDataServer(streams=["search_results"]))
    assert report.ok
    assert [s.name for s in report.steps] == ORDER
    assert summary(report)[1] == ("key", "skipped")
    assert report.protocol_version == "1.0"
    assert report.smoke_latency_ms is not None
    assert all(s.fix is None for s in report.steps)


async def test_per_user_setup_passes_when_the_registered_key_matches(rsa_keypair: KeyPair) -> None:
    n = b64url(rsa_keypair.public_key.public_numbers().n)
    server = FakeGoodDataServer(streams=["search_results"], jwks={"k1": n})
    auth = PerUserJwt(kid="k1", private_key=rsa_keypair.private_pem, users=USERS)
    report = await run(server, auth=auth, user="jane@example.com")
    assert report.ok, summary(report)
    assert "matches the private key" in report.steps[1].detail
    assert "jane" in report.steps[3].detail
    assert server.posts[0].authorization != "Bearer admin-token"


async def test_no_agent_id_is_a_skipped_step_with_advice(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        report = await run(FakeGoodDataServer(streams=["search_results"]), cfg=config(FakeGoodDataServer()))
    assert "No agent id set" not in caplog.text
    agent = next(s for s in report.steps if s.name == "agent")
    assert agent.status == "skipped"
    assert "GOODDATA_AGENT" in agent.detail
    assert report.ok


async def test_unreachable_or_wrong_host_stops_at_host() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def html(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})

    for handler in (refuse, html):
        report = await run(FakeGoodDataServer(), handler=handler)
        assert summary(report) == [("host", "failed")]
        assert report.steps[0].fix
        assert "GOODDATA_HOST" in report.steps[0].fix


@pytest.mark.parametrize(
    ("jwks", "status", "text"),
    [
        (None, "skipped", "admin"),
        ({}, "failed", "setup jwk register"),
        ({"k1": "AQAB"}, "failed", "matching private key"),
    ],
)
async def test_key_step(rsa_keypair: KeyPair, jwks: dict[str, str] | None, status: str, text: str) -> None:
    server = FakeGoodDataServer(streams=["search_results"], jwks=jwks)
    auth = PerUserJwt(kid="k1", private_key=rsa_keypair.private_pem, users=USERS)
    report = await run(server, auth=auth, user="jane@example.com")
    key = report.steps[1]
    assert (key.name, key.status) == ("key", status)
    assert text in (key.fix or key.detail)


async def test_a_signer_callback_is_checked_for_registration_only() -> None:
    def signer(claims: Mapping[str, Any], headers: Mapping[str, Any]) -> str:
        return "e30.e30.sig"

    server = FakeGoodDataServer(streams=["search_results"], jwks={"k1": "AQAB"})
    report = await run(server, auth=PerUserJwt(kid="k1", signer=signer, users=USERS), user="jane@example.com")
    assert report.steps[1].status == "ok"
    assert "not compared" in report.steps[1].detail


@pytest.mark.parametrize(("user", "fix"), [(None, "--as"), ("joe@example.com", "UserResolver")])
async def test_user_step(rsa_keypair: KeyPair, user: str | None, fix: str) -> None:
    auth = PerUserJwt(kid="k1", private_key=rsa_keypair.private_pem, users=USERS)
    report = await run(FakeGoodDataServer(), auth=auth, user=user)
    assert last(report) == ("user", "failed")
    assert fix in (report.steps[-1].fix or "")


async def test_no_credential_at_all_stops_at_user() -> None:
    server = FakeGoodDataServer()
    report = await run(server, cfg=config(server).model_copy(update={"token": None}))
    assert last(report) == ("user", "failed")


async def test_a_refused_token_stops_at_token() -> None:
    server = FakeGoodDataServer()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/profile" and request.headers.get("authorization") == "Bearer user-token":
            return httpx.Response(401, json={"status": 401})
        return server.handle(request)

    report = await run(server, handler=handler, auth=StaticToken("user-token"))
    assert last(report) == ("token", "failed")
    assert "API token" in (report.steps[-1].fix or "")


@pytest.mark.parametrize(
    ("server_kwargs", "step", "status"),
    [
        ({"workspace_access": False}, "workspace", "failed"),
        ({"card": "flag_off"}, "a2a_enabled", "failed"),
        ({"llm_providers": 0}, "llm_provider", "failed"),
        ({"card": "unreachable"}, "card", "failed"),
        ({"agents": ["other"]}, "agent", "failed"),
        ({"streams": ["failed"]}, "smoke_turn", "failed"),
        ({"streams": []}, "smoke_turn", "failed"),
    ],
)
async def test_each_failure_stops_at_its_step_with_a_fix(server_kwargs: dict[str, Any], step: str, status: str) -> None:
    report = await run(FakeGoodDataServer(**server_kwargs))
    assert last(report) == (step, status)
    assert report.steps[-1].fix
    assert not report.ok
    assert [s.name for s in report.steps] == ORDER[: ORDER.index(step) + 1]


async def test_an_error_no_step_foresaw_is_a_failed_step_not_a_traceback() -> None:
    server = FakeGoodDataServer(streams=["search_results"])

    card_fetches: list[str] = []

    def garble_the_card_once_a2a_is_checked(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/a2a"):
            card_fetches.append(request.url.path)
            if len(card_fetches) > 1:
                return httpx.Response(200, json={"name": 1, "supportedInterfaces": "none"})
        return server.handle(request)

    report = await run(server, handler=garble_the_card_once_a2a_is_checked)
    assert last(report) == ("card", "failed")
    assert report.steps[-1].fix


async def test_llm_provider_check_is_skipped_without_an_admin_token() -> None:
    report = await run(FakeGoodDataServer(streams=["search_results"], llm_providers=None))
    llm = next(s for s in report.steps if s.name == "llm_provider")
    assert llm.status == "skipped"
    assert report.ok
