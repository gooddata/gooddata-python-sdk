# (C) 2026 GoodData Corporation
"""Entry point of the `gd-a2a` command."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Callable, Coroutine, Mapping, Sequence
from typing import Any, TypeVar

import httpx
from google.protobuf.json_format import MessageToDict

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client._version import __version__
from gooddata_a2a_client.agent import GoodDataAgent, failed_answer
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.cli import setup
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.diagnostics import DoctorReport, doctor
from gooddata_a2a_client.errors import (
    A2ANotEnabled,
    AgentNotFound,
    AuthError,
    AuthRejected,
    ConfigError,
    GoodDataAgentError,
    TurnFailed,
)
from gooddata_a2a_client.identity import IdentityContext, PerUserJwt
from gooddata_a2a_client.render import to_markdown
from gooddata_a2a_client.turn import Final, Progress

EXIT_OK = 0
EXIT_TURN_FAILED = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_AVAILABLE = 4
EXIT_TRANSPORT = 5
EXIT_DOCTOR = 6

EXIT_CODES = """\
exit codes:
  0  answered (completed, or GoodData asks a clarifying question)
  1  the agent's task failed
  2  usage or configuration error
  3  authentication: no identity, user not found, or credential refused
  4  A2A is not enabled, or the agent does not exist
  5  timeout, closed stream, transient or protocol error
  6  a doctor check failed
"""

_CONNECT_TIMEOUT_S = 10.0
_TOKEN_WARNING = (
    "Warning: this JWT acts as {user} in GoodData until it expires. Do not paste it into tickets, chats or logs."
)

T = TypeVar("T")
Command = Callable[[argparse.Namespace, "Context"], int]


class Context:
    """What a command runs with: the environment and, in tests, the HTTP transport."""

    def __init__(self, environ: Mapping[str, str] | None, transport: httpx.AsyncBaseTransport | None) -> None:
        self.environ = environ
        self.transport = transport

    def config(self, args: argparse.Namespace) -> AgentConfig:
        """Read the configuration from the profile and the environment, with the command line on top."""
        overrides = {
            key: value
            for key, value in (("workspace", args.workspace), ("agent", args.agent), ("protocol", args.protocol))
            if value is not None
        }
        if args.profile:
            return AgentConfig.create_from_profile(args.profile, environ=self.environ, **overrides)
        return AgentConfig.from_env(self.environ, **overrides)

    def http(self, config: AgentConfig) -> httpx.AsyncClient:
        """Return a new HTTP client; the caller closes it."""
        read_s = max(config.deadlines.first_event_s, config.deadlines.idle_s)
        timeout = httpx.Timeout(_CONNECT_TIMEOUT_S, read=read_s)
        return httpx.AsyncClient(transport=self.transport, timeout=timeout)


def exit_code(error: GoodDataAgentError) -> int:
    """Return the documented exit code for an error."""
    if isinstance(error, TurnFailed):
        return EXIT_TURN_FAILED
    if isinstance(error, ConfigError):
        return EXIT_USAGE
    if isinstance(error, AuthError):
        return EXIT_AUTH
    if isinstance(error, (A2ANotEnabled, AgentNotFound)):
        return EXIT_NOT_AVAILABLE
    return EXIT_TRANSPORT


def build_parser() -> argparse.ArgumentParser:
    """Build the `gd-a2a` argument parser.

    Returns:
        The parser with every subcommand registered.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--profile", help="read host, token and workspace from this GoodData SDK profile")
    common.add_argument("--workspace", "-w", help="the workspace id (default: GOODDATA_WORKSPACE)")
    common.add_argument("--agent", help="the agent id (default: GOODDATA_AGENT)")
    common.add_argument("--protocol", choices=("auto", "1.0", "0.3"), help="the A2A protocol version")
    common.add_argument(
        "--verbose", "-v", action="store_true", help="log each turn (trace and task ids, timings) to stderr"
    )
    identity = argparse.ArgumentParser(add_help=False)
    identity.add_argument("--as", dest="user", metavar="USER", help="the end user: an email or GoodData user id")

    parser = argparse.ArgumentParser(
        prog="gd-a2a",
        description=(
            "Set up and check GoodData's A2A agent for your orchestrator. Configuration comes from "
            "GOODDATA_HOST, GOODDATA_TOKEN, GOODDATA_WORKSPACE, GOODDATA_AGENT, GOODDATA_JWT_KID and "
            "GOODDATA_JWT_PRIVATE_KEY_FILE, or from --profile."
        ),
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    ask = commands.add_parser(
        "ask",
        parents=[common, identity],
        help="ask one question; progress goes to stderr, the answer to stdout",
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ask.add_argument("question")
    ask.add_argument("--json", action="store_true", help="print the Answer as JSON instead of markdown")
    ask.add_argument("--raw", action="store_true", help="with --json, include the A2A task in Answer.raw")
    ask.add_argument("--quiet", "-q", action="store_true", help="do not print progress")
    ask.set_defaults(run=_ask)

    card = commands.add_parser("card", parents=[common, identity], help="show the agent card and protocol version")
    card.add_argument("--json", action="store_true", help="print the whole card as JSON")
    card.set_defaults(run=_card)

    whoami = commands.add_parser("whoami", parents=[common, identity], help="show who GoodData sees for a user")
    whoami.add_argument("--json", action="store_true", help="print JSON")
    whoami.set_defaults(run=_whoami)

    token = commands.add_parser(
        "token", parents=[common, identity], help="print a per-user JWT for a user, for debugging"
    )
    token.set_defaults(run=_token)

    check = commands.add_parser(
        "doctor",
        parents=[common, identity],
        help="check the setup step by step and say how to fix the first problem",
        epilog=EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check.add_argument("--question", help="the test question to ask at the end")
    check.add_argument("--json", action="store_true", help="print the report as JSON")
    check.set_defaults(run=_doctor)

    setup.add_parser(commands, common)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Run the `gd-a2a` command.

    Args:
        argv: Arguments without the program name; `sys.argv[1:]` when None.
        environ: The environment to read configuration from; `os.environ` when None.
        transport: The HTTP transport; the network when None. For tests.

    Returns:
        The process exit code; see `gd-a2a --help`.
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else EXIT_USAGE
    if args.command is None:
        parser.print_help()
        return EXIT_OK
    if getattr(args, "verbose", False):
        logging.basicConfig(format="%(levelname)s %(name)s: %(message)s")
        logging.getLogger("gooddata_a2a_client").setLevel(logging.INFO)
    run: Command = args.run
    try:
        return run(args, Context(environ, transport))
    except GoodDataAgentError as error:
        _error(error)
        return exit_code(error)
    except KeyboardInterrupt:
        return 130


def _ask(args: argparse.Namespace, ctx: Context) -> int:
    async def turn() -> Answer:
        config = ctx.config(args)
        async with ctx.http(config) as http, GoodDataAgent(config, http=http) as agent:
            answer: Answer | None = None
            async for event in agent.stream(args.question, user=args.user, keep_raw=args.raw):
                if isinstance(event, Progress) and not args.quiet:
                    _err(f"… {event.text}")
                elif isinstance(event, Final):
                    answer = event.answer
            if answer is None:
                raise AssertionError("A turn always ends with a Final event.")
            return answer

    try:
        answer = _run(turn())
    except ConfigError:
        raise
    except GoodDataAgentError as error:
        if args.json or error.answer is not None:
            _print_answer(failed_answer(error), as_json=args.json)
        _error(error)
        return exit_code(error)
    _print_answer(answer, as_json=args.json)
    return EXIT_OK


def _card(args: argparse.Namespace, ctx: Context) -> int:
    async def fetch() -> dict[str, Any]:
        config = ctx.config(args)
        async with ctx.http(config) as http, GoodDataAgent(config, http=http) as agent:
            resolved = await agent.card(user=args.user)
        return {
            "endpoint": resolved.endpoint,
            "protocol_version": resolved.protocol_version,
            "fallback": resolved.fallback,
            "card": MessageToDict(resolved.card),
        }

    result = _run(fetch())
    if args.json:
        _out(json.dumps(result, indent=2))
        return EXIT_OK
    card = result["card"]
    _out(f"{card.get('name', '(unnamed agent)')}: A2A {result['protocol_version']} at {result['endpoint']}")
    if result["fallback"]:
        _out("The card could not be read; a minimal 0.3 card stands in.")
    if card.get("description"):
        _out(card["description"])
    skills = [skill.get("name") or skill.get("id") for skill in card.get("skills", [])]
    if skills:
        _out(f"Skills: {', '.join(str(s) for s in skills)}")
    return EXIT_OK


def _whoami(args: argparse.Namespace, ctx: Context) -> int:
    async def lookup() -> dict[str, Any]:
        config = ctx.config(args)
        auth = config.auth_provider()
        async with ctx.http(config) as http:
            credential = await auth.credential_for(args.user, IdentityContext(http=http, host=config.host))
            response = await http.get(
                f"{config.host}/api/v1/profile", headers=request_headers(credential.authorization())
            )
        if response.status_code in (401, 403):
            raise _refused(response.status_code)
        if response.status_code != 200:
            raise ConfigError(detail=f"The profile request returned HTTP {response.status_code}; check the host.")
        profile = response.json()
        return {
            "user_id": profile.get("userId"),
            "organization_id": profile.get("organizationId"),
            "auth": auth.describe(),
        }

    result = _run(lookup())
    if args.json:
        _out(json.dumps(result, indent=2))
    else:
        _out(f"{result['user_id']} in organization {result['organization_id']}, via {result['auth']}")
    return EXIT_OK


def _token(args: argparse.Namespace, ctx: Context) -> int:
    async def sign() -> tuple[str, str]:
        config = ctx.config(args)
        auth = config.auth_provider()
        if not isinstance(auth, PerUserJwt):
            raise ConfigError(detail="token prints per-user JWTs; set GOODDATA_JWT_KID and a private key first.")
        async with ctx.http(config) as http:
            credential = await auth.credential_for(args.user, IdentityContext(http=http, host=config.host))
        return credential.token.get_secret_value(), credential.user_id or "-"

    token, user_id = _run(sign())
    _err(_TOKEN_WARNING.format(user=user_id))
    _out(token)
    return EXIT_OK


def _doctor(args: argparse.Namespace, ctx: Context) -> int:
    async def check() -> DoctorReport:
        config = ctx.config(args)
        extra = {"smoke_question": args.question} if args.question else {}
        async with ctx.http(config) as http:
            return await doctor(config, user=args.user, http=http, **extra)

    report = _run(check())
    if args.json:
        _out(report.model_dump_json(indent=2))
    else:
        for step in report.steps:
            label = "FAILED" if step.status == "failed" else step.status
            _out(f"{label:<8} {step.name:<13} {step.detail} ({step.elapsed_ms} ms)")
            if step.fix:
                _out(f"{'':<22} fix: {step.fix}")
        if report.ok:
            latency = f"{report.smoke_latency_ms} ms" if report.smoke_latency_ms is not None else "not measured"
            _out(f"All checks passed: A2A {report.protocol_version or 'unknown'}, test question {latency}.")
    return EXIT_OK if report.ok else EXIT_DOCTOR


def _refused(status: int) -> AuthRejected:
    return AuthRejected(detail=f"GoodData refused the credential (HTTP {status}).")


def _run(coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


def _print_answer(answer: Answer, *, as_json: bool) -> None:
    _out(answer.model_dump_json(indent=2) if as_json else to_markdown(answer))


def _error(error: GoodDataAgentError) -> None:
    _err(f"gd-a2a: {type(error).__name__}: {error.user_message}")
    if error.detail:
        _err(f"  {error.detail}")


def _out(text: str) -> None:
    print(text, file=sys.stdout)


def _err(text: str) -> None:
    print(text, file=sys.stderr)
