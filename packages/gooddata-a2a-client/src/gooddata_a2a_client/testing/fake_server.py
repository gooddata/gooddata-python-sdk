# (C) 2026 GoodData Corporation
"""An in-process stand-in for GoodData's A2A endpoint, built on `httpx.MockTransport`.

It serves the agent card from the endpoint URL, replays recorded streams for A2A 0.3 and 1.0
(picked per request by the `A2A-Version` header, as the real server does), answers the user and
object lookups the client makes, and records every request so tests can assert what was sent.

With `scenarios`, it serves several workspaces at once, each with its own streams, delay and
directory entries (workspace, datasets, metrics and the agents a user can use), shaped as GoodData
Cloud answers them.
"""

from __future__ import annotations

import asyncio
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
    "analyticalDashboards": "dashboard",
    "visualizationObjects": "visualization",
}


@dataclass(frozen=True)
class DirectoryEntry:
    """A dataset or metric the fake server lists for a workspace."""

    id: str
    title: str
    description: str = ""


@dataclass(frozen=True)
class WorkspaceScenario:
    """How one workspace of a multi-workspace fake server behaves.

    Attributes:
        streams: Recorded stream names replayed by this workspace's POSTs, in order. Their context
            id is replaced: a new question gets `ctx-<workspace>-<n>`, a follow-up keeps the one it sent.
        delay_s: How long each POST waits before answering; long enough to make a client time out.
        post_failures: What this workspace's next POSTs fail with, as `FakeGoodDataServer.post_failures`.
        title: The workspace name.
        description: The workspace description.
        parent: The parent workspace id.
        datasets: The datasets the workspace lists; their titles also resolve `dataset/<id>`.
        metrics: The metrics the workspace lists; their titles also resolve `metric/<id>`.
        agents: The agents a user can use there, as `GET /api/v1/ai/workspaces/{ws}/agents` lists them.
        model_readable: Whether its datasets and metrics can be listed; 403 when False.
        agents_readable: Whether its agents can be listed; 403 when False.
    """

    streams: Sequence[str] = ()
    delay_s: float = 0.0
    post_failures: Sequence[Failure] = ()
    title: str = ""
    description: str = ""
    parent: str | None = None
    datasets: Sequence[DirectoryEntry] = ()
    metrics: Sequence[DirectoryEntry] = ()
    agents: Sequence[Mapping[str, Any]] = ()
    model_readable: bool = True
    agents_readable: bool = True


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
        titles: Object reference such as `metric/net_sales` to its title, served by the entities API
            of `workspace` and of every scenario workspace.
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
        profiles: Opaque token to the user id the profile endpoint returns for it, as for tokens a
            platform got from GoodData's OAuth. With it set, an opaque token not listed gets 401.
        scenarios: Workspace id to its behaviour, to serve several workspaces; the A2A endpoint of
            `workspace` keeps replaying `streams`.
        visible: Caller (a JWT's `sub`, or a static token itself) to the scenario workspaces it may
            open; a caller not listed sees every scenario workspace.
        requests: Every request received, in order.
        max_in_flight: The most scenario POSTs that were being answered at once.
        cancelled: Scenario workspaces whose POST the client gave up on while it waited.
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
    profiles: Mapping[str, str] = field(default_factory=dict)
    scenarios: Mapping[str, WorkspaceScenario] = field(default_factory=dict)
    visible: Mapping[str, Sequence[str]] = field(default_factory=dict)
    requests: list[RecordedRequest] = field(default_factory=list)
    max_in_flight: int = 0
    cancelled: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._failures: deque[Failure] = deque(self.post_failures)
        self._turn = 0
        self._scenario_failures = {ws: deque(sc.post_failures) for ws, sc in self.scenarios.items()}
        self._scenario_turns = dict.fromkeys(self.scenarios, 0)
        self._contexts = dict.fromkeys(self.scenarios, 0)
        self._in_flight = 0

    @property
    def transport(self) -> httpx.MockTransport:
        """An httpx transport that routes every request to this server.

        With a scenario that has a delay, it serves async clients only.
        """
        if any(scenario.delay_s > 0 for scenario in self.scenarios.values()):
            return httpx.MockTransport(self._dispatch)
        return httpx.MockTransport(self.handle)

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        """Return an `httpx.AsyncClient` wired to this server.

        Args:
            **kwargs: Passed to `httpx.AsyncClient`.

        Returns:
            The client; close it when done.
        """
        return httpx.AsyncClient(transport=self.transport, **kwargs)

    def endpoint(self, agent: str | None = None, *, workspace: str | None = None) -> str:
        """Return the A2A endpoint URL of the workspace, or of a named agent in it."""
        base = f"{self.host}/api/v1/ai/workspaces/{workspace or self.workspace}/a2a"
        return f"{base}/agents/{agent}" if agent else base

    def posts_to(self, workspace: str) -> list[RecordedRequest]:
        """The POST requests one workspace received, in order."""
        prefix = f"/api/v1/ai/workspaces/{workspace}/a2a"
        return [r for r in self.posts if r.path == prefix or r.path.startswith(f"{prefix}/")]

    async def _dispatch(self, request: httpx.Request) -> httpx.Response:
        workspace = self._scenario_workspace(request)
        if request.method == "POST" and workspace is not None and self.scenarios[workspace].delay_s > 0:
            return await self._delayed(request, workspace)
        return self.handle(request)

    async def _delayed(self, request: httpx.Request, workspace: str) -> httpx.Response:
        self._in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self._in_flight)
        try:
            await asyncio.sleep(self.scenarios[workspace].delay_s)
        except asyncio.CancelledError:
            self.cancelled.append(workspace)
            raise
        finally:
            self._in_flight -= 1
        return self.handle(request)

    def _scenario_workspace(self, request: httpx.Request) -> str | None:
        parts = request.url.path.split("/")
        # /api/v1/ai/workspaces/{ws}/a2a[/agents/{id}]
        if len(parts) >= 7 and parts[1:5] == ["api", "v1", "ai", "workspaces"] and parts[6] == "a2a":
            return parts[5] if parts[5] in self.scenarios else None
        return None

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
        scenario_workspace = self._scenario_workspace(request)
        if scenario_workspace is not None:
            return self._scenario_a2a(request, body, scenario_workspace)
        if request.method == "GET" and self.scenarios:
            directory = self._directory(request)
            if directory is not None:
                return directory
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

    def _scenario_a2a(self, request: httpx.Request, body: Any, workspace: str) -> httpx.Response:
        if not self._may_open(request, workspace):
            return httpx.Response(403, json={"title": "Forbidden", "status": 403})
        rest = request.url.path.split("/a2a", 1)[1]
        agent = rest.removeprefix("/agents/") if rest else None
        if request.method == "GET":
            return self._card(agent, workspace=workspace)
        failures = self._scenario_failures[workspace]
        if failures:
            failure = failures.popleft()
            if isinstance(failure, int):
                return httpx.Response(
                    failure, json={"title": httpx.codes.get_reason_phrase(failure), "status": failure}
                )
            raise failure("injected by FakeGoodDataServer", request=request)
        protocol: Literal["1.0", "0.3"] = "1.0" if request.headers.get("a2a-version") == "1.0" else "0.3"
        request_id = body.get("id") if isinstance(body, dict) else None
        turns = [turn for name in self.scenarios[workspace].streams for turn in load_stream(name, protocol)]
        index = self._scenario_turns[workspace]
        if index >= len(turns):
            return _rpc_error(request_id, -32603, f"FakeGoodDataServer has no more turns for {workspace}.")
        self._scenario_turns[workspace] += 1
        message = body.get("params", {}).get("message", {}) if isinstance(body, dict) else {}
        context_id = message.get("contextId") if isinstance(message, dict) else None
        if not context_id:
            self._contexts[workspace] += 1
            context_id = f"ctx-{workspace}-{self._contexts[workspace]}"
        recorded = _context_id(turns[index].events)
        content = ""
        for event in turns[index].events:
            text = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": event})
            content += f"data: {text.replace(recorded, context_id) if recorded else text}\n\n"
        return httpx.Response(200, content=content.encode(), headers={"content-type": "text/event-stream"})

    def _caller(self, request: httpx.Request) -> str:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        parts = token.split(".")
        if len(parts) == 3:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            return str(claims.get("sub"))
        return token

    def _may_open(self, request: httpx.Request, workspace: str) -> bool:
        allowed = self.visible.get(self._caller(request))
        return allowed is None or workspace in allowed

    def _directory(self, request: httpx.Request) -> httpx.Response | None:
        path = request.url.path
        if path == "/api/v1/entities/workspaces":
            return self._workspace_list(request)
        for workspace in self.scenarios:
            entity = f"/api/v1/entities/workspaces/{workspace}"
            if path == f"/api/v1/ai/workspaces/{workspace}/agents":
                if not self._may_open(request, workspace) or not self.scenarios[workspace].agents_readable:
                    return httpx.Response(403, json={"title": "Forbidden", "status": 403})
                return httpx.Response(200, json={"agents": [dict(a) for a in self.scenarios[workspace].agents]})
            if path in (f"{entity}/datasets", f"{entity}/metrics"):
                if not self._may_open(request, workspace) or not self.scenarios[workspace].model_readable:
                    return httpx.Response(403, json={"title": "Forbidden", "status": 403})
                kind = path.rsplit("/", 1)[1]
                entries = getattr(self.scenarios[workspace], kind)
                singular = _OBJECT_KINDS[kind]
                data = [
                    {
                        "id": e.id,
                        "type": singular,
                        "attributes": {"title": e.title, "description": e.description},
                        "meta": {"origin": {"originType": "NATIVE", "originId": workspace}},
                    }
                    for e in entries
                ]
                return _page(request, data)
            if path.startswith(f"{entity}/") and "/" in path.removeprefix(f"{entity}/"):
                if not self._may_open(request, workspace):
                    return httpx.Response(403, json={"title": "Forbidden", "status": 403})
                return self._object(path.removeprefix(f"{entity}/"), self._scenario_titles(workspace))
        return None

    def _scenario_titles(self, workspace: str) -> dict[str, str]:
        scenario = self.scenarios[workspace]
        listed = {
            f"{_OBJECT_KINDS[kind]}/{e.id}": e.title
            for kind in ("datasets", "metrics")
            for e in getattr(scenario, kind)
        }
        return {**self.titles, **listed}

    def _workspace_list(self, request: httpx.Request) -> httpx.Response:
        data: list[dict[str, Any]] = []
        parents: dict[str, dict[str, Any]] = {}
        for workspace, scenario in self.scenarios.items():
            if not self._may_open(request, workspace):
                continue
            attributes: dict[str, Any] = {"name": scenario.title or workspace}
            if scenario.description:
                attributes["description"] = scenario.description
            item: dict[str, Any] = {"id": workspace, "type": "workspace", "attributes": attributes}
            if scenario.parent:
                item["relationships"] = {"parent": {"data": {"id": scenario.parent, "type": "workspace"}}}
                parents[scenario.parent] = {
                    "id": scenario.parent,
                    "type": "workspace",
                    "attributes": {"name": scenario.parent},
                }
            data.append(item)
        response = _page(request, data)
        if parents and request.url.params.get("include") == "parent":
            document = json.loads(response.content)
            document["included"] = list(parents.values())
            return httpx.Response(200, json=document)
        return response

    def _card(self, agent: str | None, *, workspace: str | None = None) -> httpx.Response:
        if agent is not None and self.agents is not None and agent not in self.agents:
            return httpx.Response(404, json={"title": "Not Found", "status": 404, "detail": "Agent not found"})
        if self.card in ("dual", "v03"):
            template = resources.files(_PACKAGE).joinpath("cards", f"{self.card}.json").read_text(encoding="utf-8")
            endpoint = self.endpoint(agent, workspace=workspace)
            text = template.replace("{endpoint}", endpoint).replace("{host}", self.host)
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
            if self.profiles and token not in self.profiles:
                return httpx.Response(401, json={"title": "Unauthorized", "status": 401})
            user_id = self.profiles.get(token, self.profile_user)
            return httpx.Response(200, json={"userId": user_id, "organizationId": "org"})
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

    def _object(self, rest: str, titles: Mapping[str, str] | None = None) -> httpx.Response:
        kind, _, object_id = rest.partition("/")
        singular = _OBJECT_KINDS.get(kind)
        title = (self.titles if titles is None else titles).get(f"{singular}/{object_id}") if singular else None
        if title is None:
            return httpx.Response(404, json={"title": "Not Found", "status": 404})
        return httpx.Response(200, json={"data": {"id": object_id, "type": singular, "attributes": {"title": title}}})


def _rpc_error(request_id: Any, code: int, message: str) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def _page(request: httpx.Request, data: list[dict[str, Any]]) -> httpx.Response:
    # GoodData links a next page even from the last one.
    size = int(request.url.params.get("size", "100"))
    page = int(request.url.params.get("page", "0"))
    items = data[page * size : (page + 1) * size]
    following = f"{request.url.copy_merge_params({'page': page + 1})}"
    return httpx.Response(200, json={"data": items, "links": {"self": str(request.url), "next": following}})


def _context_id(events: Sequence[Any]) -> str | None:
    for event in events:
        found = _find_context(event)
        if found:
            return found
    return None


def _find_context(value: Any) -> str | None:
    if isinstance(value, dict):
        context = value.get("contextId")
        if isinstance(context, str) and context:
            return context
        for item in value.values():
            found = _find_context(item)
            if found:
                return found
    if isinstance(value, list):
        for item in value:
            found = _find_context(item)
            if found:
                return found
    return None
