# (C) 2026 GoodData Corporation
import importlib
import json

import pytest
from gooddata_a2a_client import AgentConfig, ConfigError, GoodDataAgentSync, WritePolicy
from gooddata_a2a_client._extras import requires_extra
from gooddata_a2a_client._tool_methods import load_adapter
from gooddata_a2a_client.adapters.anthropic_tools import AnthropicTool
from gooddata_a2a_client.adapters.openai_tools import OpenAITool
from gooddata_a2a_client.federation import FederatedAgent, RuleRouter, WorkspaceSet
from gooddata_a2a_client.sync import AnthropicToolSync, FederatedAgentSync, OpenAIToolSync
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario

from tests.adapter_contract import READ_ONLY, make_agent


def test_a_missing_third_party_module_names_the_extra_to_install() -> None:
    message = r"\(The langchain adapter needs the langchain extra: pip install gooddata-a2a-client\[langchain\]\)"
    with pytest.raises(ConfigError, match=message) as info, requires_extra("langchain", what="The langchain adapter"):
        importlib.import_module("not_an_installed_framework")
    # The missing module stays visible as the cause, as for the other extras.
    assert isinstance(info.value.__cause__, ModuleNotFoundError)


def test_a_missing_module_of_this_package_is_raised_as_it_is() -> None:
    with pytest.raises(ModuleNotFoundError), requires_extra("langchain", what="The langchain adapter"):
        importlib.import_module("gooddata_a2a_client.adapters.not_a_module")


def test_adapters_load_by_module_name_and_an_unknown_one_is_a_bug() -> None:
    assert load_adapter("openai_tools").build_openai_tool
    with pytest.raises(ModuleNotFoundError):
        load_adapter("not_a_module", extra="langchain")


def test_both_agents_build_the_plain_json_tools() -> None:
    agent = make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY)
    federated = FederatedAgent(agent, WorkspaceSet.of("sales"), router=RuleRouter([]))
    for target in (agent, federated):
        assert isinstance(target.openai_tool(), OpenAITool)
        assert isinstance(target.anthropic_tool(), AnthropicTool)
        assert target.openai_tool(flavor="responses").definition["name"] == "ask_analytics"


def test_the_methods_refuse_an_unguarded_agent_unless_writes_are_allowed() -> None:
    agent = make_agent(FakeGoodDataServer(streams=[]))
    with pytest.raises(ConfigError, match="allow_writes"):
        agent.openai_tool()
    with pytest.raises(ConfigError, match="allow_writes"):
        agent.anthropic_tool()
    assert agent.anthropic_tool(allow_writes=True).definition["name"] == "ask_analytics"


def make_sync(server: FakeGoodDataServer) -> GoodDataAgentSync:
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, agent="a")
    return GoodDataAgentSync(config, http=server.client(), write=READ_ONLY)


def test_the_sync_tools_dispatch_without_an_event_loop() -> None:
    server = FakeGoodDataServer(
        streams=["chart_follow_up", "chart_follow_up"], titles={"metric/net_sales": "Net Sales"}
    )
    with make_sync(server) as agent:
        openai = agent.openai_tool()
        anthropic = agent.anthropic_tool()
        assert isinstance(openai, OpenAIToolSync)
        assert isinstance(anthropic, AnthropicToolSync)
        assert openai.definition == agent.agent.openai_tool().definition
        content = openai.dispatch({"function": {"arguments": json.dumps({"question": "Top 5"})}}, user="jane")
        block = anthropic.dispatch({"id": "toolu_1", "input": {"question": "Top 5"}}, user="jane")
    assert "Net Sales" in content
    assert block["tool_use_id"] == "toolu_1"
    assert block["is_error"] is False


def test_the_federated_sync_tools_run_on_the_agents_loop() -> None:
    server = FakeGoodDataServer(scenarios={"sales": WorkspaceScenario(streams=["chart_follow_up"], title="Sales")})
    with make_sync(server) as agent:
        federated = FederatedAgentSync(agent, WorkspaceSet.of("sales"), router=RuleRouter([(r".", "sales")]))
        output = federated.openai_tool().run('{"question": "Top 5"}', user="jane", thread="t")
    assert not output.is_error
    assert output.workspaces == ("sales",)


def test_the_sync_tools_refuse_an_unguarded_agent() -> None:
    server = FakeGoodDataServer(streams=[])
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace)
    with GoodDataAgentSync(config, http=server.client(), write=WritePolicy()) as agent:
        with pytest.raises(ConfigError):
            agent.openai_tool()
        with pytest.raises(ConfigError):
            agent.anthropic_tool()
