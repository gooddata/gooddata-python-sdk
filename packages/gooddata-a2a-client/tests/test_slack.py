# (C) 2026 GoodData Corporation
import json
import os
from pathlib import Path
from typing import Any, Literal

import pytest
from gooddata_a2a_client import Answer, Chart, ClarifyingQuestion, Column, FoundObject, Suggestion
from gooddata_a2a_client._wire import TaskFolder, from_json
from gooddata_a2a_client.federation import FederatedAnswer, PendingInput, WorkspaceRef
from gooddata_a2a_client.readers import read_task
from gooddata_a2a_client.render.slack import (
    ACTION_ID_PATTERN,
    CHART_CATEGORIES,
    CHART_SERIES,
    CHARTS_PER_MESSAGE,
    LABEL_CHARS,
    MAX_BLOCKS,
    PIE_SEGMENTS,
    SECTION_CHARS,
    TABLE_CHARS,
    TABLE_ROWS,
    TITLE_CHARS,
    SlackMessage,
    to_slack_blocks,
    to_slack_mrkdwn,
)
from gooddata_a2a_client.testing import load_stream, stream_names

GOLDEN = Path(__file__).parent / "golden" / "slack"
VISUAL = {"data_visualization", "data_table"}


def recorded(name: str, protocol: Literal["1.0", "0.3"] = "1.0") -> Answer:
    folder = TaskFolder()
    for event in load_stream(name, protocol)[0].events:
        folder.apply(from_json(event))
    return read_task(folder.task)


def chart(kind: str, *, points: int = 4, metrics: int = 1, title: str = "Title") -> Chart:
    columns = (Column(name="Month", type="attribute"),)
    columns += tuple(Column(name=f"M{i}", type="metric") for i in range(metrics))
    rows = tuple(tuple(float(r + m + 1) for m in range(metrics)) for r in range(points))
    return Chart(
        id="c",
        type=f"{kind}_chart",
        title=title,
        columns=columns,
        row_labels=tuple((f"2026-{r:03d}",) for r in range(points)),
        rows=rows,
        formatted_rows=tuple(tuple(f"${v:.0f}" for v in row) for row in rows),
        row_count=points,
    )


def plain(message: SlackMessage) -> list[dict[str, Any]]:
    return json.loads(json.dumps(message.blocks))


def of_type(message: SlackMessage, kind: str) -> list[dict[str, Any]]:
    return [b for b in plain(message) if b["type"] == kind]


def texts(message: SlackMessage) -> str:
    return json.dumps(message.blocks)


@pytest.mark.parametrize(
    ("markdown", "mrkdwn"),
    [
        ("**Revenue** grew", "*Revenue* grew"),
        ("an *italic* word", "an _italic_ word"),
        ("__bold__ and ~~gone~~", "*bold* and ~gone~"),
        ("## Summary ##", "*Summary*"),
        ("[docs](https://example.com/a?b=1)", "<https://example.com/a?b=1|docs>"),
        ("a < b & c > d", "a &lt; b &amp; c &gt; d"),
        ("`**kept**` and ```\n**kept** <x>\n```", "`**kept**` and ```\n**kept** &lt;x&gt;\n```"),
        ("* item\n- item", "* item\n- item"),
        ("2 * 3 * 4", "2 * 3 * 4"),
    ],
)
def test_mrkdwn_conversion(markdown: str, mrkdwn: str) -> None:
    assert to_slack_mrkdwn(markdown) == mrkdwn


@pytest.mark.parametrize("name", stream_names())
def test_golden_blocks(name: str) -> None:
    message = to_slack_blocks(recorded(name), button_data={"thread_ts": "1.2"})
    rendered = json.dumps(
        {"text": message.text, "blocks": message.blocks, "fallback_blocks": message.fallback_blocks},
        indent=2,
        ensure_ascii=False,
    )
    path = GOLDEN / f"{name}.json"
    if os.environ.get("GOLDEN_UPDATE"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered + "\n", encoding="utf-8")
    assert rendered + "\n" == path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", stream_names())
def test_fallback_blocks_carry_no_chart_or_table(name: str) -> None:
    message = to_slack_blocks(recorded(name))
    assert not [b for b in json.loads(json.dumps(message.fallback_blocks)) if b["type"] in VISUAL]
    assert len(message.blocks) <= MAX_BLOCKS


@pytest.mark.parametrize(("points", "note"), [(CHART_CATEGORIES, False), (CHART_CATEGORIES + 1, True)])
def test_categories_limit(points: int, note: bool) -> None:
    message = to_slack_blocks(Answer(charts=(chart("line", points=points),)))
    (drawing,) = of_type(message, "data_visualization")
    categories = drawing["chart"]["axis_config"]["categories"]
    assert len(categories) == CHART_CATEGORIES if note else points
    assert categories[-1] == f"2026-{points - 1:03d}"  # a line keeps its latest points
    assert ("The chart shows the last" in texts(message)) is note


def test_a_bar_chart_keeps_its_first_categories() -> None:
    message = to_slack_blocks(Answer(charts=(chart("bar", points=CHART_CATEGORIES + 1),)))
    (drawing,) = of_type(message, "data_visualization")
    assert drawing["chart"]["axis_config"]["categories"][0] == "2026-000"
    assert "The chart shows the first 20 of 21 categories." in texts(message)


@pytest.mark.parametrize(("metrics", "drawn"), [(CHART_SERIES, True), (CHART_SERIES + 1, False)])
def test_series_limit(metrics: int, drawn: bool) -> None:
    message = to_slack_blocks(Answer(charts=(chart("column", metrics=metrics),)))
    assert bool(of_type(message, "data_visualization")) is drawn
    assert of_type(message, "data_table")


@pytest.mark.parametrize(("points", "other"), [(PIE_SEGMENTS, False), (PIE_SEGMENTS + 1, True)])
def test_pie_segments_limit(points: int, other: bool) -> None:
    message = to_slack_blocks(Answer(charts=(chart("pie", points=points),)))
    (drawing,) = of_type(message, "data_visualization")
    segments = drawing["chart"]["segments"]
    assert len(segments) == PIE_SEGMENTS
    assert (segments[-1]["label"] == "Other") is other


def test_charts_per_message_limit() -> None:
    charts = tuple(chart("column", title=f"C{i}") for i in range(CHARTS_PER_MESSAGE + 1))
    message = to_slack_blocks(Answer(charts=charts))
    assert len(of_type(message, "data_visualization")) == CHARTS_PER_MESSAGE
    assert len(of_type(message, "data_table")) == CHARTS_PER_MESSAGE + 1
    assert message.dropped_charts == 1


@pytest.mark.parametrize(("points", "shown"), [(TABLE_ROWS, TABLE_ROWS), (TABLE_ROWS + 1, TABLE_ROWS)])
def test_table_rows_limit(points: int, shown: int) -> None:
    message = to_slack_blocks(Answer(charts=(chart("table", points=points),)))
    (table,) = of_type(message, "data_table")
    assert len(table["rows"]) == shown + 1
    assert (f"The table shows {shown} of {points} rows." in texts(message)) is (points > shown)


def test_table_characters_limit() -> None:
    # Each data row is the label (8 chars) and the value ("$n", 2 to 4 chars); the header is "Month" + "M0".
    long = chart("table", points=150).model_copy(
        update={"row_labels": tuple((f"{'x' * 130}{r:03d}",) for r in range(150))}
    )
    message = to_slack_blocks(Answer(charts=(long,)))
    (table,) = of_type(message, "data_table")
    used = sum(len(cell["text"]) for row in table["rows"] for cell in row)
    assert used <= TABLE_CHARS
    assert len(table["rows"]) - 1 < 150
    assert "The table shows" in texts(message)


def test_labels_and_titles_are_clipped_and_stay_distinct() -> None:
    source = chart("column", points=3, title="T" * (TITLE_CHARS + 5)).model_copy(
        update={"row_labels": (("A" * 30,), ("A" * 30,), ("B",))}
    )
    (drawing,) = of_type(to_slack_blocks(Answer(charts=(source,))), "data_visualization")
    labels = drawing["chart"]["axis_config"]["categories"]
    assert len(drawing["title"]) == TITLE_CHARS
    assert all(len(label) <= LABEL_CHARS for label in labels)
    assert len(set(labels)) == len(labels)


def test_a_gap_in_a_line_is_not_drawn_as_zero() -> None:
    gappy = chart("line").model_copy(update={"rows": ((1.0,), (None,), (3.0,), (4.0,))})
    message = to_slack_blocks(Answer(charts=(gappy,)))
    assert not of_type(message, "data_visualization")
    assert of_type(message, "data_table")


def test_a_long_line_with_repeating_labels_keeps_its_latest_values() -> None:
    days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    points = CHART_CATEGORIES + 8
    weekly = chart("line", points=points).model_copy(
        update={"row_labels": tuple((days[r % 7],) for r in range(points))}
    )
    (block,) = of_type(to_slack_blocks(Answer(charts=(weekly,))), "data_visualization")
    values = [point["value"] for point in block["chart"]["series"][0]["data"]]
    assert values == [float(r + 1) for r in range(8, points)]


def test_long_text_splits_into_sections() -> None:
    message = to_slack_blocks(Answer(text="x" * (SECTION_CHARS + 1)))
    assert [len(b["text"]["text"]) for b in of_type(message, "section")] == [SECTION_CHARS, 1]


def test_buttons_carry_the_reply_and_the_callers_data() -> None:
    answer = Answer(
        questions=(ClarifyingQuestion(text="Region?", options=("EMEA", "APAC")),),
        suggestions=(Suggestion(text="By month", query="Show revenue by month"),),
    )
    actions = of_type(to_slack_blocks(answer, button_data={"thread_ts": "1.2"}), "actions")
    first, suggestion = actions[0]["elements"][0], actions[1]["elements"][0]
    assert ACTION_ID_PATTERN.match(first["action_id"])
    assert ACTION_ID_PATTERN.match(suggestion["action_id"])
    assert first["action_id"] != suggestion["action_id"]
    assert json.loads(first["value"]) == {"thread_ts": "1.2", "text": "EMEA"}
    assert json.loads(suggestion["value"]) == {"thread_ts": "1.2", "text": "Show revenue by month"}


def test_found_objects_are_a_table_only_without_a_chart() -> None:
    objects = (FoundObject(id="m", type="metric", title="Revenue"),)
    assert of_type(to_slack_blocks(Answer(objects=objects)), "data_table")[0]["caption"] == "Metrics"
    with_chart = to_slack_blocks(Answer(objects=objects, charts=(chart("column"),)))
    assert [t["caption"] for t in of_type(with_chart, "data_table")] == ["Title"]


def test_federated_choice_is_buttons() -> None:
    refs = (WorkspaceRef(id="sales", title="Sales"), WorkspaceRef(id="support", title="Support"))
    answer = FederatedAnswer(
        merged_text="Which should I use?",
        state="input-required",
        pending=PendingInput(kind="choose_workspace", text="Which should I use?", choices=refs),
    )
    (actions,) = of_type(to_slack_blocks(answer), "actions")
    assert [json.loads(e["value"])["text"] for e in actions["elements"]] == ["Sales", "Support"]
