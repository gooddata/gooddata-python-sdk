# (C) 2026 GoodData Corporation
import json
import os
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any, Literal

import pytest
from gooddata_a2a_client import Answer, Chart, ClarifyingQuestion, Column, FoundObject, Suggestion
from gooddata_a2a_client._wire import TaskFolder, from_json
from gooddata_a2a_client.federation import FederatedAnswer, PendingInput, WorkspaceRef
from gooddata_a2a_client.readers import read_task
from gooddata_a2a_client.render.teams import (
    CONTENT_TYPE,
    MAX_OPTIONS,
    MAX_POINTS,
    MAX_SERIES,
    MAX_TABLE_ROWS,
    to_adaptive_card,
)
from gooddata_a2a_client.testing import load_stream, stream_names
from jsonschema import Draft6Validator

SCHEMAS = Path(__file__).parent / "schemas"
GOLDEN = Path(__file__).parent / "golden" / "teams"


@cache
def validator() -> Draft6Validator:
    """The Adaptive Card 1.5 schema with the Teams chart elements and `msteams` property added."""
    schema = json.loads((SCHEMAS / "adaptive-card-1.5.json").read_text(encoding="utf-8"))
    teams = json.loads((SCHEMAS / "teams-chart-elements.json").read_text(encoding="utf-8"))
    schema["definitions"].update(teams["definitions"])
    elements = schema["definitions"]["ImplementationsOf.Element"]["anyOf"]
    elements += [{"required": ["type"], "allOf": [{"$ref": f"#/definitions/{n}"}]} for n in teams["definitions"]]
    schema["definitions"]["AdaptiveCard"]["properties"]["msteams"] = teams["msteams"]
    return Draft6Validator(schema)


def assert_valid(card: Mapping[str, Any]) -> None:
    errors = list(validator().iter_errors(card))
    assert not errors, [f"{list(e.absolute_path)}: {e.message[:200]}" for e in errors[:5]]


def recorded(name: str, protocol: Literal["1.0", "0.3"] = "1.0") -> Answer:
    folder = TaskFolder()
    for event in load_stream(name, protocol)[0].events:
        folder.apply(from_json(event))
    return read_task(folder.task)


def chart(kind: str, *, points: int = 4, metrics: int = 1, attributes: int = 1) -> Chart:
    columns = tuple(Column(name=f"A{i}", type="attribute") for i in range(attributes))
    columns += tuple(Column(name=f"M{i}", type="metric") for i in range(metrics))
    labels = tuple(tuple(f"v{r}-{a}" for a in range(attributes)) for r in range(points))
    rows = tuple(tuple(float(r + m) for m in range(metrics)) for r in range(points))
    return Chart(
        id="c",
        type=f"{kind}_chart",
        title="Title",
        columns=columns,
        row_labels=labels,
        rows=rows,
        formatted_rows=tuple(tuple(f"${v:.0f}" for v in row) for row in rows),
        row_count=points,
    )


def body_of(content: object) -> list[dict[str, Any]]:
    """The card body as plain JSON, for indexing in assertions."""
    return json.loads(json.dumps(content))["body"]


def drawing(card_body: list[dict[str, Any]]) -> dict[str, Any]:
    return next(e for e in card_body if e["type"].startswith(("Chart.", "Table")))


@pytest.mark.parametrize("protocol", ["1.0", "0.3"])
@pytest.mark.parametrize("name", stream_names())
def test_every_recorded_answer_is_a_valid_card(name: str, protocol: Literal["1.0", "0.3"]) -> None:
    assert_valid(to_adaptive_card(recorded(name, protocol)).content)


@pytest.mark.parametrize("name", stream_names())
def test_golden_cards(name: str) -> None:
    rendered = json.dumps(to_adaptive_card(recorded(name)).content, indent=2, ensure_ascii=False) + "\n"
    path = GOLDEN / f"{name}.json"
    if os.environ.get("GOLDEN_UPDATE"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    assert rendered == path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("kind", "metrics", "attributes", "element"),
    [
        ("column", 1, 1, "Chart.VerticalBar"),
        ("bar", 1, 1, "Chart.HorizontalBar"),
        ("pie", 1, 1, "Chart.Pie"),
        ("donut", 1, 1, "Chart.Donut"),
        ("line", 1, 1, "Chart.Line"),
        ("area", 2, 1, "Chart.Line"),
        ("column", 2, 1, "Chart.VerticalBar.Grouped"),
        ("bar", 1, 2, "Chart.VerticalBar.Grouped"),
        ("pie", 2, 1, "Table"),
        ("scatter", 2, 1, "Table"),
        ("table", 1, 1, "Table"),
    ],
)
def test_each_kind_becomes_its_teams_chart(kind: str, metrics: int, attributes: int, element: str) -> None:
    content = to_adaptive_card(Answer(charts=(chart(kind, metrics=metrics, attributes=attributes),))).content
    assert_valid(content)
    drawn = drawing(body_of(content))
    assert drawn["type"] == element
    if element != "Table":
        assert drawn["fallback"]["type"] == "Table"


@pytest.mark.parametrize(
    ("points", "metrics", "drawn"),
    [
        (MAX_POINTS, 1, True),
        (MAX_POINTS + 1, 1, False),
        (1, 1, False),
        (4, MAX_SERIES, True),
        (4, MAX_SERIES + 1, False),
    ],
)
def test_too_many_points_or_series_fall_back_to_a_table(points: int, metrics: int, drawn: bool) -> None:
    content = to_adaptive_card(Answer(charts=(chart("line", points=points, metrics=metrics),))).content
    assert_valid(content)
    assert (drawing(body_of(content))["type"] != "Table") is drawn


def test_a_table_shows_at_most_its_limit_and_says_how_many_rows_are_hidden() -> None:
    content = to_adaptive_card(Answer(charts=(chart("table", points=MAX_TABLE_ROWS + 5),)), include_text=False).content
    body = body_of(content)
    table = drawing(body)
    assert len(table["rows"]) == MAX_TABLE_ROWS + 1  # header row
    assert body[-1]["text"] == f"Showing {MAX_TABLE_ROWS} of {MAX_TABLE_ROWS + 5} rows."


def test_questions_and_suggestions_are_message_back_buttons() -> None:
    answer = Answer(
        text="Which one?",
        questions=(ClarifyingQuestion(text="Region?", options=tuple(f"R{i}" for i in range(MAX_OPTIONS + 2))),),
        suggestions=(Suggestion(text="By month", query="Show revenue by month"),),
    )
    content = to_adaptive_card(answer).content
    assert_valid(content)
    sets = [e["actions"] for e in body_of(content) if e["type"] == "ActionSet"]
    assert len(sets[0]) == MAX_OPTIONS
    assert sets[0][0] == {
        "type": "Action.Submit",
        "title": "R0",
        "data": {"msteams": {"type": "messageBack", "text": "R0", "displayText": "R0"}},
    }
    assert sets[1][0]["data"]["msteams"] == {
        "type": "messageBack",
        "text": "Show revenue by month",
        "displayText": "By month",
    }


def test_found_objects_show_only_without_a_chart() -> None:
    objects = (FoundObject(id="m", type="metric", title="Revenue", description="All revenue."),)
    alone = to_adaptive_card(Answer(objects=objects), include_text=False).content
    assert_valid(alone)
    assert body_of(alone)[0]["text"] == "Metrics"
    with_chart = to_adaptive_card(Answer(objects=objects, charts=(chart("column"),)), include_text=False).content
    assert all(e.get("text") != "Metrics" for e in body_of(with_chart))


def test_a_chart_without_rows_says_why() -> None:
    missing = chart("column").model_copy(update={"rows": (), "rows_error": "Rows are not shared with the AI."})
    content = to_adaptive_card(Answer(charts=(missing,)), include_text=False).content
    assert_valid(content)
    assert [e["text"] for e in body_of(content)] == ["Title", "Rows are not shared with the AI."]


def test_federated_choice_is_buttons_and_charts_name_their_workspace() -> None:
    refs = (WorkspaceRef(id="sales", title="Sales"), WorkspaceRef(id="support", title="Support"))
    answer = FederatedAnswer(
        merged_text="Which should I use?",
        state="input-required",
        pending=PendingInput(kind="choose_workspace", text="Which should I use?", choices=refs),
    )
    content = to_adaptive_card(answer).content
    assert_valid(content)
    assert [a["title"] for a in body_of(content)[-1]["actions"]] == ["Sales", "Support"]


def test_attachment_shape() -> None:
    card = to_adaptive_card(Answer(text="Hi"))
    assert card.to_attachment() == {"contentType": CONTENT_TYPE, "content": card.content}


@pytest.mark.parametrize(
    "element",
    [
        {"type": "Table", "firstRowAsHeaders": True, "rows": []},
        {"type": "Chart.Pie", "data": [{"legend": "a", "value": "1"}]},
        {"type": "Chart.Line", "data": [{"legend": "a", "values": [{"x": "a"}]}]},
    ],
)
def test_the_schema_rejects_elements_teams_would_not_draw(element: dict[str, Any]) -> None:
    card = {"type": "AdaptiveCard", "version": "1.5", "body": [element]}
    assert list(validator().iter_errors(card))
