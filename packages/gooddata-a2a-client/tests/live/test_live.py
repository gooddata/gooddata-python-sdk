# (C) 2026 GoodData Corporation
"""Live tests against a real GoodData organization. Opt-in, never run in CI.

    GOODDATA_A2A_LIVE=1 GOODDATA_HOST=... GOODDATA_TOKEN=... GOODDATA_WORKSPACE=... \
        uv run pytest tests/live -v

They talk to the example agent (`examples/create_example_agent.py`) unless GOODDATA_AGENT names
another; its instructions make the answers below predictable. The workspace needs a Net Sales
metric and products, like GoodData's ecommerce demo. The per-user test also needs
GOODDATA_JWT_KID, GOODDATA_JWT_PRIVATE_KEY_FILE and GOODDATA_A2A_LIVE_USER (an email).
"""

import os
import uuid
from typing import Any

import pytest
from gooddata_a2a_client import (
    AgentConfig,
    Answer,
    Final,
    GoodDataAgent,
    GoodDataAgentSync,
    Progress,
)
from gooddata_a2a_client.diagnostics import doctor

EXAMPLE_AGENT = "a2a-client-example"
PROTOCOLS = ["1.0", "0.3"]

pytestmark = pytest.mark.skipif(
    os.environ.get("GOODDATA_A2A_LIVE") != "1" or not os.environ.get("GOODDATA_WORKSPACE"),
    reason="live tests need GOODDATA_A2A_LIVE=1 and GOODDATA_HOST, GOODDATA_TOKEN, GOODDATA_WORKSPACE",
)


def config(protocol: str = "auto", *, per_user: bool = False) -> AgentConfig:
    agent = os.environ.get("GOODDATA_AGENT") or EXAMPLE_AGENT
    if per_user:
        return AgentConfig.from_env(agent=agent, protocol=protocol)
    return AgentConfig.from_env(agent=agent, protocol=protocol, jwt_kid=None, jwt_private_key=None)


def thread() -> str:
    return f"live-test:{uuid.uuid4()}"


async def ask(agent: GoodDataAgent, question: str, **kwargs: Any) -> Answer:
    # No retries: re-sending a turn on the same conversation right after a failure loads the
    # server at the moment it is least able to cope. A failure here fails the test.
    return await agent.ask(question, **kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_chart_then_follow_up_keeps_the_conversation(protocol: str) -> None:
    conversation = thread()
    async with GoodDataAgent(config(protocol)) as agent:
        first = await ask(agent, "Top products by revenue", thread=conversation)
        assert first.state == "completed", first.text
        assert first.provenance is not None
        assert first.provenance.protocol_version == protocol
        assert first.charts, first.text
        assert first.charts[0].rows
        assert "{metric/" not in first.text

        follow_up = await ask(agent, "Show only the top 3 of those", thread=conversation)
    assert follow_up.state == "completed", follow_up.text
    assert follow_up.context_id == first.context_id


@pytest.mark.anyio
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_clarifying_question_round_trip(protocol: str) -> None:
    conversation = thread()
    async with GoodDataAgent(config(protocol)) as agent:
        question = await ask(agent, "How are we doing?", thread=conversation)
        assert question.needs_input, question.text
        answer = await ask(agent, "Net Sales, by month", thread=conversation)
    assert answer.state == "completed", answer.text
    assert answer.context_id == question.context_id
    assert answer.charts, answer.text


@pytest.mark.anyio
async def test_stream_reports_progress_then_the_answer() -> None:
    async with GoodDataAgent(config()) as agent:
        events = [event async for event in agent.stream("Net Sales by month")]
    final = events[-1]
    assert isinstance(final, Final)
    assert final.answer.state == "completed", final.answer.text
    assert final.answer.charts, final.answer.text
    assert any(isinstance(event, Progress) for event in events)


@pytest.mark.anyio
async def test_doctor_passes() -> None:
    report = await doctor(config())
    assert report.ok, [(s.name, s.status, s.detail, s.fix) for s in report.steps]
    assert report.steps[-1].name == "smoke_turn"


def test_sync_facade() -> None:
    with GoodDataAgentSync(config()) as agent:
        answer = agent.ask("How many products are there? Answer in one sentence.")
    assert answer.state == "completed", answer.text
    assert answer.text


@pytest.mark.anyio
@pytest.mark.skipif(
    not (os.environ.get("GOODDATA_JWT_KID") and os.environ.get("GOODDATA_A2A_LIVE_USER")),
    reason="needs GOODDATA_JWT_KID, GOODDATA_JWT_PRIVATE_KEY_FILE and GOODDATA_A2A_LIVE_USER",
)
async def test_per_user_jwt() -> None:
    user = os.environ["GOODDATA_A2A_LIVE_USER"]
    async with GoodDataAgent(config(per_user=True)) as agent:
        answer = await ask(agent, "How many products are there? Answer in one sentence.", user=user)
    assert answer.state == "completed", answer.text
    assert answer.provenance is not None
    assert "per-user JWT" in answer.provenance.auth
