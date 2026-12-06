# (C) 2026 GoodData Corporation
import base64
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from gooddata_a2a_client import Answer
from gooddata_a2a_client.cli.main import main
from gooddata_a2a_client.diagnostics import DoctorReport
from gooddata_a2a_client.testing import FakeGoodDataServer

from tests.conftest import KeyPair
from tests.test_admin import FakeSdk


def env(server: FakeGoodDataServer, **extra: str) -> dict[str, str]:
    base = {
        "GOODDATA_HOST": server.host,
        "GOODDATA_TOKEN": "admin-token",
        "GOODDATA_WORKSPACE": server.workspace,
        "GOODDATA_AGENT": "a",
    }
    return {**base, **extra}


def per_user_env(server: FakeGoodDataServer, keypair: KeyPair) -> dict[str, str]:
    return env(server, GOODDATA_JWT_KID="k1", GOODDATA_JWT_PRIVATE_KEY=keypair.private_pem)


def run(argv: list[str], server: FakeGoodDataServer, environ: dict[str, str] | None = None, handler: Any = None) -> int:
    transport = httpx.MockTransport(handler or server.handle)
    return main(argv, environ=env(server) if environ is None else environ, transport=transport)


def b64url_int(number: int) -> str:
    return base64.urlsafe_b64encode(number.to_bytes((number.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


def claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_help_lists_the_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "exit codes:" in out
    assert "6  a doctor check failed" in out


def test_usage_error_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ask"]) == 2
    assert "question" in capsys.readouterr().err


def test_ask_prints_progress_to_stderr_and_the_answer_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], titles={"metric/net_sales": "Net Sales"})
    assert run(["ask", "Top 5 products"], server) == 0
    captured = capsys.readouterr()
    assert captured.err.startswith("… ")
    assert "Net Sales" in captured.out
    assert "|" in captured.out
    assert "…" not in captured.out


def test_ask_json_parses_as_an_answer(capsys: pytest.CaptureFixture[str]) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    assert run(["ask", "Top 5 products", "--json", "--quiet", "--raw"], server) == 0
    captured = capsys.readouterr()
    answer = Answer.model_validate_json(captured.out)
    assert answer.state == "completed"
    assert answer.charts
    assert answer.raw is not None
    assert captured.err == ""


def test_ask_options_override_the_environment() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], agents=["b"])
    assert run(["ask", "Top 5", "-q", "--agent", "b", "--protocol", "0.3"], server) == 0
    assert server.posts[0].path.endswith("/agents/b")


@pytest.mark.parametrize(
    ("server_kwargs", "code", "error"),
    [
        ({"streams": ["failed"]}, 1, "TurnFailed"),
        ({"card": "flag_off"}, 4, "A2ANotEnabled"),
        ({"agents": ["other"]}, 4, "AgentNotFound"),
        ({"streams": []}, 5, "gd-a2a:"),
    ],
)
def test_ask_exit_codes(
    capsys: pytest.CaptureFixture[str], server_kwargs: dict[str, Any], code: int, error: str
) -> None:
    assert run(["ask", "Top 5", "--json", "-q"], FakeGoodDataServer(**server_kwargs)) == code
    captured = capsys.readouterr()
    assert error in captured.err
    answer = Answer.model_validate_json(captured.out)
    assert answer.state == "failed"
    assert answer.error is not None


def test_ask_without_a_host_is_a_configuration_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["ask", "Top 5"], FakeGoodDataServer(), environ={}) == 2
    captured = capsys.readouterr()
    assert "GOODDATA_HOST" in captured.err
    assert captured.out == ""


def test_a_refused_credential_exits_3(capsys: pytest.CaptureFixture[str]) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"status": 401})

    assert run(["ask", "Top 5"], FakeGoodDataServer(), handler=refuse) == 3
    assert run(["whoami"], FakeGoodDataServer(), handler=refuse) == 3
    assert "AuthRejected" in capsys.readouterr().err


def test_per_user_without_a_user_exits_3(capsys: pytest.CaptureFixture[str], rsa_keypair: KeyPair) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    assert run(["ask", "Top 5"], server, environ=per_user_env(server, rsa_keypair)) == 3
    assert "IdentityMissing" in capsys.readouterr().err


def test_card(capsys: pytest.CaptureFixture[str]) -> None:
    server = FakeGoodDataServer()
    assert run(["card"], server) == 0
    assert "A2A 1.0 at https://" in capsys.readouterr().out
    assert run(["card", "--json"], server) == 0
    card = json.loads(capsys.readouterr().out)
    assert card["protocol_version"] == "1.0"
    assert card["endpoint"] == server.endpoint("a")
    assert card["card"]["name"]


def test_whoami_static_and_per_user(capsys: pytest.CaptureFixture[str], rsa_keypair: KeyPair) -> None:
    server = FakeGoodDataServer(users={"jane@example.com": "jane"})
    assert run(["whoami"], server) == 0
    assert capsys.readouterr().out.startswith("admin in organization org, via static")
    assert run(["whoami", "--as", "jane@example.com", "--json"], server, per_user_env(server, rsa_keypair)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["user_id"] == "jane"
    assert "kid=k1" in result["auth"]


def test_token_goes_to_stdout_alone_and_the_warning_to_stderr(
    capsys: pytest.CaptureFixture[str], rsa_keypair: KeyPair
) -> None:
    server = FakeGoodDataServer(users={"jane@example.com": "jane"})
    assert run(["token", "--as", "jane@example.com"], server, per_user_env(server, rsa_keypair)) == 0
    captured = capsys.readouterr()
    token = captured.out.strip()
    assert claims(token)["sub"] == "jane"
    assert "Warning" in captured.err
    assert "jane" in captured.err
    assert token not in captured.err


def test_token_refuses_a_static_token(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["token"], FakeGoodDataServer()) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "admin-token" not in captured.err


def test_doctor_passes_and_prints_protocol_and_latency(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["doctor"], FakeGoodDataServer(streams=["search_results"])) == 0
    out = capsys.readouterr().out
    assert "All checks passed: A2A 1.0, test question" in out
    assert out.count("\n") == 11


def test_doctor_failure_exits_6_with_the_fix(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["doctor"], FakeGoodDataServer(card="flag_off")) == 6
    out = capsys.readouterr().out
    assert "FAILED   a2a_enabled" in out
    assert "fix:" in out
    assert "All checks passed" not in out


def test_doctor_json_parses_as_a_report(capsys: pytest.CaptureFixture[str], rsa_keypair: KeyPair) -> None:
    n = b64url_int(rsa_keypair.public_key.public_numbers().n)
    server = FakeGoodDataServer(streams=["search_results"], jwks={"k1": n}, users={"jane@example.com": "jane"})
    code = run(["doctor", "--as", "jane@example.com", "--json"], server, per_user_env(server, rsa_keypair))
    report = DoctorReport.model_validate_json(capsys.readouterr().out)
    assert code == 0, [(s.name, s.status, s.detail) for s in report.steps]
    assert report.steps[1].status == "ok"


@dataclass
class Org:
    sdk: FakeSdk = field(default_factory=FakeSdk)
    calls: list[tuple[str, str]] = field(default_factory=list)
    user_agents: list[Any] = field(default_factory=list)

    @property
    def kids(self) -> list[str]:
        return list(self.sdk.catalog_organization.jwks)


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> Org:
    fake = Org()

    def create(host: str, token: str, *args: Any, **kwargs: Any) -> FakeSdk:
        fake.calls.append((host, token))
        fake.user_agents.append(args[0] if args else kwargs.get("extra_user_agent_"))
        return fake.sdk

    monkeypatch.setattr("gooddata_sdk.GoodDataSdk.create", create)
    return fake


def test_setup_jwk_end_to_end(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, tmp_path: Path, org: Org
) -> None:
    server = FakeGoodDataServer()
    with caplog.at_level(logging.WARNING):
        assert run(["setup", "jwk", "generate", "--kid", "k1", "--dir", str(tmp_path)], server) == 0
    assert "do not use them in production" in caplog.text
    captured = capsys.readouterr()
    assert "PRIVATE" not in captured.out
    certificate = tmp_path / "k1.cert.pem"
    assert f"--cert {certificate}" in captured.out

    assert run(["setup", "jwk", "register", "--kid", "k1", "--cert", str(certificate)], server) == 0
    assert "JWK k1: created" in capsys.readouterr().out
    assert run(["setup", "jwk", "list"], server) == 0
    assert "k1  RS256  2048 bits" in capsys.readouterr().out

    args = ["setup", "jwk", "rotate", "--old-kid", "k1", "--new-kid", "k2", "--cert", str(certificate)]
    assert run(args, server) == 0
    assert "setup jwk delete --kid k1" in capsys.readouterr().out
    assert run(["setup", "jwk", "delete", "--kid", "k1"], server) == 0
    assert capsys.readouterr().out == "Deleted k1.\n"
    assert run(["setup", "jwk", "list", "--json"], server) == 0
    assert [i["kid"] for i in json.loads(capsys.readouterr().out)] == ["k2"]
    assert run(["setup", "jwk", "delete", "--kid", "k1"], server) == 2
    assert org.calls[0] == (server.host, "admin-token")
    assert org.user_agents[0].startswith("gooddata-a2a-client/")


def test_setup_jwk_certificate_from_a_private_key(tmp_path: Path, rsa_keypair: KeyPair, org: Org) -> None:
    key = tmp_path / "key.pem"
    key.write_text(rsa_keypair.private_pem)
    out = tmp_path / "key.cert.pem"
    server = FakeGoodDataServer()
    assert run(["setup", "jwk", "certificate", "--private-key", str(key), "--out", str(out)], server) == 0
    assert b"PRIVATE" not in out.read_bytes()
    assert run(["setup", "jwk", "certificate", "--private-key", str(key), "--out", str(out)], server) == 2
    assert run(["setup", "jwk", "register", "--kid", "k1", "--cert", str(out)], server) == 0
    assert org.kids == ["k1"]


def test_setup_jwk_register_refuses_a_private_key(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, rsa_keypair: KeyPair, org: Org
) -> None:
    key = tmp_path / "key.pem"
    key.write_text(rsa_keypair.private_pem)
    assert run(["setup", "jwk", "register", "--kid", "k1", "--cert", str(key)], FakeGoodDataServer()) == 2
    captured = capsys.readouterr()
    assert "private key" in captured.err
    assert "PRIVATE" not in captured.out + captured.err
    assert org.kids == []


def test_setup_jwk_needs_an_admin_token(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeGoodDataServer()
    no_token = {k: v for k, v in env(server).items() if k != "GOODDATA_TOKEN"}
    assert run(["setup", "jwk", "list"], server, environ=no_token) == 2

    class Forbidden(Exception):
        status = 403

    class RefusingOrganization:
        def list_jwks(self) -> list[Any]:
            raise Forbidden()

    class RefusingSdk:
        catalog_organization = RefusingOrganization()

    monkeypatch.setattr("gooddata_sdk.GoodDataSdk.create", lambda *a, **k: RefusingSdk())
    assert run(["setup", "jwk", "list"], server) == 3
    assert "organization admin token" in capsys.readouterr().err
    assert run(["setup", "jwk", "register", "--kid", "k1", "--cert", str(tmp_path / "missing.pem")], server) == 2


@pytest.mark.parametrize(
    ("raised", "code", "text"),
    [
        ({"status": 400, "body": '{"detail": "x5c is not a certificate"}'}, 2, "x5c is not a certificate"),
        ({"status": 409, "body": None}, 2, "HTTP 409"),
        ({"status": 503, "body": None}, 5, "HTTP 503"),
        ({}, 5, "could not be reached"),
    ],
)
def test_setup_jwk_reports_what_gooddata_answered(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, raised: dict[str, Any], code: int, text: str
) -> None:
    class Refused(Exception):
        pass

    error = Refused()
    for name, value in raised.items():
        setattr(error, name, value)

    class RefusingOrganization:
        def list_jwks(self) -> list[Any]:
            raise error

    class RefusingSdk:
        catalog_organization = RefusingOrganization()

    monkeypatch.setattr("gooddata_sdk.GoodDataSdk.create", lambda *a, **k: RefusingSdk())
    assert run(["setup", "jwk", "list"], FakeGoodDataServer()) == code
    assert text in capsys.readouterr().err


def test_verbose_logs_the_turn(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging.getLogger("gooddata_a2a_client"), "level", logging.NOTSET)
    with caplog.at_level(logging.INFO):
        assert run(["ask", "Top 5", "-q", "--verbose"], FakeGoodDataServer(streams=["chart_follow_up"])) == 0
    assert any(r.getMessage().startswith("A2A turn: trace=") for r in caplog.records)
