# (C) 2026 GoodData Corporation
from collections.abc import Mapping
from typing import Any

import pytest
from gooddata_a2a_client import IdentityArgumentRejected, ToolArgumentError, WritePolicy
from gooddata_a2a_client.adapters import RESERVED_ARGS, ToolOutput, ToolSpec, tool_spec
from gooddata_a2a_client.adapters._core import AskTarget, check_arguments, require_write_guard, run_tool
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario
from pydantic import JsonValue

from tests.adapter_contract import READ_ONLY, AdapterContract, CallResult, make_agent

pytestmark = pytest.mark.anyio


class TestCoreContract(AdapterContract):
    """`run_tool()` itself keeps the contract, so every adapter built on it starts from there."""

    def build(self, target: AskTarget, *, allow_writes: bool = False) -> tuple[AskTarget, ToolSpec]:
        require_write_guard(target, allow_writes=allow_writes)
        return target, tool_spec()

    def schema(self, built: tuple[AskTarget, ToolSpec]) -> Mapping[str, JsonValue]:
        return built[1].parameters

    async def call(
        self,
        built: tuple[AskTarget, ToolSpec],
        arguments: Mapping[str, JsonValue],
        *,
        user: str | None,
        thread: str | None,
    ) -> CallResult:
        target, spec = built
        output = await run_tool(target, arguments, user=user, thread=thread, spec=spec)
        return CallResult(is_error=output.is_error, text=output.text, data=output.to_json())


def test_the_identity_names_are_the_ones_the_contract_refuses() -> None:
    assert {"user", "user_id", "email", "identity", "token", "as_user"} == RESERVED_ARGS


def test_the_workspace_argument_is_offered_only_when_asked_for() -> None:
    assert not tool_spec().takes_workspace
    spec = tool_spec(workspace_arg=True, name="sales_analytics")
    assert spec.takes_workspace
    assert spec.name == "sales_analytics"


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"question": "Top 5", "as_user": "x"}, IdentityArgumentRejected),
        ({"question": "Top 5", "limit": 3}, ToolArgumentError),
        ({"question": "Top 5", "workspace": "sales"}, ToolArgumentError),
        ({"question": "   "}, ToolArgumentError),
        ({"question": 5}, ToolArgumentError),
        ({}, ToolArgumentError),
    ],
)
def test_bad_arguments_are_refused(arguments: dict[str, Any], error: type[ToolArgumentError]) -> None:
    with pytest.raises(error):
        check_arguments(tool_spec(), arguments)


def test_an_identity_argument_is_also_a_tool_argument_error() -> None:
    assert issubclass(IdentityArgumentRejected, ToolArgumentError)


async def test_an_unknown_argument_is_an_error_output_and_sends_nothing() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    output = await run_tool(make_agent(server, write=READ_ONLY), {"question": "Top 5", "limit": 3}, user="jane")
    assert output.is_error
    assert output.error is not None
    assert output.error.code == "ToolArgumentError"
    assert server.posts == []


async def test_a_chart_answer_carries_text_and_charts_with_rows() -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"], titles={"metric/net_sales": "Net Sales"})
    output = await run_tool(make_agent(server, write=READ_ONLY), {"question": "Top 5"}, user="jane", thread="t")
    assert not output.is_error
    assert "Net Sales" in output.text
    assert output.charts[0].row_count == 5
    data = output.to_json()
    charts = data["charts"]
    assert isinstance(charts, list)
    assert isinstance(charts[0], dict)
    assert charts[0]["row_count"] == 5
    assert data["error"] is None


async def test_the_workspace_argument_routes_the_question_when_allowed() -> None:
    server = FakeGoodDataServer(
        scenarios={
            "sales": WorkspaceScenario(streams=["chart_follow_up"], title="Sales"),
            "support": WorkspaceScenario(streams=["search_results"], title="Support"),
        }
    )
    agent = make_agent(server, workspace="sales", write=READ_ONLY)
    spec = tool_spec(workspace_arg=True)
    output = await run_tool(agent, {"question": "Open tickets", "workspace": "support"}, user="jane", spec=spec)
    assert not output.is_error
    assert output.workspaces == ("support",)
    assert len(server.posts_to("support")) == 1
    assert server.posts_to("sales") == []


async def test_a_question_back_is_needs_input_with_its_questions() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal"])
    output = await run_tool(make_agent(server, write=READ_ONLY), {"question": "Alert me"}, user="jane", thread="t")
    assert output.needs_input
    assert not output.is_error
    assert output.to_json()["needs_input"] is True


async def test_a_confirm_that_allows_the_change_lets_the_follow_up_through() -> None:
    server = FakeGoodDataServer(streams=["alert_proposal", "chart_follow_up"])
    agent = make_agent(server, write=WritePolicy(confirm=lambda intent: True))
    require_write_guard(agent, allow_writes=False)
    await run_tool(agent, {"question": "Alert me"}, user="jane", thread="t")
    output = await run_tool(agent, {"question": "yes, create it"}, user="jane", thread="t")
    assert not output.is_error
    assert len(server.posts) == 2


def test_the_output_repr_leaves_out_the_full_answer() -> None:
    assert "answer=" not in repr(ToolOutput(text="x"))
