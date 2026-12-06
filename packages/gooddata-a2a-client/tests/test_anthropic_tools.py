# (C) 2026 GoodData Corporation
import typing
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from gooddata_a2a_client.adapters import ToolOutput
from gooddata_a2a_client.adapters._core import AskTarget
from gooddata_a2a_client.adapters.anthropic_tools import AnthropicTool, build_anthropic_tool, tool_result
from gooddata_a2a_client.testing import FakeGoodDataServer
from pydantic import JsonValue

from tests.adapter_contract import READ_ONLY, AdapterContract, CallResult, make_agent

pytestmark = pytest.mark.anyio


class TestAnthropicContract(AdapterContract):
    def build(self, target: AskTarget, *, allow_writes: bool = False) -> AnthropicTool:
        return build_anthropic_tool(target, allow_writes=allow_writes)

    def schema(self, built: AnthropicTool) -> Mapping[str, JsonValue]:
        schema = built.definition["input_schema"]
        assert isinstance(schema, dict)
        return schema

    async def call(
        self, built: AnthropicTool, arguments: Mapping[str, JsonValue], *, user: str | None, thread: str | None
    ) -> CallResult:
        block = {"type": "tool_use", "id": "toolu_1", "name": "ask_analytics", "input": dict(arguments)}
        output = await built.run(block, user=user, thread=thread)
        result = tool_result(block, output)
        assert result["type"] == "tool_result"
        assert result["tool_use_id"] == "toolu_1"
        content = result["content"]
        assert isinstance(content, list)
        assert isinstance(content[0], dict)
        text = content[0]["text"]
        assert isinstance(text, str)
        return CallResult(is_error=result["is_error"] is True, text=text, data=output.to_json())


async def test_the_sdks_tool_use_object_is_read_like_a_mapping() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    tool = build_anthropic_tool(make_agent(server, write=READ_ONLY))
    block = SimpleNamespace(type="tool_use", id="toolu_2", name="ask_analytics", input={"question": "Top 5"})
    result = await tool.dispatch(block, user="jane")
    assert result["tool_use_id"] == "toolu_2"
    assert result["is_error"] is False


@pytest.mark.parametrize("block", [{"id": "toolu_3"}, {"id": "toolu_3", "input": "Top 5"}, SimpleNamespace(id="x")])
async def test_a_block_without_an_input_object_is_an_error_result(block: Any) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    result = await build_anthropic_tool(make_agent(server, write=READ_ONLY)).dispatch(block, user="jane")
    assert result["is_error"] is True
    assert server.posts == []


def test_the_definition_and_result_match_the_anthropic_sdk_types() -> None:
    types = pytest.importorskip("anthropic.types")
    pydantic = pytest.importorskip("pydantic")
    definition = build_anthropic_tool(make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)).definition
    pydantic.TypeAdapter(types.ToolParam).validate_python(definition)
    assert set(definition) <= set(typing.get_type_hints(types.ToolParam))
    result = tool_result({"id": "toolu_1"}, ToolOutput(text="x"))
    pydantic.TypeAdapter(types.ToolResultBlockParam).validate_python(result)
    assert set(result) <= set(typing.get_type_hints(types.ToolResultBlockParam))
