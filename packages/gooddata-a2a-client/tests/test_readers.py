# (C) 2026 GoodData Corporation
from typing import Any, Literal

import pytest
from gooddata_a2a_client import (
    Answer,
    ConfigError,
    Credential,
    Suggestion,
)
from gooddata_a2a_client._wire import TaskFolder, from_json
from gooddata_a2a_client.discovery import Discovery
from gooddata_a2a_client.enrich import TitleResolver
from gooddata_a2a_client.readers import (
    INPUT_REQUIRED_FALLBACK,
    ROWS_NOT_SHARED,
    ReaderRegistry,
    default_registry,
    read_task,
    register_reader,
)
from gooddata_a2a_client.testing import FakeGoodDataServer, load_stream
from gooddata_a2a_client.transport import A2ATransport
from pydantic import BaseModel, JsonValue, SecretStr

pytestmark = pytest.mark.anyio

Protocol = Literal["1.0", "0.3"]
PROTOCOLS: tuple[Protocol, ...] = ("1.0", "0.3")


def fold(name: str, protocol: Protocol, turn: int = 0) -> dict[str, Any]:
    folder = TaskFolder()
    for event in load_stream(name, protocol)[turn].events:
        folder.apply(from_json(event))
    return folder.task


def task(*artifacts: dict[str, Any], state: str = "completed", text: str | None = "Done.") -> dict[str, Any]:
    status: dict[str, Any] = {"state": state}
    if text is not None:
        status["message"] = {"role": "agent", "parts": [{"text": text}]}
    return {"id": "t", "contextId": "c", "status": status, "artifacts": list(artifacts)}


def artifact(name: str, *data: dict[str, Any], artifact_id: str | None = None) -> dict[str, Any]:
    return {"artifactId": artifact_id or name, "name": name, "parts": [{"data": d} for d in data]}


class Drivers(BaseModel):
    metric: str
    count: int


def read_drivers(parts: tuple[JsonValue, ...]) -> Drivers | None:
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("data"), dict):
            body = part["data"]
            assert isinstance(body, dict)
            drivers = body.get("drivers")
            return Drivers(metric=str(body.get("metric")), count=len(drivers) if isinstance(drivers, list) else 0)
    return None


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_chart_answer_has_text_columns_and_joined_rows(protocol: Protocol) -> None:
    answer = read_task(fold("chart_follow_up", protocol))
    assert answer.state == "completed"
    assert not answer.needs_input
    assert answer.context_id
    assert answer.task_id
    assert answer.text.startswith("Here’s a bar chart of ")
    assert "{metric/net_sales}" in answer.text
    assert answer.raw_text == answer.text
    (chart,) = answer.charts
    assert (chart.type, chart.title) == ("bar_chart", "Top 5 Products by Net Sales")
    assert [(c.name, c.type) for c in chart.columns] == [("Product id", "attribute"), ("Net Sales", "metric")]
    assert chart.metrics[0].format
    assert [c.name for c in chart.attributes] == ["Product id"]
    assert len(chart.rows) == chart.row_count == 5
    assert chart.row_labels[0] == ("P-14Z846TC",)
    assert chart.formatted_rows[0] == ("$8.3 M",)
    assert chart.rows_error is None
    assert isinstance(chart.spec, dict)
    assert answer.unhandled == ()


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_follow_up_turn_keeps_the_conversation(protocol: Protocol) -> None:
    first, second = read_task(fold("chart_follow_up", protocol)), read_task(fold("chart_follow_up", protocol, 1))
    assert second.context_id == first.context_id
    assert second.charts[0].row_count == 6


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_chart_without_rows_is_kept_with_the_reason(protocol: Protocol) -> None:
    (chart,) = read_task(fold("chart_without_rows", protocol)).charts
    assert chart.rows_error == ROWS_NOT_SHARED
    assert chart.rows == ()
    assert chart.title


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_input_required_question_in_prose_is_the_text(protocol: Protocol) -> None:
    answer = read_task(fold("input_required_prose_only", protocol))
    assert answer.needs_input
    assert answer.questions == ()
    assert "?" in answer.text
    assert "{metric/net_sales}" in answer.text
    assert "{metric/total_sales}" in answer.text


def test_input_required_without_any_text_uses_the_fallback() -> None:
    answer = read_task(task(state="input-required", text=None))
    assert answer.text == INPUT_REQUIRED_FALLBACK
    assert read_task(task(state="completed", text=None)).text == ""


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_failed_and_unfinished_turns_are_read_as_they_are(protocol: Protocol) -> None:
    failed = read_task(fold("failed", protocol))
    assert (failed.state, failed.text) == ("failed", "I could not run the query for this question.")
    assert read_task(fold("closed_before_terminal", protocol)).state == "working"


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_search_results_become_objects(protocol: Protocol) -> None:
    answer = read_task(fold("search_results", protocol))
    assert len(answer.objects) == 10
    net_sales = next(o for o in answer.objects if o.id == "net_sales")
    assert (net_sales.type, net_sales.title) == ("metric", "Net Sales")
    assert net_sales.description.startswith("The sum of all transacted orders")


def test_objects_found_twice_appear_once() -> None:
    found = {"objects": [{"id": "a", "type": "metric", "title": "A"}, {"id": "b", "type": "metric"}]}
    again = {"objects": [{"id": "a", "type": "metric", "title": "A"}, {"id": "a", "type": "attribute"}, "junk"]}
    answer = read_task(task(artifact("search-results", found), artifact("search-results", again, artifact_id="2")))
    assert [(o.type, o.id, o.title) for o in answer.objects] == [
        ("metric", "a", "A"),
        ("metric", "b", "b"),
        ("attribute", "a", "a"),
    ]


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_suggestions_are_read_and_unknown_artifacts_are_kept(protocol: Protocol) -> None:
    answer = read_task(fold("suggestions_and_unknown", protocol), registry=ReaderRegistry())
    assert answer.suggestions == (
        Suggestion(text="Do you want to see how this changed month over month?", kind="follow_up"),
        Suggestion(text="Net sales by month", query="Show net sales by month for the last 12 months", kind="action"),
        Suggestion(text="Top 5 by region", query="Show the top 5 products by net sales per region", kind="action"),
    )
    (unknown,) = answer.unhandled
    assert unknown.name == "key-driver-analysis"
    assert unknown.parts == (
        {
            "data": {
                "metric": "metric/net_sales",
                "drivers": [{"attribute": "label/region", "value": "West", "impact": 0.42}],
            }
        },
    )


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_registered_reader_turns_an_artifact_into_an_extra(protocol: Protocol) -> None:
    answer = read_task(
        fold("suggestions_and_unknown", protocol), registry=ReaderRegistry({"key-driver-analysis": read_drivers})
    )
    assert answer.unhandled == ()
    assert answer.extra("key-driver-analysis") == Drivers(metric="metric/net_sales", count=1)
    assert answer.model_dump(mode="json")["extras"] == [
        {"name": "key-driver-analysis", "value": {"metric": "metric/net_sales", "count": 1}}
    ]


def test_a_broken_reader_leaves_the_artifact_unhandled() -> None:
    def broken(parts: tuple[JsonValue, ...]) -> BaseModel | None:
        raise RuntimeError("bug")

    def wrong(parts: tuple[JsonValue, ...]) -> Any:
        return {"not": "a model"}

    registry = ReaderRegistry({"a": broken, "b": wrong, "c": lambda parts: None})
    answer = read_task(
        task(artifact("a", {"x": 1}), artifact("b", {"y": 2}), artifact("c", {"z": 3})), registry=registry
    )
    assert [u.name for u in answer.unhandled] == ["a", "b"]
    assert answer.extras == ()


def test_registry_rules_and_the_default_registry() -> None:
    registry = ReaderRegistry()
    for name in ("visualization", "suggestions", " "):
        with pytest.raises(ConfigError):
            registry.register(name, read_drivers)
    register_reader("key-driver-analysis", read_drivers)
    try:
        copy = default_registry.copy()
        default_registry.unregister("key-driver-analysis")
        assert "key-driver-analysis" in copy
        assert "key-driver-analysis" not in default_registry
        register_reader("key-driver-analysis", read_drivers)
        answer = read_task(fold("suggestions_and_unknown", "1.0"))
        assert answer.extra("key-driver-analysis") is not None
    finally:
        default_registry.unregister("key-driver-analysis")


def test_suggestion_shapes() -> None:
    answer = read_task(
        task(
            artifact(
                "suggestions",
                {"suggestions": ["Show by month", {"title": "By region", "query": "q", "type": "drill"}, {"x": 1}, 7]},
                {"suggestions": ["Show by month"], "actions": [{"query": "only a query"}, {"label": ""}]},
            )
        )
    )
    assert answer.suggestions == (
        Suggestion(text="Show by month"),
        Suggestion(text="By region", query="q", kind="drill"),
        Suggestion(text="only a query", query="only a query", kind="action"),
    )


def test_clarifying_questions() -> None:
    questions = {
        "questions": [
            {
                "text": "Which revenue?",
                "control": {"type": "radio", "options": [{"text": "Net"}, {"text": "Gross"}, {}]},
            },
            {"text": "Any filter?"},
            "junk",
        ]
    }
    answer = read_task(task(artifact("clarifying-questions", questions), state="input-required"))
    assert answer.needs_input
    assert [(q.text, q.control_type, q.options) for q in answer.questions] == [
        ("Which revenue?", "radio", ("Net", "Gross")),
        ("Any filter?", "text", ()),
    ]


def test_text_comes_from_status_then_artifacts_then_agent_history() -> None:
    text_artifact = {"artifactId": "n", "parts": [{"text": "from artifact"}]}
    assert read_task(task(text_artifact, text="from status")).text == "from status"
    assert read_task(task(text_artifact, text=None)).text == "from artifact"
    history = task(text=None)
    history["history"] = [
        {"role": "user", "parts": [{"text": "question"}]},
        {"role": "agent", "parts": [{"text": "older"}]},
        {"role": "agent", "parts": [{"text": "from history"}]},
    ]
    assert read_task(history).text == "from history"
    # An unnamed text artifact is part of the text, not an unhandled artifact.
    assert read_task(task(text_artifact)).unhandled == ()


def test_rows_without_their_visualization_are_kept_as_a_table() -> None:
    rows = {"visualizationId": "v9", "columns": [{"name": "A", "type": "metric"}], "rows": [{"A": 1}], "rowCount": 1}
    (chart,) = read_task(task(artifact("visualization-data", rows))).charts
    assert (chart.id, chart.type, chart.rows) == ("v9", "table", ((1,),))


def test_repeated_metric_columns_are_dropped_from_charts() -> None:
    spec = {"id": "v1", "type": "bar_chart", "title": "Revenue"}
    rows = {
        "visualizationId": "v1",
        "columns": [
            {"name": "P", "type": "attribute"},
            {"name": "Revenue", "type": "metric"},
            {"name": "Revenue (2)", "type": "metric"},
        ],
        "rows": [{"P": "a", "Revenue": 1, "Revenue (2)": 1}],
    }
    (chart,) = read_task(task(artifact("visualization", spec), artifact("visualization-data", rows))).charts
    assert [c.name for c in chart.metrics] == ["Revenue"]
    assert chart.rows == ((1,),)


def test_unknown_state_and_raw_task() -> None:
    raw = task(state="TASK_STATE_FROM_THE_FUTURE")
    answer = read_task(raw, keep_raw=True)
    assert answer.state == "unknown"
    assert answer.raw == raw
    assert read_task(raw).raw is None
    assert Answer().model_dump()["needs_input"] is False


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_streamed_turn_reads_and_resolves_titles_end_to_end(protocol: Protocol) -> None:
    server = FakeGoodDataServer(
        streams=["chart_follow_up"],
        card="dual" if protocol == "1.0" else "v03",
        titles={"metric/net_sales": "Net Sales"},
    )
    credential = Credential(token=SecretStr("tok"))
    async with server.client() as http:
        agent = await Discovery(http).resolve(server.endpoint("a"), credential)
        folder = TaskFolder()
        async for event in A2ATransport(http).stream(agent, question="q", credential=credential):
            folder.apply(event)
        answer = await TitleResolver(http, server.host).apply(
            read_task(folder.task), workspace=server.workspace, credential=credential
        )
    assert "Net Sales" in answer.text
    assert "{metric/" not in answer.text
    assert "{metric/net_sales}" in answer.raw_text
    assert answer.charts[0].formatted_rows[0] == ("$8.3 M",)
