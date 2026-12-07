# (C) 2026 GoodData Corporation
import subprocess
import sys
from typing import Any

import pytest
from gooddata_a2a_client import AgentConfig, FederatedAgent, GoodDataAgent, WorkspaceSet
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.federation import FederatedFinal, RuleRouter, WorkspaceRef
from gooddata_a2a_client.observability import OtelInstrumentation
from gooddata_a2a_client.testing import FakeGoodDataServer
from gooddata_a2a_client.testing.fake_server import WorkspaceScenario
from gooddata_a2a_client.turn import Progress
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

pytestmark = pytest.mark.anyio


class Telemetry:
    def __init__(self, *, record_prompts: bool = False) -> None:
        self.spans = InMemorySpanExporter()
        tracer_provider = TracerProvider()
        tracer_provider.add_span_processor(SimpleSpanProcessor(self.spans))
        self.metrics = InMemoryMetricReader()
        self.instrumentation = OtelInstrumentation(
            tracer_provider=tracer_provider,
            meter_provider=MeterProvider(metric_readers=[self.metrics]),
            record_prompts=record_prompts,
        )

    def finished(self) -> list[ReadableSpan]:
        return list(self.spans.get_finished_spans())

    def metric_names(self) -> set[str]:
        data = self.metrics.get_metrics_data()
        assert data is not None
        return {m.name for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}


def make(server: FakeGoodDataServer, http: Any, telemetry: Telemetry, workspace: str = "w") -> GoodDataAgent:
    config = AgentConfig(
        host=server.host,
        token="tok",
        workspace=workspace,
        agent="a",
        retry=RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0),
    )
    return GoodDataAgent(config, http=http, instrumentation=telemetry.instrumentation)


def parent_name(span: ReadableSpan, by_id: dict[int, ReadableSpan]) -> str | None:
    parent = span.parent
    return by_id[parent.span_id].name if parent is not None and parent.span_id in by_id else None


async def test_a_turn_is_one_span_tree_whose_trace_id_the_client_and_goodData_share() -> None:
    telemetry = Telemetry()
    server = FakeGoodDataServer(streams=["chart_follow_up"], workspace="w")
    async with server.client() as http:
        answer = await make(server, http, telemetry).ask("Top 5 products")
    spans = telemetry.finished()
    by_id = {s.context.span_id: s for s in spans if s.context is not None}
    tree = sorted((s.name, parent_name(s, by_id)) for s in spans)
    assert tree == sorted(
        [
            ("gooddata.a2a.turn", None),
            ("gooddata.a2a.auth", "gooddata.a2a.turn"),
            ("gooddata.a2a.resolve", "gooddata.a2a.turn"),
            ("gooddata.a2a.stream", "gooddata.a2a.turn"),
            ("gooddata.a2a.enrich", "gooddata.a2a.turn"),
        ]
    )
    trace_ids = {format(s.context.trace_id, "032x") for s in spans if s.context is not None}
    assert answer.provenance is not None
    assert trace_ids == {answer.provenance.trace_id}
    (post,) = server.posts
    assert post.headers["traceparent"].split("-")[1] == answer.provenance.trace_id
    turn = next(s for s in spans if s.name == "gooddata.a2a.turn")
    assert turn.attributes is not None
    assert turn.attributes["gooddata.workspace"] == "w"
    assert all("Top 5" not in str(value) for s in spans for value in (s.attributes or {}).values())


async def test_the_question_is_recorded_only_when_asked_for() -> None:
    telemetry = Telemetry(record_prompts=True)
    server = FakeGoodDataServer(streams=["chart_follow_up"], workspace="w")
    async with server.client() as http:
        await make(server, http, telemetry).ask("Top 5 products")
    values = [str(value) for s in telemetry.finished() for value in (s.attributes or {}).values()]
    assert "Top 5 products" in values


async def test_a_failed_turn_marks_its_span_without_the_raw_error() -> None:
    telemetry = Telemetry()
    server = FakeGoodDataServer(streams=["failed"], workspace="w")
    async with server.client() as http:
        await make(server, http, telemetry).ask("Top 5 products", safe=True)
    turn = next(s for s in telemetry.finished() if s.name == "gooddata.a2a.turn")
    assert turn.status.status_code.name == "ERROR"
    assert [e.name for e in turn.events] == ["exception"]


async def test_a_federated_ask_is_one_trace() -> None:
    telemetry = Telemetry()
    refs = (WorkspaceRef(id="sales", title="Sales"), WorkspaceRef(id="support", title="Support"))
    scenarios = {r.id: WorkspaceScenario(streams=("chart_follow_up",), title=r.title) for r in refs}
    server = FakeGoodDataServer(scenarios=scenarios)
    async with server.client() as http:
        federated = FederatedAgent(
            make(server, http, telemetry, workspace="sales"),
            WorkspaceSet.of(*refs),
            router=RuleRouter([(r".", "sales"), (r".", "support")], mode="all"),
        )
        answer = await federated.ask("Revenue and tickets")
    spans = telemetry.finished()
    assert {s.context.trace_id for s in spans if s.context is not None} == {int(answer.trace_id or "0", 16)}
    by_id = {s.context.span_id: s for s in spans if s.context is not None}
    turns = [s for s in spans if s.name == "gooddata.a2a.turn"]
    assert len(turns) == 2
    assert {parent_name(t, by_id) for t in turns} == {"gooddata.a2a.fanout"}
    names = {s.name for s in spans}
    assert {"gooddata.a2a.federated_ask", "gooddata.a2a.route", "gooddata.a2a.synthesize"} <= names
    for post in server.posts:
        assert post.headers["traceparent"].split("-")[1] == answer.trace_id


async def test_measurements_reach_the_meter() -> None:
    telemetry = Telemetry()
    server = FakeGoodDataServer(streams=["chart_follow_up"], workspace="w")
    async with server.client() as http:
        await make(server, http, telemetry).ask("Top 5 products")
    assert {"gooddata.a2a.turns", "gooddata.a2a.turn.duration", "gooddata.a2a.turn.first_event"} <= (
        telemetry.metric_names()
    )


def test_without_the_extra_it_names_the_extra() -> None:
    code = (
        "import sys\n"
        "sys.modules['opentelemetry'] = None\n"
        "from gooddata_a2a_client import ConfigError\n"
        "from gooddata_a2a_client.observability import OtelInstrumentation\n"
        "try:\n"
        "    OtelInstrumentation()\n"
        "except ConfigError as error:\n"
        "    assert 'gooddata-a2a-client[otel]' in str(error), error\n"
        "else:\n"
        "    raise AssertionError('no ConfigError')\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


async def test_stopping_early_leaves_no_span_or_trace_behind_in_the_callers_task() -> None:
    telemetry = Telemetry()
    refs = (WorkspaceRef(id="sales", title="Sales"), WorkspaceRef(id="support", title="Support"))
    scenarios = {r.id: WorkspaceScenario(streams=("chart_follow_up",) * 3, title=r.title) for r in refs}
    server = FakeGoodDataServer(scenarios=scenarios)
    async with server.client() as http:
        agent = make(server, http, telemetry, workspace="sales")
        federated = FederatedAgent(agent, WorkspaceSet.of(*refs), router=RuleRouter([(r".", "sales")]))
        federated_trace: str | None = None
        async for event in federated.stream("Revenue"):
            if isinstance(event, FederatedFinal):
                federated_trace = event.answer.trace_id
                break
        async for turn_event in agent.stream("Revenue", workspace="support"):
            if isinstance(turn_event, Progress):
                break
        assert not trace.get_current_span().get_span_context().is_valid
        later = await agent.ask("Tickets", workspace="support")
    assert later.provenance is not None
    assert later.provenance.trace_id != federated_trace
