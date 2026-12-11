# (C) 2026 GoodData Corporation
"""`doctor`: check the setup step by step, stop at the first problem, and say how to fix it."""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.config import AgentConfig
from gooddata_a2a_client.discovery import Discovery, endpoint_url
from gooddata_a2a_client.discovery import card as _discovery
from gooddata_a2a_client.errors import (
    A2ANotEnabled,
    AgentNotFound,
    AuthRejected,
    GoodDataAgentError,
    IdentityMissing,
    TurnFailed,
    UserNotFound,
)
from gooddata_a2a_client.identity import AuthProvider, Credential, IdentityContext, PerUserJwt

_logger = get_logger(__name__)

StepName = Literal[
    "host", "key", "user", "token", "workspace", "a2a_enabled", "llm_provider", "card", "agent", "smoke_turn"
]
StepStatus = Literal["ok", "failed", "skipped"]

SMOKE_QUESTION = "How many metrics are in this workspace? Answer in one short sentence."
_TIMEOUT_S = 30.0
_UNPINNED_PREFIX = _discovery.UNPINNED_WARNING.split("%s", 1)[0]
_UNFORESEEN_FIX = "Rerun with --verbose; if it keeps failing, check the host, the credential and GoodData's status."


class DoctorStep(BaseModel):
    """The outcome of one check.

    Attributes:
        name: Which check.
        status: `ok`, `failed`, or `skipped` when it does not apply or needs an admin token.
        detail: What was found.
        fix: What to do about a failure.
        elapsed_ms: How long the check took.
    """

    model_config = ConfigDict(frozen=True)

    name: StepName
    status: StepStatus
    detail: str
    fix: str | None = None
    elapsed_ms: int = 0


class DoctorReport(BaseModel):
    """Every check that ran, in order; the last one is the failure, if any.

    Attributes:
        steps: The checks that ran.
        protocol_version: The A2A version the agent will be spoken to in, once known.
        smoke_latency_ms: How long the test question took, when it ran.
    """

    model_config = ConfigDict(frozen=True)

    steps: tuple[DoctorStep, ...]
    protocol_version: str | None = None
    smoke_latency_ms: int | None = None

    @property
    def ok(self) -> bool:
        """Whether no check failed."""
        return all(step.status != "failed" for step in self.steps)


class _DropUnpinnedWarning(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # The redacting filter runs first and may have formatted the message already.
        return not record.getMessage().startswith(_UNPINNED_PREFIX)


class _Failed(Exception):
    def __init__(self, detail: str, fix: str) -> None:
        super().__init__(detail)
        self.detail = detail
        self.fix = fix


class _Skipped(Exception):
    pass


async def doctor(
    config: AgentConfig,
    *,
    user: str | None = None,
    workspace: str | None = None,
    auth: AuthProvider | None = None,
    http: httpx.AsyncClient | None = None,
    smoke_question: str = SMOKE_QUESTION,
) -> DoctorReport:
    """Check the setup in order and stop at the first failing step.

    The steps: host reachable; JWK registered and matching the private key; user found; signed
    token accepted; workspace visible; A2A enabled; an LLM provider configured; agent card read;
    agent found; one test question answered. The JWK and LLM provider checks need an
    organization admin token in `config.token` and are skipped without one.

    Args:
        config: The configuration to check.
        user: Who to check as, for per-user JWTs: the user's email address.
        workspace: The workspace; `config.workspace` when None.
        auth: The auth provider; `config.auth_provider()` when None.
        http: The HTTP client; one is created and closed when None.
        smoke_question: The test question.

    Returns:
        The report.
    """
    owns_http = http is None
    client = http or httpx.AsyncClient(timeout=_TIMEOUT_S)
    try:
        return await _Doctor(config, user, workspace, auth, client, smoke_question).run()
    finally:
        if owns_http:
            await client.aclose()


class _Doctor:
    def __init__(
        self,
        config: AgentConfig,
        user: str | None,
        workspace: str | None,
        auth: AuthProvider | None,
        http: httpx.AsyncClient,
        smoke_question: str,
    ) -> None:
        self.config = config
        self.user = user
        self.workspace = workspace or config.workspace or ""
        self.auth_given = auth
        self.auth: AuthProvider | None = auth
        self.http = http
        self.smoke_question = smoke_question
        self.credential: Credential | None = None
        self.protocol: str | None = None
        self.smoke_ms: int | None = None
        self.steps: list[DoctorStep] = []

    async def run(self) -> DoctorReport:
        checks: list[tuple[StepName, Callable[[], Awaitable[str]]]] = [
            ("host", self.host),
            ("key", self.key),
            ("user", self.find_user),
            ("token", self.token),
            ("workspace", self.check_workspace),
            ("a2a_enabled", self.a2a_enabled),
            ("llm_provider", self.llm_provider),
            ("card", self.card),
            ("agent", self.agent),
            ("smoke_turn", self.smoke_turn),
        ]
        # The agent step reports an unpinned agent; the discovery warning would repeat it on every card read.
        quiet = _DropUnpinnedWarning()
        discovery_logger = logging.getLogger(_discovery.__name__)
        discovery_logger.addFilter(quiet)
        try:
            await self._run(checks)
        finally:
            discovery_logger.removeFilter(quiet)
        return DoctorReport(steps=tuple(self.steps), protocol_version=self.protocol, smoke_latency_ms=self.smoke_ms)

    async def _run(self, checks: list[tuple[StepName, Callable[[], Awaitable[str]]]]) -> None:
        for name, check in checks:
            started = time.monotonic()
            try:
                detail = await check()
                step = DoctorStep(name=name, status="ok", detail=detail)
            except _Skipped as skipped:
                step = DoctorStep(name=name, status="skipped", detail=str(skipped))
            except _Failed as failed:
                step = DoctorStep(name=name, status="failed", detail=failed.detail, fix=failed.fix)
            except GoodDataAgentError as error:
                # A check that did not foresee this error still ends as a failed step, not a traceback.
                detail = f"{type(error).__name__}: {error.detail or error.user_message}"
                step = DoctorStep(name=name, status="failed", detail=detail, fix=_UNFORESEEN_FIX)
            except httpx.TransportError as error:
                detail = f"GoodData did not answer ({type(error).__name__})."
                step = DoctorStep(name=name, status="failed", detail=detail, fix=_UNFORESEEN_FIX)
            self.steps.append(step.model_copy(update={"elapsed_ms": round((time.monotonic() - started) * 1000)}))
            if step.status == "failed":
                break

    async def host(self) -> str:
        url = f"{self.config.host}/api/v1/profile"
        try:
            response = await self.http.get(url, headers=self._admin_headers())
        except httpx.TransportError as error:
            raise _Failed(
                f"{self.config.host} is unreachable ({type(error).__name__}).",
                "Check GOODDATA_HOST: it is your GoodData URL, such as https://example.cloud.gooddata.com.",
            ) from error
        if response.status_code >= 500 or "json" not in response.headers.get("content-type", ""):
            raise _Failed(
                f"{self.config.host} answered HTTP {response.status_code}, not like GoodData.",
                "Check GOODDATA_HOST: it is your GoodData URL, without a path.",
            )
        return f"{self.config.host} answers."

    async def key(self) -> str:
        try:
            auth = self._auth()
        except _Failed as error:
            raise _Skipped("No credential is configured; the user step reports it.") from error
        if not isinstance(auth, PerUserJwt):
            raise _Skipped("Not using per-user JWTs.")
        registered = {item.get("id"): item for item in await self._admin_list("/api/v1/entities/jwks")}
        if auth.kid not in registered:
            raise _Failed(
                f"No JWK {auth.kid!r} is registered in the organization.",
                "Make a certificate (gd-a2a setup jwk certificate --private-key <key.pem> --out <cert.pem>), then "
                f"gd-a2a setup jwk register --kid {auth.kid} --cert <cert.pem>",
            )
        public = auth.public_key
        if public is None:
            return f"JWK {auth.kid!r} is registered (a signer callback signs, so the key itself is not compared)."
        content = (registered[auth.kid].get("attributes") or {}).get("content") or {}
        n = content.get("n") or ""
        if _b64url_int(n) != public.public_numbers().n:
            raise _Failed(
                f"JWK {auth.kid!r} is registered with a different key than the private key configured here.",
                "Register this key's certificate under the kid, or configure the matching private key.",
            )
        return f"JWK {auth.kid!r} is registered and matches the private key."

    async def find_user(self) -> str:
        auth = self._auth()
        try:
            self.credential = await auth.credential_for(
                self.user, IdentityContext(http=self.http, host=self.config.host)
            )
        except IdentityMissing as error:
            raise _Failed("No user to check as.", "Pass the user to check as: --as <email>.") from error
        except UserNotFound as error:
            raise _Failed(
                error.detail or error.user_message, "Create the user in GoodData, or map it in your UserResolver."
            ) from error
        except AuthRejected as error:
            raise _Failed(
                f"The user lookup was refused ({error.detail}).",
                "GOODDATA_TOKEN looks users up by email and must belong to an organization admin.",
            ) from error
        except GoodDataAgentError as error:
            raise _Failed(error.detail or error.user_message, "Check the identity settings.") from error
        if self.credential.user_id:
            return f"{self.user} is GoodData user {self.credential.user_id}."
        return "A static token signs every call; there is no per-user identity."

    async def token(self) -> str:
        credential = self._credential()
        try:
            response = await self.http.get(
                f"{self.config.host}/api/v1/profile", headers=request_headers(credential.authorization())
            )
        except httpx.TransportError as error:
            raise _Failed(
                f"The profile request failed ({type(error).__name__}).", "Retry; check the network."
            ) from error
        if response.status_code in (401, 403):
            fix = (
                "GoodData refused the signed JWT: check that the JWK with this kid is registered and matches the "
                "private key, and that this machine's clock is right."
                if credential.user_id
                else "GOODDATA_TOKEN is not valid for this host: create a new API token."
            )
            raise _Failed(f"GoodData refused the credential (HTTP {response.status_code}).", fix)
        if response.status_code != 200:
            raise _Failed(f"The profile request returned HTTP {response.status_code}.", "Retry; check the host.")
        user_id = response.json().get("userId")
        if credential.user_id and user_id != credential.user_id:
            raise _Failed(
                f"GoodData sees user {user_id!r}, but the JWT names {credential.user_id!r}.",
                "The JWT's sub must be the GoodData user id; check your UserResolver.",
            )
        return f"GoodData accepts the credential as user {user_id}."

    async def check_workspace(self) -> str:
        if not self.workspace:
            raise _Failed("No workspace.", "Pass --workspace or set GOODDATA_WORKSPACE.")
        response = await self.http.get(
            f"{self.config.host}/api/v1/entities/workspaces/{self.workspace}",
            headers=request_headers(self._credential().authorization()),
        )
        if response.status_code in (403, 404):
            raise _Failed(
                f"Workspace {self.workspace!r} is not visible to this user (HTTP {response.status_code}).",
                "Check the workspace id, and give the user access to the workspace.",
            )
        if response.status_code != 200:
            raise _Failed(f"The workspace request returned HTTP {response.status_code}.", "Retry; check the host.")
        return f"Workspace {self.workspace!r} is visible."

    async def a2a_enabled(self) -> str:
        try:
            await Discovery(self.http).resolve(endpoint_url(self.config.host, self.workspace), self._credential())
        except A2ANotEnabled as error:
            raise _Failed(
                "A2A is not enabled for this organization.",
                "Ask GoodData to enable the A2A feature flag for your organization.",
            ) from error
        except AgentNotFound as error:
            raise _Failed(
                "The workspace has no agent this user can access.",
                "Create an AI agent in the workspace, or give the user access to one.",
            ) from error
        except GoodDataAgentError as error:
            raise _Failed(error.detail or error.user_message, "Retry; check the host.") from error
        return "The A2A endpoint answers."

    async def llm_provider(self) -> str:
        count = len(await self._admin_list("/api/v1/entities/llmProviders"))
        if not count:
            raise _Failed(
                "The organization has no LLM provider.",
                "Configure an LLM provider in GoodData and assign it to the workspace.",
            )
        return f"The organization has {count} LLM provider(s)."

    async def card(self) -> str:
        resolved = await Discovery(self.http).resolve(
            endpoint_url(self.config.host, self.workspace), self._credential(), self.config.protocol
        )
        if resolved.fallback:
            raise _Failed(
                "The agent card could not be fetched.",
                "Retry; if it keeps failing, check the host and any proxy in between.",
            )
        self.protocol = resolved.protocol_version
        return f"The agent card offers A2A {resolved.protocol_version}."

    async def agent(self) -> str:
        if not self.config.agent:
            raise _Skipped(
                "No agent id: GoodData answers with the most recently modified agent each user can access. "
                "Set GOODDATA_AGENT to pin one."
            )
        endpoint = endpoint_url(self.config.host, self.workspace, self.config.agent)
        try:
            resolved = await Discovery(self.http).resolve(endpoint, self._credential(), self.config.protocol)
        except AgentNotFound as error:
            raise _Failed(
                f"Agent {self.config.agent!r} does not exist for this user.",
                "Check GOODDATA_AGENT, and that the user can access the agent.",
            ) from error
        except GoodDataAgentError as error:
            raise _Failed(error.detail or error.user_message, "Check GOODDATA_AGENT.") from error
        self.protocol = resolved.protocol_version
        return f"Agent {self.config.agent!r} is available."

    async def smoke_turn(self) -> str:
        agent = GoodDataAgent(self.config, auth=self._auth(), http=self.http)
        started = time.monotonic()
        try:
            answer = await agent.ask(self.smoke_question, user=self.user, workspace=self.workspace)
        except TurnFailed as error:
            raise _Failed(
                f"The test question failed: {error.user_message}",
                "Check the workspace's AI settings in GoodData, such as its LLM provider.",
            ) from error
        except GoodDataAgentError as error:
            raise _Failed(
                f"The test question failed ({type(error).__name__}): {error.detail or error.user_message}",
                "Retry; if it keeps failing, raise the deadlines or check GoodData's status.",
            ) from error
        self.smoke_ms = round((time.monotonic() - started) * 1000)
        if answer.provenance is not None:
            self.protocol = answer.provenance.protocol_version
        return f"Answered in {self.smoke_ms} ms over A2A {self.protocol}: {answer.text[:120]}"

    def _auth(self) -> AuthProvider:
        if self.auth is None:
            try:
                self.auth = self.config.auth_provider()
            except GoodDataAgentError as error:
                raise _Failed(
                    error.detail or error.user_message, "Set GOODDATA_TOKEN, or a JWT key id and key."
                ) from error
        return self.auth

    def _credential(self) -> Credential:
        if self.credential is None:
            raise _Failed("No credential.", "Fix the user step first.")
        return self.credential

    def _admin_headers(self) -> dict[str, str]:
        token = self.config.token
        return request_headers(f"Bearer {token.get_secret_value()}" if token else None)

    async def _admin_list(self, path: str) -> list[dict[str, Any]]:
        if self.config.token is None:
            raise _Skipped("Needs an organization admin token in GOODDATA_TOKEN.")
        response = await self.http.get(f"{self.config.host}{path}", headers=self._admin_headers())
        if response.status_code in (401, 403, 404):
            raise _Skipped("GOODDATA_TOKEN is not an organization admin token, so this check cannot run.")
        if response.status_code != 200:
            raise _Skipped(f"The check returned HTTP {response.status_code}.")
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _b64url_int(text: str) -> int:
    try:
        return int.from_bytes(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)), "big")
    except ValueError:
        return -1
