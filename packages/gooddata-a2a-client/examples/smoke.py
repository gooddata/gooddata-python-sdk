# (C) 2026 GoodData Corporation
"""Smoke check: one short pass through each surface of the client, one line per check.

By default it runs against the fake GoodData server that ships with the package: no network, no
credentials, safe to run as often as you like.

    python smoke.py

With --live it asks your organization, one question per check, a pause between checks, and it
stops at the first failure. Every check is a real agent turn, so keep runs few.

    export GOODDATA_HOST=https://analytics.example.com GOODDATA_TOKEN=... GOODDATA_WORKSPACE=...
    export GOODDATA_AGENT=a2a-client-example
    python smoke.py --live --only core,openai

Checks whose framework is not installed are skipped: install the `langchain`, `langgraph` or `mcp`
extra to run them. Exit code 0 when nothing failed, 1 when a check failed, 2 for a setup error.
"""

import argparse
import asyncio
import importlib.util
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

from gooddata_a2a_client import (
    AgentConfig,
    Answer,
    Final,
    GoodDataAgent,
    GoodDataAgentError,
    Progress,
    WritePolicy,
)
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario

QUESTION = "Top 5 products by revenue"
FOLLOW_UP = "Show only the top 3 of those"
OK_STATES = ("completed", "input-required")
READ_ONLY = WritePolicy(read_only=True)
VERBOSE = False


class Skip(Exception):
    """The check cannot run here, such as when its framework is not installed."""


def thread(name: str) -> str:
    return f"smoke-{name}-{uuid.uuid4().hex[:8]}"


def need(module: str, extra: str) -> None:
    if importlib.util.find_spec(module) is None:
        raise Skip(f"install the `{extra}` extra")


def check_answer(answer: Answer) -> str:
    if answer.error is not None or answer.state not in OK_STATES:
        code = answer.error.code if answer.error else answer.state
        raise AssertionError(f"state={answer.state} error={code}")
    if not answer.text.strip():
        raise AssertionError("empty answer text")
    trace = answer.provenance.trace_id if answer.provenance else None
    return f"state={answer.state} charts={len(answer.charts)} trace={trace}"


def check_tool_output(output: Any) -> str:
    data = output.to_json()
    if data.get("error"):
        raise AssertionError(f"tool error: {data['error']}")
    if not str(data.get("text", "")).strip():
        raise AssertionError("empty tool text")
    return f"charts={len(data.get('charts') or [])} needs_input={data.get('needs_input')}"


async def core(agent: GoodDataAgent, user: str) -> str:
    """Ask, then follow up on the same thread: the follow-up must continue the conversation."""
    chat = thread("core")
    first = await agent.ask(QUESTION, user=user, thread=chat)
    detail = check_answer(first)
    follow = await agent.ask(FOLLOW_UP, user=user, thread=chat)
    check_answer(follow)
    if not first.context_id or follow.context_id != first.context_id:
        raise AssertionError("the follow-up started a new conversation")
    return f"{detail}; follow-up kept the conversation"


async def stream(agent: GoodDataAgent, user: str) -> str:
    """Stream one question: progress lines first, then one final answer."""
    progress, final = 0, None
    async for event in agent.stream(QUESTION, user=user, thread=thread("stream")):
        if isinstance(event, Progress):
            progress += 1
        elif isinstance(event, Final):
            final = event.answer
    if final is None:
        raise AssertionError("the stream ended without a final answer")
    return f"{check_answer(final)} progress_lines={progress}"


async def guards(agent: GoodDataAgent, user: str) -> str:
    """Refusals that never reach GoodData: a model-named user and an unguarded write policy."""
    tool = agent.openai_tool()
    arguments = json.dumps({"question": "q", "user": "ceo@example.com"})
    call = {"function": {"name": "ask_analytics", "arguments": arguments}}
    refused = await tool.run(call, user=user)
    if refused.error is None or refused.error.code != "IdentityArgumentRejected":
        raise AssertionError("a tool call naming a user was not refused")
    async with GoodDataAgent(agent.config) as unguarded:
        try:
            unguarded.openai_tool()
        except GoodDataAgentError:
            pass
        else:
            raise AssertionError("a tool was built over an agent with no write policy")
    return "user argument refused; unguarded tool refused"


async def openai(agent: GoodDataAgent, user: str) -> str:
    tool = agent.openai_tool()
    arguments = json.dumps({"question": QUESTION})
    call = {"id": "c1", "type": "function", "function": {"name": "ask_analytics", "arguments": arguments}}
    return check_tool_output(await tool.run(call, user=user, thread=thread("openai")))


async def anthropic(agent: GoodDataAgent, user: str) -> str:
    tool = agent.anthropic_tool()
    block = {"type": "tool_use", "id": "t1", "name": "ask_analytics", "input": {"question": QUESTION}}
    return check_tool_output(await tool.run(block, user=user, thread=thread("anthropic")))


async def langchain(agent: GoodDataAgent, user: str) -> str:
    need("langchain_core", "langchain")
    tool = agent.as_langchain_tool()
    message = await tool.ainvoke(
        {"name": "ask_analytics", "args": {"question": QUESTION}, "id": "lc1", "type": "tool_call"},
        {"configurable": {"user": user, "thread_id": thread("langchain")}},
    )
    if getattr(message, "status", None) == "error":
        raise AssertionError(f"tool error: {str(message.content)[:120]}")
    return check_tool_output(_Artifact(message.artifact))


async def langgraph(agent: GoodDataAgent, user: str) -> str:
    need("langgraph", "langgraph")
    graphs = importlib.import_module("langgraph.graph")
    memory = importlib.import_module("langgraph.checkpoint.memory")
    adapter = importlib.import_module("gooddata_a2a_client.adapters.langgraph")

    class State(adapter.GoodDataGraphState):
        question: str

    # Typed as Any: ty does not yet accept a TypedDict for StateGraph's state type.
    state_graph: Any = graphs.StateGraph
    builder = state_graph(State)
    builder.add_node("gooddata", agent.as_langgraph_node())
    builder.add_edge(graphs.START, "gooddata")
    builder.add_edge("gooddata", graphs.END)
    graph = builder.compile(checkpointer=memory.MemorySaver())
    result = await graph.ainvoke({"question": QUESTION}, {"configurable": {"user": user, "thread_id": thread("lg")}})
    if result.get("gd_error"):
        raise AssertionError(f"node error: {result['gd_error']}")
    if not str(result.get("gd_text") or "").strip():
        raise AssertionError("empty gd_text")
    return f"charts={len(result.get('gd_charts') or [])} pending={bool(result.get('gd_pending'))}"


async def mcp(agent: GoodDataAgent, user: str) -> str:
    """The MCP server through the MCP SDK's own client, in process: both tools, then one question."""
    need("mcp", "mcp")
    mcp_sdk = importlib.import_module("mcp")

    server = agent.as_mcp_server(identity_from=lambda ctx: user)
    quiet_logs()  # the MCP server turns on INFO logging when it is built
    async with mcp_sdk.Client(server) as client:
        names = sorted(t.name for t in (await client.list_tools()).tools)
        if names != ["ask_analytics", "list_workspaces"]:
            raise AssertionError(f"unexpected tools: {names}")
        listed = await client.call_tool("list_workspaces", {})
        if listed.is_error:
            raise AssertionError(f"list_workspaces failed: {first_text(listed)}")
        asked = await client.call_tool("ask_analytics", {"question": QUESTION})
        if asked.is_error:
            raise AssertionError(f"ask_analytics failed: {first_text(asked)}")
    workspaces = len((listed.structured_content or {}).get("workspaces", []))
    return f"tools={names} workspaces={workspaces}"


def quiet_logs() -> None:
    if not VERBOSE:
        logging.getLogger().setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)


def first_text(result: Any) -> str:
    return str(getattr(result.content[0], "text", ""))[:120] if result.content else ""


class _Artifact:
    """Lets `check_tool_output` read a LangChain artifact, which is already `ToolOutput.to_json()`."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def to_json(self) -> dict[str, Any]:
        return self._data


Check = Callable[[GoodDataAgent, str], Awaitable[str]]
CHECKS: dict[str, Check] = {
    "core": core,
    "stream": stream,
    "guards": guards,
    "openai": openai,
    "anthropic": anthropic,
    "langchain": langchain,
    "langgraph": langgraph,
    "mcp": mcp,
}
# Agent turns each check sends (core asks twice); guards sends none.
TURNS = {"core": 2, "guards": 0}


def fake_server(turns: int) -> FakeGoodDataServer:
    scenario = WorkspaceScenario(title="Sales", description="Orders and revenue", streams=["chart_follow_up"] * turns)
    return FakeGoodDataServer(
        scenarios={"sales": scenario, "support": WorkspaceScenario(title="Support")},
        workspace="sales",
        titles={"metric/net_sales": "Net Sales"},
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", action="store_true", help="ask your organization instead of the fake server")
    parser.add_argument("--only", help=f"comma-separated checks to run: {','.join(CHECKS)}")
    parser.add_argument("--user", default="smoke", help="the end user to ask as (with per-user JWT, an email)")
    parser.add_argument("--pause", type=float, default=None, help="seconds between checks (default 30 live, 0 fake)")
    parser.add_argument("--keep-going", action="store_true", help="run the remaining checks after a failure")
    parser.add_argument("--verbose", action="store_true", help="show the library's and the HTTP client's logs")
    args = parser.parse_args()
    global VERBOSE
    VERBOSE = args.verbose
    logging.basicConfig(
        level=logging.INFO if VERBOSE else logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )

    names = [n.strip() for n in args.only.split(",")] if args.only else list(CHECKS)
    unknown = [n for n in names if n not in CHECKS]
    if unknown:
        parser.error(f"unknown checks: {', '.join(unknown)}")
    pause = args.pause if args.pause is not None else (30.0 if args.live else 0.0)
    turns = sum(TURNS.get(n, 1) for n in names)

    async with AsyncExitStack() as stack:
        if args.live:
            try:
                agent = GoodDataAgent.from_env(write=READ_ONLY)
            except GoodDataAgentError as error:
                print(f"cannot connect: {error}")
                return 2
            print(f"live: {agent.config.host} workspace={agent.config.workspace} agent={agent.config.agent}")
            print(f"{len(names)} checks, up to {turns} agent turns, {pause:.0f}s apart")
        else:
            server = fake_server(turns)
            http = await stack.enter_async_context(server.client())
            no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
            config = AgentConfig(host=server.host, token="any", workspace="sales", agent="demo", retry=no_wait)
            agent = GoodDataAgent(config, http=http, write=READ_ONLY)
            print("fake GoodData server (no network); pass --live to ask your organization")
        await stack.enter_async_context(agent)

        failed = 0
        for index, name in enumerate(names):
            if index and pause and TURNS.get(name, 1):
                await asyncio.sleep(pause)
            started = time.monotonic()
            try:
                detail = await CHECKS[name](agent, args.user)
                status = "PASS"
            except Skip as reason:
                status, detail = "SKIP", str(reason)
            except Exception as error:  # report every failure the same way, then decide whether to stop
                status, detail = "FAIL", f"{type(error).__name__}: {error}"
            print(f"{status:4}  {name:<10} {time.monotonic() - started:5.1f}s  {detail}")
            if status == "FAIL":
                failed += 1
                if args.live and not args.keep_going:
                    print("stopping after the first failure (--keep-going to continue)")
                    break
    print(f"{'FAILED' if failed else 'OK'}: {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
