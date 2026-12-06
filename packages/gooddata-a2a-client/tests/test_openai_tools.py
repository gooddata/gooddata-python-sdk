# (C) 2026 GoodData Corporation
import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from gooddata_a2a_client.adapters import AskTarget
from gooddata_a2a_client.adapters.openai_tools import OpenAITool, build_openai_tool, content
from gooddata_a2a_client.testing import FakeGoodDataServer
from pydantic import JsonValue

from tests.adapter_contract import READ_ONLY, AdapterContract, CallResult, make_agent

pytestmark = pytest.mark.anyio


class TestOpenAIContract(AdapterContract):
    def build(self, target: AskTarget, *, allow_writes: bool = False) -> OpenAITool:
        return build_openai_tool(target, allow_writes=allow_writes)

    def schema(self, built: OpenAITool) -> Mapping[str, JsonValue]:
        function = built.definition["function"]
        assert isinstance(function, dict)
        parameters = function["parameters"]
        assert isinstance(parameters, dict)
        return parameters

    async def call(
        self, built: OpenAITool, arguments: Mapping[str, JsonValue], *, user: str | None, thread: str | None
    ) -> CallResult:
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "ask_analytics", "arguments": json.dumps(arguments)},
        }
        output = await built.run(call, user=user, thread=thread)
        text = content(output)
        assert text.startswith("Error: ") == output.is_error
        return CallResult(is_error=output.is_error, text=text, data=output.to_json())


def test_chat_and_responses_definitions_differ_only_in_nesting() -> None:
    agent = make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)
    chat = build_openai_tool(agent).definition
    responses = build_openai_tool(agent, flavor="responses").definition
    function = chat["function"]
    assert isinstance(function, dict)
    assert chat["type"] == responses["type"] == "function"
    assert {k: v for k, v in responses.items() if k != "type"} == function


ARGS = json.dumps({"question": "Top 5"})


@pytest.mark.parametrize(
    "call",
    [
        {"function": {"arguments": ARGS}},
        {"type": "function_call", "call_id": "c1", "name": "ask_analytics", "arguments": ARGS},
        SimpleNamespace(id="c1", function=SimpleNamespace(name="ask_analytics", arguments=ARGS)),
        SimpleNamespace(call_id="c1", name="ask_analytics", arguments=ARGS),
        ARGS,
    ],
)
async def test_every_call_shape_the_sdks_produce_is_read(call: Any) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    output = await build_openai_tool(make_agent(server, write=READ_ONLY)).run(call, user="jane")
    assert not output.is_error
    assert len(server.posts) == 1


async def test_dispatch_returns_the_answer_text_as_the_tool_message() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], titles={"metric/net_sales": "Net Sales"})
    text = await build_openai_tool(make_agent(server, write=READ_ONLY)).dispatch(ARGS, user="jane")
    assert "Net Sales" in text
    assert not text.startswith("Error: ")


@pytest.mark.parametrize("call", ["{not json", "[1, 2]", {"function": {}}, SimpleNamespace()])
async def test_unreadable_arguments_are_an_error_result_and_send_nothing(call: Any) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    content = await build_openai_tool(make_agent(server, write=READ_ONLY)).dispatch(call, user="jane")
    assert content.startswith("Error: ")
    assert server.posts == []
