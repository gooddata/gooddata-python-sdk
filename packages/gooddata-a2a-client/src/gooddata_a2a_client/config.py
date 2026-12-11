# (C) 2026 GoodData Corporation
"""Connection settings: from arguments, environment variables or a GoodData SDK profile."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.identity import AuthProvider, EmailUserResolver, PerUserJwt, StaticToken

PROFILES_PATH = Path.home() / ".gooddata" / "profiles.yaml"

ENV_HOST = "GOODDATA_HOST"
ENV_TOKEN = "GOODDATA_TOKEN"
ENV_WORKSPACE = "GOODDATA_WORKSPACE"
ENV_AGENT = "GOODDATA_AGENT"
ENV_JWT_KID = "GOODDATA_JWT_KID"
ENV_JWT_PRIVATE_KEY = "GOODDATA_JWT_PRIVATE_KEY"
ENV_JWT_PRIVATE_KEY_FILE = "GOODDATA_JWT_PRIVATE_KEY_FILE"

ProtocolVersion = Literal["auto", "1.0", "0.3"]


def normalize_host(host: str) -> str:
    """Normalize a GoodData host URL.

    Adds `https://` when no scheme is given and removes trailing slashes. A path prefix, as used
    by some GoodData.CN deployments, is kept.

    Args:
        host: The host as configured, such as `analytics.example.com` or `https://cn.example.com/gd/`.

    Returns:
        The normalized URL, such as `https://analytics.example.com`.

    Raises:
        ConfigError: The host is empty or not an http(s) URL.
    """
    value = host.strip()
    if not value:
        raise ConfigError("GoodData host is not set.")
    if "://" not in value:
        value = f"https://{value}"
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(detail=f"GoodData host must be an http(s) URL, got {host!r}.")
    if parts.query or parts.fragment:
        raise ConfigError(detail="GoodData host must not contain a query or fragment.")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


class Deadlines(BaseModel):
    """Time budgets for one turn, in seconds.

    Attributes:
        total_s: The whole turn, from sending the question to the final answer.
        first_event_s: From sending the question to the first event of the stream.
        idle_s: The longest gap between two events of the stream.
    """

    model_config = ConfigDict(frozen=True)

    total_s: float = 180.0
    first_event_s: float = 60.0
    idle_s: float = 90.0


class RetryPolicy(BaseModel):
    """When a turn is sent again after a failure.

    Only failures where GoodData cannot have started the turn are retried: a refused connection, or
    HTTP 429 or 503 before the stream began. HTTP 502 and 504 come from a gateway that may already
    have passed the request on, so they are raised like a stream that has begun or a read timeout:
    sending again could run the question twice.

    Attributes:
        enabled: Whether to retry at all.
        max_retries: Retries after the first attempt.
        backoff_base_s: Delay before the first retry; doubled for each next one, with up to 25 %
            random jitter.
        backoff_max_s: The longest delay, also the cap for a server's `Retry-After`.
        retry_statuses: HTTP statuses that are retried.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    max_retries: int = 2
    backoff_base_s: float = 0.5
    backoff_max_s: float = 4.0
    retry_statuses: frozenset[int] = frozenset({429, 503})

    def delay(self, retry: int, *, retry_after_s: float | None = None, jitter: float = 0.0) -> float:
        """Return how long to wait before a retry.

        Args:
            retry: The retry number, starting at 1.
            retry_after_s: The server's `Retry-After`, in seconds, when it sent one.
            jitter: A random number in [0, 1) that spreads retries of concurrent turns.

        Returns:
            The delay in seconds, never above `backoff_max_s`.
        """
        if retry_after_s is not None:
            return min(max(retry_after_s, 0.0), self.backoff_max_s)
        base = self.backoff_base_s * 2 ** (retry - 1)
        return min(base * (1 + 0.25 * jitter), self.backoff_max_s)


class AgentConfig(BaseModel):
    """Everything needed to reach GoodData's agent.

    Credentials are held as `SecretStr`, so a printed or logged config never shows them.

    Attributes:
        host: The normalized GoodData host.
        token: A GoodData API token. It is the credential for every call with a static token; with
            per-user JWTs it is used only to look users up by email.
        workspace: The default workspace for questions.
        agent: The agent id to talk to. When None, GoodData picks the most recently modified agent
            the user can access, which can differ between users.
        jwt_kid: The key id of your registered JWK, for per-user JWTs.
        jwt_private_key: The RSA private key (PEM) matching `jwt_kid`.
        protocol: The A2A protocol version: `auto` takes 1.0 when the agent offers it.
        deadlines: Time budgets for one turn.
        retry: When a failed turn is sent again.
    """

    model_config = ConfigDict(frozen=True)

    host: str
    token: SecretStr | None = None
    workspace: str | None = None
    agent: str | None = None
    jwt_kid: str | None = None
    jwt_private_key: SecretStr | None = None
    protocol: ProtocolVersion = "auto"
    deadlines: Deadlines = Deadlines()
    retry: RetryPolicy = RetryPolicy()

    if TYPE_CHECKING:
        # What type checkers read: Pydantic turns a plain string into `SecretStr` and a mapping into
        # `Deadlines` or `RetryPolicy`, so `AgentConfig(token="...")` is correct code. Never runs.
        def __init__(
            self,
            *,
            host: str,
            token: str | SecretStr | None = None,
            workspace: str | None = None,
            agent: str | None = None,
            jwt_kid: str | None = None,
            jwt_private_key: str | SecretStr | None = None,
            protocol: ProtocolVersion = "auto",
            deadlines: Deadlines | Mapping[str, Any] = Deadlines(),
            retry: RetryPolicy | Mapping[str, Any] = RetryPolicy(),
        ) -> None: ...

    @field_validator("host")
    @classmethod
    def _normalize_host(cls, value: str) -> str:
        return normalize_host(value)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **overrides: Any) -> AgentConfig:
        """Read the configuration from environment variables.

        Reads `GOODDATA_HOST`, `GOODDATA_TOKEN`, `GOODDATA_WORKSPACE`, `GOODDATA_AGENT`,
        `GOODDATA_JWT_KID`, and the key from `GOODDATA_JWT_PRIVATE_KEY` or the file named by
        `GOODDATA_JWT_PRIVATE_KEY_FILE` (not both).

        Args:
            environ: The variables to read; `os.environ` when None.
            **overrides: Fields that replace what the environment says.

        Returns:
            The configuration.

        Raises:
            ConfigError: The host is missing, both key variables are set, or the key file is unreadable.
        """
        values = _env_values(os.environ if environ is None else environ)
        values.update(overrides)
        if not values["host"]:
            raise ConfigError(detail=f"{ENV_HOST} is not set.")
        return cls(**values)

    @classmethod
    def create_from_profile(
        cls,
        profile: str = "default",
        profiles_path: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
        **overrides: Any,
    ) -> AgentConfig:
        """Read host, token and workspace from a GoodData SDK profile file.

        Both formats the SDK accepts work: the current one (`profiles:` plus `default_profile:`, with
        `token: $VARIABLE` read from the environment) and the legacy one (profiles at the top level).

        The host and token come from the profile only. The environment variables of `from_env()`
        fill what a profile does not hold: the agent, the JWT key id and key, and the workspace
        when the profile names none. `overrides` win over both.

        Args:
            profile: The profile name; `default` means the file's `default_profile` in the current format.
            profiles_path: The profiles file; `~/.gooddata/profiles.yaml` when None.
            environ: Where `$VARIABLE` tokens and the other variables are read from; `os.environ` when None.
            **overrides: Fields that replace what the profile and the environment say, such as `agent`.

        Returns:
            The configuration.

        Raises:
            ConfigError: The file or the profile is missing or invalid.
        """
        name = profile
        entry = _read_profile(name, Path(profiles_path) if profiles_path is not None else PROFILES_PATH)
        env = os.environ if environ is None else environ
        token = entry.get("token")
        if isinstance(token, str) and token.startswith("$"):
            variable = token[1:]
            if variable not in env:
                raise ConfigError(detail=f"Profile {name!r} reads its token from ${variable}, which is not set.")
            token = env[variable]
        values = _env_values(env)
        values.update(
            host=entry.get("host") or "",
            token=token or None,
            workspace=entry.get("workspace_id") or values["workspace"],
        )
        values.update(overrides)
        if not values["host"]:
            raise ConfigError(detail=f"Profile {name!r} has no host.")
        return cls(**values)

    def auth_provider(self) -> AuthProvider:
        """Build the default auth provider for this configuration.

        Returns:
            `PerUserJwt` with an `EmailUserResolver` (using `token` for lookups) when `jwt_kid` and
            `jwt_private_key` are set, otherwise `StaticToken(token)`.

        Raises:
            ConfigError: No credential is configured, or per-user mode lacks a lookup token.
        """
        if self.jwt_kid and self.jwt_private_key:
            if self.token is None:
                raise ConfigError(detail=f"Per-user JWTs look users up by email and need {ENV_TOKEN} for that.")
            return PerUserJwt(kid=self.jwt_kid, private_key=self.jwt_private_key, users=EmailUserResolver(self.token))
        if self.jwt_kid or self.jwt_private_key:
            raise ConfigError(detail=f"Set both {ENV_JWT_KID} and a private key for per-user JWTs, or neither.")
        if self.token is None:
            raise ConfigError(detail=f"No credential: set {ENV_TOKEN}, or a JWT key id and private key.")
        return StaticToken(self.token)


def _read_key_file(path: str) -> str:
    try:
        return Path(path).read_text()
    except OSError as error:
        raise ConfigError(detail=f"Cannot read {ENV_JWT_PRIVATE_KEY_FILE}: {error.strerror}") from error


def _env_values(env: Mapping[str, str]) -> dict[str, Any]:
    key = env.get(ENV_JWT_PRIVATE_KEY) or None
    key_file = env.get(ENV_JWT_PRIVATE_KEY_FILE) or None
    if key and key_file:
        raise ConfigError(detail=f"Set {ENV_JWT_PRIVATE_KEY} or {ENV_JWT_PRIVATE_KEY_FILE}, not both.")
    if key_file:
        key = _read_key_file(key_file)
    return {
        "host": env.get(ENV_HOST) or "",
        "token": env.get(ENV_TOKEN) or None,
        "workspace": env.get(ENV_WORKSPACE) or None,
        "agent": env.get(ENV_AGENT) or None,
        "jwt_kid": env.get(ENV_JWT_KID) or None,
        "jwt_private_key": key,
    }


def _read_profile(name: str, path: Path) -> dict[str, Any]:
    try:
        content = yaml.safe_load(path.read_text())
    except OSError as error:
        raise ConfigError(detail=f"Cannot read the profiles file {path}: {error.strerror}") from error
    except yaml.YAMLError as error:
        raise ConfigError(detail=f"The profiles file {path} is not valid YAML.") from error
    if not isinstance(content, dict):
        raise ConfigError(detail=f"The profiles file {path} is empty or not a mapping.")
    profiles = content.get("profiles")
    if isinstance(profiles, dict) and "default_profile" in content:
        selected = content["default_profile"] if name == "default" else name
        profile = profiles.get(selected)
    else:
        profile = content.get(name)
    if not isinstance(profile, dict):
        raise ConfigError(detail=f"The profiles file {path} has no profile {name!r}.")
    return profile
