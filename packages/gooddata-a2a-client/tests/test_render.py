# (C) 2026 GoodData Corporation
import os
from pathlib import Path
from typing import Literal

import pytest
from gooddata_a2a_client import (
    Answer,
    Chart,
    ClarifyingQuestion,
    Column,
    ErrorInfo,
    FoundObject,
    Suggestion,
    UnhandledArtifact,
    to_markdown,
)
from gooddata_a2a_client._wire import TaskFolder, from_json
from gooddata_a2a_client.federation import (
    AttributedChart,
    FederatedAnswer,
    PendingInput,
    WorkspaceAnswer,
    WorkspaceRef,
    template_synthesis,
)
from gooddata_a2a_client.readers import read_task
from gooddata_a2a_client.render import NO_TEXT
from gooddata_a2a_client.testing import load_stream, stream_names

GOLDEN = Path(__file__).parent / "golden"
Protocol = Literal["1.0", "0.3"]


def answer_from(name: str, protocol: Protocol) -> Answer:
    folder = TaskFolder()
    for event in load_stream(name, protocol)[0].events:
        folder.apply(from_json(event))
    return read_task(folder.task)


@pytest.mark.parametrize("protocol", ["1.0", "0.3"])
@pytest.mark.parametrize("name", stream_names())
def test_golden_markdown(name: str, protocol: Protocol) -> None:
    rendered = to_markdown(answer_from(name, protocol))
    path = GOLDEN / protocol.replace(".", "_") / f"{name}.md"
    if os.environ.get("GOLDEN_UPDATE"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    assert rendered == path.read_text(encoding="utf-8")


def chart(rows: int, *, row_count: int | None = None) -> Chart:
    return Chart(
        id="v",
        type="bar_chart",
        title="Sales | by product",
        columns=(Column(name="Product", type="attribute"), Column(name="Sales", type="metric")),
        row_labels=tuple((f"P{i}",) for i in range(rows)),
        rows=tuple((float(i),) for i in range(rows)),
        formatted_rows=tuple((f"${i}",) for i in range(rows)),
        row_count=row_count if row_count is not None else rows,
    )


def test_chart_table_uses_formatted_values_and_notes_hidden_rows() -> None:
    text = to_markdown(Answer(text="Here.", charts=(chart(3, row_count=10),)), max_rows=2)
    assert "**Sales \\| by product**" in text
    assert "| Product | Sales |\n|---|---|\n| P0 | $0 |\n| P1 | $1 |\n" in text
    assert "_Showing 2 of 10 rows._" in text


def test_chart_without_rows_says_why() -> None:
    missing = Chart(id="v", title="T", rows_error="No rows.")
    assert to_markdown(Answer(text="x", charts=(missing,))) == "x\n\n**T**\n\n_No rows._\n"


def test_questions_are_numbered_with_their_options() -> None:
    answer = Answer(
        text="I need to know more.",
        state="input-required",
        questions=(
            ClarifyingQuestion(text="Which revenue?", options=("Net", "Gross")),
            ClarifyingQuestion(text="Year?"),
        ),
    )
    assert "1. Which revenue?\n   - Net\n   - Gross\n2. Year?" in to_markdown(answer)


def test_objects_show_only_without_charts_and_mixed_types_get_a_column() -> None:
    objects = (
        FoundObject(id="a", type="metric", title="A", description="x" * 200),
        FoundObject(id="b", type="attribute", title="B"),
    )
    listed = to_markdown(Answer(text="Found 2.", objects=objects))
    assert "**Workspace objects**\n\n| Name | Type | Description |" in listed
    assert "| A | metric | " + "x" * 149 + "… |" in listed
    assert "| B | attribute | – |" in listed
    single = to_markdown(Answer(text="Found 1.", objects=objects[:1]))
    assert "**Metrics**\n\n| Name | Description |" in single
    assert "Workspace objects" not in to_markdown(Answer(text="Chart.", objects=objects, charts=(chart(1),)))


def test_empty_text_errors_suggestions_and_unhandled() -> None:
    assert to_markdown(Answer()) == f"{NO_TEXT}\n"
    failed = Answer(state="failed", error=ErrorInfo(code="TurnTimeout", user_message="Too slow."))
    assert to_markdown(failed) == "Too slow.\n"
    extra = Answer(
        text="Done.",
        suggestions=(Suggestion(text="By month"),),
        unhandled=(UnhandledArtifact(name="kda"), UnhandledArtifact(name="kda"), UnhandledArtifact(name="")),
    )
    assert to_markdown(extra) == (
        "Done.\n\n**You could also ask:**\n- By month\n\n"
        "_GoodData also returned results this view cannot show: kda, unnamed._\n"
    )


def federated_answer() -> FederatedAnswer:
    sales = answer_from("chart_follow_up", "1.0")
    workspaces = (
        WorkspaceAnswer(workspace_id="sales", title="Sales", status="answered", answer=sales),
        WorkspaceAnswer(
            workspace_id="support",
            title="Support",
            status="failed",
            error=ErrorInfo(code="TurnTimeout", user_message="GoodData took too long to answer."),
        ),
    )
    synthesis = template_synthesis(workspaces)
    return FederatedAnswer(
        merged_text=synthesis.text,
        workspaces=workspaces,
        charts=tuple(AttributedChart(workspace_id="sales", workspace_title="Sales", chart=c) for c in sales.charts),
        state="partial",
        synthesis=synthesis,
    )


def test_golden_federated_markdown() -> None:
    rendered = to_markdown(federated_answer())
    path = GOLDEN / "federated.md"
    if os.environ.get("GOLDEN_UPDATE"):
        path.write_text(rendered, encoding="utf-8")
    assert rendered == path.read_text(encoding="utf-8")


def test_federated_markdown_lists_the_choices_when_the_user_must_choose() -> None:
    refs = (WorkspaceRef(id="sales", title="Sales"), WorkspaceRef(id="support", title="Support"))
    answer = FederatedAnswer(
        merged_text="Which should I use?",
        state="input-required",
        pending=PendingInput(kind="choose_workspace", text="Which should I use?", choices=refs),
    )
    assert to_markdown(answer) == "Which should I use?\n\n- Sales\n- Support\n"
