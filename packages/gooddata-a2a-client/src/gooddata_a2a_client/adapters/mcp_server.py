# (C) 2026 GoodData Corporation
"""GoodData's agent as an MCP server: `ask_analytics` and `list_workspaces`.

Needs the `mcp` extra: `pip install gooddata-a2a-client[mcp]` (MCP Python SDK 2.x).

Build it with `agent.as_mcp_server(identity_from=...)` and mount `server.streamable_http_app()` in
your ASGI app behind your MCP auth, or run it with `await agent.serve_mcp(...)`. The end user comes
from `identity_from(ctx)`, which reads the verified request context, such as the subject of the
access token your `token_verifier` checked (`verified_subject`). It never comes from tool
arguments or headers: a call with any argument the tool does not declare is refused before
anything is sent.
"""

# No `from __future__ import annotations`: MCPServer finds the `Context` parameter by its annotation.
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from typing import Any, Literal

from mcp.server import ServerRequestContext
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.context import CallNext, HandlerResult
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.tools import Tool
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp_types import CallToolResult, TextContent
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import JsonValue
from starlette.requests import Request

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client._relay import relay
from gooddata_a2a_client.adapters._core import (
    RESERVED_ARGS,
    AskTarget,
    ToolOutput,
    ToolSpec,
    answer_output,
    check_arguments,
    error_output,
    require_write_guard,
    tool_spec,
)
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import Answer
from gooddata_a2a_client.discovery import WorkspaceDirectory
from gooddata_a2a_client.errors import (
    ConfigError,
    GoodDataAgentError,
    IdentityArgumentRejected,
    IdentityMissing,
    ToolArgumentError,
)
from gooddata_a2a_client.federation.agent import FederatedAgent
from gooddata_a2a_client.federation.models import FederatedAnswer, FederatedFinal, WorkspaceEvent
from gooddata_a2a_client.surfaces.progress import ProgressThrottle
from gooddata_a2a_client.turn import Final, Progress

IdentityFrom = Callable[[Context], str | None | Awaitable[str | None]]
ThreadFrom = Callable[[Context], str | None]
Served = GoodDataAgent | FederatedAgent

ASK_DESCRIPTION = (
    "Answer a business question from GoodData analytics, as the current user and with that user's "
    "data permissions. Returns the answer as text, with any charts and their data. Each call may "
    "start a new conversation, so make the question stand on its own: keep the user's words and add "
    "what they refer to from earlier turns, such as the metric, filters or period. When the answer "
    "asks back, call again with the original question and the user's reply together."
)
"""The default description of the ask tool: most MCP clients send no session, so nothing links two calls."""
LIST_WORKSPACES = "list_workspaces"
LIST_DESCRIPTION = "List the GoodData workspaces the current user can ask about, with what each holds."
_NO_ARGUMENTS: Mapping[str, JsonValue] = {"type": "object", "properties": {}, "additionalProperties": False}


def verified_subject(ctx: Context) -> str | None:
    """Return the subject of the access token the server's auth verified, or None without one.

    A subject is unique only per issuer: with a `token_verifier` that accepts tokens from more
    than one issuer, write an `identity_from` that tells the issuers apart.
    """
    token = get_access_token()
    return token.subject if token is not None else None


def session_thread(ctx: Context) -> str | None:
    """Return the Streamable HTTP session id (`Mcp-Session-Id`), or None without a session.

    Only a session the transport created and checks counts: on the sessionless protocol and on
    stdio the client could send any id, so the answer is None and each question stands alone.
    """
    request_context = ctx.request_context
    if request_context.protocol_version not in HANDSHAKE_PROTOCOL_VERSIONS:
        return None
    request = request_context.request
    return request.headers.get(MCP_SESSION_ID_HEADER) if isinstance(request, Request) else None


def build_mcp_server(
    target: AskTarget,
    *,
    identity_from: IdentityFrom,
    thread_from: ThreadFrom = session_thread,
    spec: ToolSpec | None = None,
    directory: WorkspaceDirectory | None = None,
    name: str = "gooddata",
    progress_interval_s: float = 3.0,
    token_verifier: TokenVerifier | None = None,
    auth: AuthSettings | None = None,
    allow_writes: bool = False,
) -> MCPServer:
    """Build the MCP server; see `ToolMethods.as_mcp_server()`.

    Raises:
        ConfigError: The target is not a `GoodDataAgent` or `FederatedAgent`, its write policy is
            not guarded and `allow_writes` is not set, or `spec` lets the model name a workspace
            for a federated target.
    """
    require_write_guard(target, allow_writes=allow_writes)
    if not isinstance(target, GoodDataAgent | FederatedAgent):
        raise ConfigError(detail="The MCP server needs a GoodDataAgent or a FederatedAgent.")
    federated = isinstance(target, FederatedAgent)
    spec = spec or tool_spec(description=ASK_DESCRIPTION)
    if federated and spec.takes_workspace:
        raise ConfigError(detail="A federated target routes questions itself; use a spec without workspace_arg.")
    turns = _Turns(target, identity_from, thread_from, progress_interval_s)
    lister = _Workspaces(target, identity_from, directory)

    # `workspace: str`, not `str | None`: the SDK JSON-decodes any other string argument, which
    # would turn a checked "null" into None after the middleware let it through.
    async def ask(question: str, ctx: Context, workspace: str = "") -> CallToolResult:
        return await turns.ask(question, workspace or None, ctx)

    async def list_workspaces(ctx: Context) -> CallToolResult:
        return await lister.show(ctx)

    # Advertise the spec's schema (no `workspace` unless allowed, `additionalProperties: false`);
    # the middleware enforces it before validation, which would drop an undeclared argument.
    tools = [
        _tool(ask, spec.name, spec.description, spec.parameters),
        _tool(list_workspaces, LIST_WORKSPACES, LIST_DESCRIPTION, _NO_ARGUMENTS),
    ]
    return MCPServer(
        name,
        instructions="Ask GoodData's analytics agent business questions, as the signed-in user.",
        token_verifier=token_verifier,
        auth=auth,
        tools=tools,
        middleware=[_DeclaredArgumentsOnly(spec)],
    )


async def serve_mcp(
    target: AskTarget,
    *,
    transport: Literal["streamable-http", "stdio"] = "streamable-http",
    identity_from: IdentityFrom | None = None,
    user: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
    **options: Any,
) -> None:
    """Run the MCP server until cancelled; see `ToolMethods.serve_mcp()`.

    Raises:
        ConfigError: Streamable HTTP without `identity_from`, or stdio without a fixed `user` or
            with `identity_from`.
    """
    if transport == "stdio":
        if user is None or identity_from is not None:
            raise ConfigError(
                detail="stdio has no verified caller: pass a fixed user= for single-user local use, not identity_from."
            )
        fixed = user
        server = build_mcp_server(target, identity_from=lambda ctx: fixed, **options)
        await server.run_stdio_async()
        return
    if identity_from is None or user is not None:
        raise ConfigError(
            detail="Streamable HTTP serves many users: pass identity_from= reading the verified caller, not user=."
        )
    server = build_mcp_server(target, identity_from=identity_from, **options)
    await server.run_streamable_http_async(host=host, port=port, streamable_http_path=path)


class _DeclaredArgumentsOnly:
    """Refuses a tool call carrying an argument its tool does not declare, before validation drops it."""

    def __init__(self, spec: ToolSpec) -> None:
        self._spec = spec

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        if ctx.method != "tools/call" or not isinstance(ctx.params, Mapping):
            return await call_next(ctx)
        arguments = ctx.params.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            return _result(error_output(ToolArgumentError(detail="The tool call's arguments are not an object.")))
        name = ctx.params.get("name")
        try:
            if name == self._spec.name:
                check_arguments(self._spec, arguments)
            elif name == LIST_WORKSPACES and arguments:
                if RESERVED_ARGS.intersection(arguments):
                    raise IdentityArgumentRejected(detail=f"The call passed {', '.join(sorted(arguments))}.")
                raise ToolArgumentError(detail=f"{LIST_WORKSPACES} takes no arguments.")
        except ToolArgumentError as error:
            return _result(error_output(error))
        return await call_next(ctx)


class _Turns:
    def __init__(self, target: Served, identity_from: IdentityFrom, thread_from: ThreadFrom, interval_s: float) -> None:
        self._target = target
        self._identity_from = identity_from
        self._thread_from = thread_from
        self._interval_s = interval_s

    async def ask(self, question: str, workspace: str | None, ctx: Context) -> CallToolResult:
        user = await settle(self._identity_from(ctx))
        if not user:
            return _result(error_output(IdentityMissing(detail="identity_from found no verified caller.")))
        try:
            answer = await self._stream(question, user, self._thread_from(ctx), workspace, ctx)
        except GoodDataAgentError as error:
            return _result(error_output(error))
        return _result(answer_output(answer, workspace))

    async def _stream(
        self, question: str, user: str, thread: str | None, workspace: str | None, ctx: Context
    ) -> Answer | FederatedAnswer:
        throttle = ProgressThrottle(self._interval_s)
        steps = 0
        final: Answer | FederatedAnswer | None = None
        target = self._target
        if isinstance(target, GoodDataAgent):
            source = target.stream(question, user=user, thread=thread, workspace=workspace, safe=True)
        else:
            source = target.stream(question, user=user, thread=thread, safe=True)
        async with aclosing(relay(source, name="gooddata-mcp-turn")) as events:
            async for event in events:
                line: str | None = None
                if isinstance(event, Progress):
                    line = event.text
                elif isinstance(event, WorkspaceEvent) and isinstance(event.event, Progress):
                    line = event.event.text
                elif isinstance(event, Final | FederatedFinal):
                    final = event.answer
                shown = throttle.offer(line) if line else None
                if shown is not None:
                    steps += 1
                    await ctx.report_progress(steps, None, shown)
        if final is None:
            raise AssertionError("A turn always ends with its final answer.")
        return final


class _Workspaces:
    def __init__(self, target: Served, identity_from: IdentityFrom, directory: WorkspaceDirectory | None) -> None:
        self._target = target
        self._identity_from = identity_from
        self._directory = directory

    async def show(self, ctx: Context) -> CallToolResult:
        user = await settle(self._identity_from(ctx))
        if not user:
            return _result(error_output(IdentityMissing(detail="identity_from found no verified caller.")))
        try:
            rows = await self._rows(user)
        except GoodDataAgentError as error:
            return _result(error_output(error))
        text = "\n".join(f"- {r['title']} (`{r['id']}`)" + (f": {r['covers']}" if r["covers"] else "") for r in rows)
        return CallToolResult(
            content=[TextContent(type="text", text=text or "No workspaces are available to you.")],
            structured_content={"workspaces": list(rows)},
        )

    async def _rows(self, user: str) -> list[dict[str, str]]:
        target = self._target
        if isinstance(target, FederatedAgent):
            refs = await target.workspaces_for(user)
            return [{"id": r.id, "title": r.title, "covers": r.covers} for r in refs]
        if self._directory is None:
            # Only ids, titles and descriptions are shown: read no datasets or metrics.
            self._directory = WorkspaceDirectory(target, top_n=0)
        profiles = await self._directory.list(user=user)
        return [{"id": p.id, "title": p.title, "covers": p.description} for p in profiles]


def _tool(fn: Callable[..., Any], name: str, description: str, parameters: Mapping[str, JsonValue]) -> Tool:
    tool = Tool.from_function(fn, name=name, description=description, structured_output=False)
    return tool.model_copy(update={"parameters": dict(parameters)})


def _result(output: ToolOutput) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=output.text)],
        structured_content=output.to_json(),
        is_error=output.is_error,
    )
