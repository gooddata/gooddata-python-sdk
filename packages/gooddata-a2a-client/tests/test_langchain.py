# (C) 2026 GoodData Corporation
from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import pytest
from gooddata_a2a_client import ConfigError, GoodDataAgent, IdentityMissing
from gooddata_a2a_client.adapters._core import AskTarget
from gooddata_a2a_client.federation import FederatedAgent
from gooddata_a2a_client.testing import FakeGoodDataServer
from pydantic import JsonValue

from tests.adapter_contract import READ_ONLY, AdapterContract, CallResult, make_agent

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

pytestmark = pytest.mark.anyio

langchain_tools = pytest.importorskip("langchain_core.tools")
messages = pytest.importorskip("langchain_core.messages")


def tool_call(arguments: Mapping[str, JsonValue], call_id: str = "call_1") -> dict[str, Any]:
    return {"type": "tool_call", "id": call_id, "name": "ask_analytics", "args": dict(arguments)}


def configurable(user: str | None, thread: str | None) -> RunnableConfig:
    return {"configurable": {"user": user, "thread_id": thread}}


class TestLangChainContract(AdapterContract):
    def build(self, target: AskTarget, *, allow_writes: bool = False) -> Any:
        assert isinstance(target, (GoodDataAgent, FederatedAgent))
        return target.as_langchain_tool(allow_writes=allow_writes)  # the mixin method, as users call it

    def schema(self, built: Any) -> Mapping[str, JsonValue]:
        assert isinstance(built.args_schema, dict)
        return built.args_schema

    async def call(
        self, built: Any, arguments: Mapping[str, JsonValue], *, user: str | None, thread: str | None
    ) -> CallResult:
        message = await built.ainvoke(tool_call(arguments), config=configurable(user, thread))
        assert isinstance(message, messages.ToolMessage)
        assert isinstance(message.content, str)
        return CallResult(is_error=message.status == "error", text=message.content, data=message.artifact)


async def test_the_answer_is_content_and_the_charts_are_the_artifact() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], titles={"metric/net_sales": "Net Sales"})
    tool = make_agent(server, write=READ_ONLY).as_langchain_tool()
    assert isinstance(tool, langchain_tools.StructuredTool)
    message = await tool.ainvoke(tool_call({"question": "Top 5"}), config=configurable("jane", "t"))
    assert "Net Sales" in message.content
    assert message.artifact["charts"][0]["row_count"] == 5
    assert message.status == "success"


async def test_a_run_without_a_user_in_its_config_is_a_setup_error() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    tool = make_agent(server, write=READ_ONLY).as_langchain_tool()
    with pytest.raises(IdentityMissing):
        await tool.ainvoke(tool_call({"question": "Top 5"}), config=configurable(None, "t"))
    assert server.posts == []


async def test_your_own_readers_choose_the_user_and_the_thread() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up", "chart_follow_up"])
    tool = make_agent(server, write=READ_ONLY).as_langchain_tool(
        user_from=lambda config: config.get("metadata", {})["tenant_user"],
        thread_from=lambda config: config.get("metadata", {})["chat"],
    )
    config: RunnableConfig = {"metadata": {"tenant_user": "jane", "chat": "c42"}}
    first = await tool.ainvoke(tool_call({"question": "Top 5"}), config=config)
    await tool.ainvoke(tool_call({"question": "And the bottom 3?"}, "call_2"), config=config)
    assert first.status == "success"
    contexts = [p.body["params"]["message"].get("contextId") for p in server.posts]
    assert contexts[0] is None
    assert contexts[1] is not None


def test_without_the_extra_the_method_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "gooddata_a2a_client.adapters.langchain", raising=False)
    monkeypatch.setitem(sys.modules, "langchain_core.runnables", None)
    agent = make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)
    with pytest.raises(ConfigError, match=r"gooddata-a2a-client\[langchain\]"):
        agent.as_langchain_tool()
