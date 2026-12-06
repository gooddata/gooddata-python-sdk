# (C) 2026 GoodData Corporation
"""Live federation test against a real GoodData organization. Opt-in, never run in CI.

    GOODDATA_A2A_LIVE=1 GOODDATA_HOST=... GOODDATA_TOKEN=... GOODDATA_WORKSPACE=... \
        uv run pytest tests/live/test_federation_live.py -v

One federated question and one follow-up, each sent once, to one workspace with the example agent:
the question does not fan out, so the test covers routing, state and the follow-up, not parallel
turns. No retries and no bursts.
"""

import os
import uuid

import pytest
from gooddata_a2a_client import AgentConfig, FederatedAgent, GoodDataAgent, WorkspaceRef, WorkspaceSet
from gooddata_a2a_client.federation import RuleRouter

EXAMPLE_AGENT = "a2a-client-example"

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("GOODDATA_A2A_LIVE") != "1" or not os.environ.get("GOODDATA_WORKSPACE"),
        reason="live tests need GOODDATA_A2A_LIVE=1 and GOODDATA_HOST, GOODDATA_TOKEN, GOODDATA_WORKSPACE",
    ),
]


async def test_a_federated_question_and_its_follow_up() -> None:
    workspace = os.environ["GOODDATA_WORKSPACE"]
    agent_id = os.environ.get("GOODDATA_AGENT") or EXAMPLE_AGENT
    config = AgentConfig.from_env(agent=agent_id, jwt_kid=None, jwt_private_key=None)
    # One workspace, asked once: a federated question to two workspaces is two turns at once,
    # which this test keeps to the minimum.
    refs = (WorkspaceRef(id=workspace, title="Sales", covers="Products and net sales", agent=agent_id),)
    thread = f"live-test:{uuid.uuid4()}"
    async with GoodDataAgent(config) as agent:
        federated = FederatedAgent(agent, WorkspaceSet.of(*refs), router=RuleRouter([(r".", workspace)]))
        first = await federated.ask("Top 5 products by net sales", thread=thread)
        follow = await federated.ask("And the bottom 3?", thread=thread)
    assert first.state == "completed", first.merged_text
    assert first.answers_by_workspace[workspace].charts
    assert follow.followed_up
    assert follow.state == "completed", follow.merged_text
    assert follow.answers_by_workspace[workspace].context_id == first.answers_by_workspace[workspace].context_id
    assert first.trace_id and follow.trace_id and first.trace_id != follow.trace_id
