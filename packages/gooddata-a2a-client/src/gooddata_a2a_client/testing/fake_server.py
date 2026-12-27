# (C) 2026 GoodData Corporation
"""An in-process stand-in for GoodData's A2A endpoint, built on `httpx.MockTransport`.

It serves the agent card from the endpoint URL, replays recorded streams for A2A 0.3 and 1.0
(picked per request by the `A2A-Version` header, as the real server does), answers the user and
object lookups the client makes, and records every request so tests can assert what was sent.
"""

from __future__ import annotations

import base64
import json
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Literal
from urllib.parse import unquote

import httpx

CardMode = Literal["dual", "v03", "unreachable", "flag_off", "unauthorized", "not_found"]
Failure = int | type[httpx.TransportError]

DEFAULT_HOST = "https://gooddata.example.com"
DEFAULT_WORKSPACE = "demo"

_PACKAGE = "gooddata_a2a_client.testing"
_STREAM_DIRS = {"1.0": "v10", "0.3": "v03"}
_METHODS = {"1.0": "SendStreamingMessage", "0.3": "message/stream"}
_FLAG_OFF_DETAIL = "The requested resource is not available unless the related feature flag is enabled."
_OBJECT_KINDS = {
    "metrics": "metric",
    "attributes": "attribute",
    "labels": "label",
    "facts": "fact",
    "datasets": "dataset",
}


@dataclass(frozen=True)
class RecordedTurn:
    """One recorded turn: the question asked and the JSON-RPC `result` payloads streamed back."""

    question: str
    events: tuple[Any, ...]


def load_stream(name: str, protocol: Literal["1.0", "0.3"]) -> tuple[RecordedTurn, ...]:
    """Load a recorded stream shipped with the package.

    Args:
        name: The fixture name, such as `chart_follow_up` or `failed`.
        protocol: The A2A protocol version the stream was recorded with.

    Returns:
        The recorded turns, in order.
    """
    path = resources.files(_PACKAGE).joinpath("streams", _STREAM_DIRS[protocol], f"{name}.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    return tuple(RecordedTurn(question=t["question"], events=tuple(t["events"])) for t in document["turns"])


def stream_names() -> list[str]:
    """Return the names of every recorded stream shipped with the package."""
    directory = resources.files(_PACKAGE).joinpath("streams", "v10")
    return sorted(entry.name.removesuffix(".json") for entry in directory.iterdir() if entry.name.endswith(".json"))


@dataclass(frozen=True)
class RecordedRequest:
    """A request the fake server received."""

    method: str
    path: str
    params: Mapping[str, str]
    headers: Mapping[str, str]
    body: Any

    @property
    def authorization(self) -> str | None:
        """The `Authorization` header, or None."""
        return self.headers.get("authorization")

    @property
    def a2a_version(self) -> str | None:
        """The `A2A-Version` header, or None."""
        return self.headers.get("a2a-version")


@dataclass
class FakeGoodDataServer:
    """A fake GoodData host for offline tests.

    Example:
        ```python
        server = FakeGoodDataServer(streams=["chart_follow_up"])
        async with server.client() as http:
            ...  # point the client at server.host, with http as its HTTP client
        assert server.posts[0].authorization == "Bearer ..."
        ```

    Attributes:
        streams: Recorded stream names; each POST replays the next recorded turn, across the
            streams in order.
        card: How the agent card endpoint behaves: `dual` (0.3 and 1.0 interfaces, like GoodData
            Cloud today), `v03` (0.3 only), or a failure (`unreachable` = 503, `flag_off` = 400
            feature flag, `unauthorized` = 401, `not_found` = 404).
        host: The fake host URL.
        workspace: The workspace the endpoint serves.
        users: Email to GoodData user id, served by the users entity filter.
        titles: Object reference such as `metric/net_sales` to its title, served by the entities API.
        post_failures: What the next POSTs fail with before a turn is replayed: an HTTP status, or an
            `httpx.TransportError` subclass to raise.
        agents: The agent ids that exist; a card request for another named agent gets 404. None
            means every agent id exists.
        jwks: Registered key ids to the base64url modulus `n`, served by the JWK list. With it set,
            the profile endpoint refuses a JWT whose `kid` is not registered. None means the token
            is not an organization admin: the JWK list answers 403 and JWTs are not checked.
        llm_providers: How many LLM providers the organization has; None answers 403.
        workspace_access: Whether the workspace entity is visible to the caller.
        profile_user: The user id the profile endpoint returns for a static token; a JWT gets its `sub`.
        requests: Every request received, in order.
    """

    streams: Sequence[str] = ()
    card: CardMode = "dual"
    host: str = DEFAULT_HOST
    workspace: str = DEFAULT_WORKSPACE
    users: Mapping[str, str] = field(default_factory=dict)
    titles: Mapping[str, str] = field(default_factory=dict)
    post_failures: Sequence[Failure] = ()
    agents: Sequence[str] | None = None
    jwks: Mapping[str, str] | None = None
    llm_providers: int | None = 1
    workspace_access: bool = True
    profile_user: str = "admin"
    requests: list[RecordedRequest] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._failures: deque[Failure] = deque(self.post_failures)
        self._turn = 0

    @property
    def transport(self) -> httpx.MockTransport:
        """An httpx transport that routes every request to this server."""
        return httpx.MockTransport(self.handle)

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        """Return an `httpx.AsyncClient` wired to this server.

        Args:
            **kwargs: Passed to `httpx.AsyncClient`.

        Returns:
            The client; close it when done.
        """
        return httpx.AsyncClient(transport=self.transport, **kwargs)

    def endpoint(self, agent: str | None = None) -> str:
        """Return the A2A endpoint URL of the workspace, or of a named agent in it."""
        base = f"{self.host}/api/v1/ai/workspaces/{self.workspace}/a2a"
        return f"{base}/agents/{agent}" if agent else base

    @property
    def posts(self) -> list[RecordedRequest]:
        """The POST requests received, in order."""
        return [r for r in self.requests if r.method == "POST"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one request. Used as the `httpx.MockTransport` handler."""
        body = json.loads(request.content) if request.content else None
        self.requests.append(
            RecordedRequest(
                method=request.method,
                path=request.url.path,
                params=dict(request.url.params),
                headers={k.lower(): v for k, v in request.headers.items()},
                body=body,
            )
        )
        path = request.url.path
        a2a_prefix = f"/api/v1/ai/workspaces/{self.workspace}/a2a"
        if path == a2a_prefix or path.startswith(f"{a2a_prefix}/agents/"):
            agent = path.removeprefix(f"{a2a_prefix}/agents/") if path != a2a_prefix else None
            if request.method == "GET":
                return self._card(agent)
            if request.method == "POST":
                return self._post(request, body)
        if request.method == "GET" and path == "/api/v1/profile":
            return self._profile(request)
        if request.method == "GET" and path == "/api/v1/entities/jwks":
            if self.jwks is None:
                return httpx.Response(403, json={"title": "Forbidden", "status": 403})
            data = [
                {"id": kid, "attributes": {"content": {"kid": kid, "n": n, "alg": "RS256"}}}
                for kid, n in self.jwks.items()
            ]
            return httpx.Response(200, json={"data": data})
        if request.method == "GET" and path == "/api/v1/entities/llmProviders":
            if self.llm_providers is None:
                return httpx.Response(403, json={"title": "Forbidden", "status": 403})
            return httpx.Response(200, json={"data": [{"id": f"llm{i}"} for i in range(self.llm_providers)]})
        if request.method == "GET" and path == f"/api/v1/entities/workspaces/{self.workspace}":
            if not self.workspace_access:
                return httpx.Response(404, json={"title": "Not Found", "status": 404})
            return httpx.Response(200, json={"data": {"id": self.workspace, "type": "workspace"}})
        if request.method == "GET" and path == "/api/v1/entities/users":
            return self._users(request)
        if request.method == "GET" and path.startswith(f"/api/v1/entities/workspaces/{self.workspace}/"):
            return self._object(path.removeprefix(f"/api/v1/entities/workspaces/{self.workspace}/"))
        return httpx.Response(404, json={"title": "Not Found", "status": 404})

    def _card(self, agent: str | None) -> httpx.Response:
        if agent is not None and self.agents is not None and agent not in self.agents:
            return httpx.Response(404, json={"title": "Not Found", "status": 404, "detail": "Agent not found"})
        if self.card in ("dual", "v03"):
            template = resources.files(_PACKAGE).joinpath("cards", f"{self.card}.json").read_text(encoding="utf-8")
            text = template.replace("{endpoint}", self.endpoint(agent)).replace("{host}", self.host)
            return httpx.Response(200, content=text.encode(), headers={"content-type": "application/json"})
        status = {"unreachable": 503, "flag_off": 400, "unauthorized": 401, "not_found": 404}[self.card]
        detail = _FLAG_OFF_DETAIL if self.card == "flag_off" else httpx.codes.get_reason_phrase(status)
        return httpx.Response(
            status, json={"title": httpx.codes.get_reason_phrase(status), "status": status, "detail": detail}
        )

    def _post(self, request: httpx.Request, body: Any) -> httpx.Response:
        if self._failures:
            failure = self._failures.popleft()
            if isinstance(failure, int):
                return httpx.Response(
                    failure, json={"title": httpx.codes.get_reason_phrase(failure), "status": failure}
                )
            raise failure("injected by FakeGoodDataServer", request=request)
        protocol: Literal["1.0", "0.3"] = "1.0" if request.headers.get("a2a-version") == "1.0" else "0.3"
        request_id = body.get("id") if isinstance(body, dict) else None
        method = body.get("method") if isinstance(body, dict) else None
        if method != _METHODS[protocol]:
            return _rpc_error(request_id, -32601, f"Method {method!r} is not served for A2A {protocol}.")
        turn = self._next_turn(protocol)
        if turn is None:
            return _rpc_error(request_id, -32603, "FakeGoodDataServer has no more recorded turns.")
        content = "".join(
            f"data: {json.dumps({'jsonrpc': '2.0', 'id': request_id, 'result': event})}\n\n" for event in turn.events
        )
        return httpx.Response(200, content=content.encode(), headers={"content-type": "text/event-stream"})

    def _next_turn(self, protocol: Literal["1.0", "0.3"]) -> RecordedTurn | None:
        turns = [turn for name in self.streams for turn in load_stream(name, protocol)]
        if self._turn >= len(turns):
            return None
        self._turn += 1
        return turns[self._turn - 1]

    def _profile(self, request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        parts = token.split(".")
        if len(parts) != 3:
            return httpx.Response(200, json={"userId": self.profile_user, "organizationId": "org"})
        header, claims = (json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))) for p in parts[:2])
        if self.jwks is not None and header.get("kid") not in self.jwks:
            return httpx.Response(401, json={"title": "Unauthorized", "status": 401})
        return httpx.Response(200, json={"userId": claims.get("sub"), "organizationId": "org"})

    def _users(self, request: httpx.Request) -> httpx.Response:
        expression = unquote(request.url.params.get("filter", ""))
        email = expression.removeprefix("email=='").removesuffix("'").replace("\\'", "'").replace("\\\\", "\\")
        found = [
            {"id": user_id, "type": "user", "attributes": {"email": address}}
            for address, user_id in self.users.items()
            if address == email
        ]
        return httpx.Response(200, json={"data": found})

    def _object(self, rest: str) -> httpx.Response:
        kind, _, object_id = rest.partition("/")
        singular = _OBJECT_KINDS.get(kind)
        title = self.titles.get(f"{singular}/{object_id}") if singular else None
        if title is None:
            return httpx.Response(404, json={"title": "Not Found", "status": 404})
        return httpx.Response(200, json={"data": {"id": object_id, "type": singular, "attributes": {"title": title}}})


def _rpc_error(request_id: Any, code: int, message: str) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})
