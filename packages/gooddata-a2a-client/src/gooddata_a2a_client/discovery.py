# (C) 2026 GoodData Corporation
"""Find the agent: endpoint URL, agent card and the protocol version to speak."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx
from a2a.client.card_resolver import parse_agent_card
from a2a.compat.v0_3.versions import is_legacy_version
from a2a.types import AgentCapabilities, AgentCard, AgentInterface
from google.protobuf.json_format import ParseError

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.config import ProtocolVersion
from gooddata_a2a_client.errors import A2ANotEnabled, AgentNotFound, AuthRejected, ConfigError, ProtocolError
from gooddata_a2a_client.identity import Credential

_logger = get_logger(__name__)

# Cards cached at most; past it, expired cards go first, then the oldest.
_MAX_CACHED = 10_000

UNPINNED_WARNING = (
    "No agent id set for %s: GoodData answers with the most recently modified agent each user can access, "
    "so different users may get different agents. Set the agent id to pin one."
)

JSONRPC = "JSONRPC"
CARD_TTL_S = 600.0
_CARD_TIMEOUT_S = 30.0
_FALLBACK_VERSION = "0.3.0"


def endpoint_url(host: str, workspace: str, agent: str | None = None) -> str:
    """Build the A2A endpoint URL of a workspace, or of a named agent in it.

    Args:
        host: The normalized GoodData host.
        workspace: The workspace id.
        agent: The agent id; None for the workspace's default agent.

    Returns:
        `{host}/api/v1/ai/workspaces/{workspace}/a2a`, with `/agents/{agent}` when an agent is named.

    Raises:
        ConfigError: The workspace or the agent id is empty.
    """
    if not workspace.strip():
        raise ConfigError(detail="A workspace is required to ask GoodData's agent.")
    if agent is not None and not agent.strip():
        raise ConfigError(detail="The agent id is empty.")
    base = f"{host}/api/v1/ai/workspaces/{quote(workspace, safe='')}/a2a"
    return f"{base}/agents/{quote(agent, safe='')}" if agent else base


@dataclass(frozen=True)
class ResolvedAgent:
    """The agent to talk to, ready for an a2a-sdk client.

    Attributes:
        endpoint: The endpoint URL every request goes to.
        card: The agent card reduced to the one interface chosen, with its URL set to `endpoint`.
        protocol_version: The protocol version chosen.
        fallback: True when the card could not be fetched and a minimal 0.3 card stands in.
    """

    endpoint: str
    card: AgentCard
    protocol_version: Literal["1.0", "0.3"]
    fallback: bool = False


class Discovery:
    """Fetch, cache and read agent cards.

    GoodData serves the card with a GET on the endpoint URL itself, not under `/.well-known`. The
    card is fetched with the caller's credential and cached per endpoint and caller, since an unpinned
    endpoint answers each user with their own agent and a card read must not skip the user's own
    access check; it is used to pick the protocol version. When the card cannot be fetched because of a network error or a server error,
    a minimal 0.3 card stands in, so a transient card failure does not block the question.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        cache_ttl_s: float = CARD_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the resolver.

        Args:
            http: The client's shared HTTP pool.
            cache_ttl_s: How long a fetched card is reused.
            clock: Monotonic clock in seconds; injectable for tests.
        """
        self._http = http
        self._ttl_s = cache_ttl_s
        self._clock = clock
        self._cards: dict[tuple[str, str], tuple[dict[str, Any], float]] = {}
        self._warned_default: set[str] = set()

    async def resolve(
        self,
        endpoint: str,
        credential: Credential,
        protocol: ProtocolVersion = "auto",
    ) -> ResolvedAgent:
        """Return the agent behind `endpoint` with the protocol version to use.

        Args:
            endpoint: The endpoint URL, from `endpoint_url()`.
            credential: The caller's credential, used to fetch the card.
            protocol: `auto` takes 1.0 when the card offers it, else 0.3; `1.0` or `0.3` insists.

        Returns:
            The resolved agent.

        Raises:
            AuthRejected: GoodData refused the credential.
            A2ANotEnabled: A2A is switched off for the workspace.
            AgentNotFound: The workspace or the named agent does not exist for this user.
            ConfigError: `protocol` asks for a version the agent does not offer.
        """
        if "/agents/" not in endpoint and endpoint not in self._warned_default:
            self._warned_default.add(endpoint)
            _logger.warning(UNPINNED_WARNING, endpoint)
        document = await self._card_document(endpoint, credential)
        if document is None:
            if protocol == "1.0":
                raise ConfigError(detail="A2A 1.0 was requested, but the agent card could not be fetched.")
            return ResolvedAgent(endpoint, _minimal_card(endpoint), "0.3", fallback=True)
        try:
            card = parse_agent_card(dict(document))
        except (ParseError, ValueError, TypeError) as error:
            raise ProtocolError(detail=f"The agent card could not be read: {type(error).__name__}") from error
        return _choose(endpoint, card, protocol)

    def forget(self, endpoint: str | None = None) -> None:
        """Drop the cached card of one endpoint, or of every endpoint."""
        if endpoint is None:
            self._cards.clear()
        else:
            for key in [k for k in self._cards if k[0] == endpoint]:
                del self._cards[key]

    def _store(self, key: tuple[str, str], document: dict[str, Any], now: float) -> None:
        if len(self._cards) >= _MAX_CACHED:
            self._cards = {k: v for k, v in self._cards.items() if v[1] > now}
            while len(self._cards) >= _MAX_CACHED:
                del self._cards[next(iter(self._cards))]
        self._cards[key] = (document, now + self._ttl_s)

    async def _card_document(self, endpoint: str, credential: Credential) -> dict[str, Any] | None:
        now = self._clock()
        key = (endpoint, _caller(credential))
        cached = self._cards.get(key)
        if cached is not None and cached[1] > now:
            return cached[0]
        try:
            response = await self._http.get(
                endpoint,
                headers=request_headers(credential.authorization(), accept="application/json"),
                timeout=_CARD_TIMEOUT_S,
            )
        except httpx.TransportError as error:
            _logger.warning("Agent card unreachable (%s); assuming A2A 0.3.", type(error).__name__)
            return None
        _raise_for_card_status(response, agent_named="/agents/" in endpoint)
        if response.status_code == 429 or response.is_server_error:
            _logger.warning("Agent card returned HTTP %s; assuming A2A 0.3.", response.status_code)
            return None
        try:
            document = response.json()
        except ValueError:
            _logger.warning("Agent card is not JSON; assuming A2A 0.3.")
            return None
        if not isinstance(document, dict):
            raise ProtocolError(detail="The agent card is not a JSON object.")
        self._store(key, document, now)
        return document


def _raise_for_card_status(response: httpx.Response, *, agent_named: bool) -> None:
    status = response.status_code
    if status in (401, 403):
        raise AuthRejected(detail=f"Agent card returned HTTP {status}.")
    if status == 400 and "feature flag" in response.text.lower():
        raise A2ANotEnabled(detail="Agent card returned HTTP 400: the A2A feature flag is not enabled.")
    if status == 404:
        if agent_named:
            raise AgentNotFound(detail="Agent card returned HTTP 404 for the named agent.")
        raise AgentNotFound(
            "GoodData's agent is not available in this workspace for you.",
            detail="Agent card returned HTTP 404: the workspace does not exist or the user cannot access it.",
        )
    if response.is_client_error and status != 429:
        raise ProtocolError(detail=f"Agent card returned HTTP {status}: {response.text[:300]}")


def _choose(endpoint: str, card: AgentCard, protocol: ProtocolVersion) -> ResolvedAgent:
    jsonrpc = [i for i in card.supported_interfaces if (i.protocol_binding or JSONRPC).upper() == JSONRPC]
    v10 = next((i for i in jsonrpc if i.protocol_version.startswith("1.")), None)
    v03 = next((i for i in jsonrpc if is_legacy_version(i.protocol_version)), None)
    if protocol == "1.0" and v10 is None:
        raise ConfigError(detail="A2A 1.0 was requested, but the agent offers only 0.3.")
    if protocol == "0.3" and v03 is None:
        raise ConfigError(detail="A2A 0.3 was requested, but the agent does not offer it.")
    if protocol == "1.0" or (protocol == "auto" and v10 is not None):
        chosen, version = v10, "1.0"
    elif v03 is not None:
        chosen, version = v03, "0.3"
    else:
        raise ProtocolError(detail="The agent card offers no JSON-RPC interface for A2A 0.3 or 1.0.")
    reduced = AgentCard()
    reduced.CopyFrom(card)
    del reduced.supported_interfaces[:]
    # The configured endpoint wins over the card's URL: a proxied GoodData.CN may advertise an
    # internal address the client cannot reach.
    reduced.supported_interfaces.append(
        AgentInterface(
            url=endpoint, protocol_binding=JSONRPC, protocol_version=chosen.protocol_version if chosen else ""
        )
    )
    return ResolvedAgent(endpoint, reduced, version)


def _minimal_card(endpoint: str) -> AgentCard:
    return AgentCard(
        name="GoodData AI Agent",
        supported_interfaces=[
            AgentInterface(url=endpoint, protocol_binding=JSONRPC, protocol_version=_FALLBACK_VERSION)
        ],
        capabilities=AgentCapabilities(streaming=True),
    )


def _caller(credential: Credential) -> str:
    # The GoodData user when the provider knows it; otherwise a hash of the token, so callers of a
    # custom provider that returns different tokens without a user id never share a card.
    if credential.user_id:
        return f"user:{credential.user_id}"
    return "token:" + hashlib.sha256(credential.token.get_secret_value().encode()).hexdigest()
