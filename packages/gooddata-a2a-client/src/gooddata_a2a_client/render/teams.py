# (C) 2026 GoodData Corporation
"""An answer as a Microsoft Teams Adaptive Card.

Teams draws charts natively from its Adaptive Card 1.5 `Chart.*` elements, so the rows GoodData
shares become a chart in the chat, not a picture of one. Every chart carries its rows as a table
`fallback`, which is what a client without chart support shows instead. Clarifying questions,
suggestions and workspace choices become buttons that post the choice back as an ordinary chat
message (`messageBack`), so the reply goes through the same path as anything the user types.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import JsonValue

from gooddata_a2a_client.answer import Answer, Chart, ClarifyingQuestion
from gooddata_a2a_client.render._shared import NO_TEXT, object_table
from gooddata_a2a_client.series import Series, to_series

if TYPE_CHECKING:
    # Not imported at run time: the federation package imports the renderers.
    from gooddata_a2a_client.federation.models import FederatedAnswer

CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"
CARD_SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
MAX_POINTS = 60
MAX_SERIES = 8
MAX_TABLE_ROWS = 30
MAX_OPTIONS = 6
DRAWN = frozenset({"column", "bar", "line", "area", "pie", "donut"})


@dataclass(frozen=True)
class AdaptiveCard:
    """An Adaptive Card 1.5 ready to attach to a Teams message.

    Attributes:
        content: The card.
        content_type: The attachment content type Teams expects for it.
    """

    content: dict[str, JsonValue]
    content_type: str = CONTENT_TYPE

    def to_attachment(self) -> dict[str, JsonValue]:
        """Return the card as a Bot Framework activity attachment."""
        return {"contentType": self.content_type, "content": self.content}


def to_adaptive_card(answer: Answer | FederatedAnswer, *, include_text: bool = True) -> AdaptiveCard:
    """Render the answer as one Adaptive Card.

    The card holds, in order: the answer text, clarifying questions with their options as buttons,
    each chart (a Teams chart with a table fallback, or a table), the found objects when there is
    no chart, and suggestions as buttons. A federated answer holds its combined text, each chart
    under the workspace it came from, and the workspaces to choose from or the questions to answer.

    Teams limits a card to about 28 KB; an answer with several large charts can exceed it.

    Args:
        answer: The answer to render.
        include_text: Whether to put the answer text in the card; pass False when the text goes
            in the message itself and the card only carries charts and buttons.

    Returns:
        The card.
    """
    if not isinstance(answer, Answer):
        return AdaptiveCard(content=card(_federated(answer, include_text)))
    body: list[JsonValue] = []
    if include_text:
        body.append(_text(answer.text.strip() or (answer.error.user_message if answer.error else NO_TEXT)))
    body += _questions(answer.questions)
    for chart in answer.charts:
        body += chart_elements(chart)
    if answer.objects and not answer.charts:
        caption, header, rows = object_table(answer.objects)
        body += [_heading(caption), _table(header, rows[:MAX_TABLE_ROWS])]
        if len(rows) > MAX_TABLE_ROWS:
            body.append(_note(f"Showing {MAX_TABLE_ROWS} of {len(rows)} objects."))
    if answer.suggestions:
        body.append(_text("You could also ask:", bold=True))
        body.append(_buttons([(s.text, s.query or s.text) for s in answer.suggestions]))
    return AdaptiveCard(content=card(body))


def card(body: Sequence[JsonValue]) -> dict[str, JsonValue]:
    """Return an Adaptive Card 1.5 with the given body, full width in Teams."""
    return {
        "$schema": CARD_SCHEMA,
        "type": "AdaptiveCard",
        "version": "1.5",
        "msteams": {"width": "Full"},
        "body": list(body),
    }


def chart_elements(chart: Chart) -> list[JsonValue]:
    """Return a chart's card elements: its title, the drawing or table, and a note on hidden rows."""
    elements: list[JsonValue] = [_heading(chart.title or "Result")]
    if chart.rows_error:
        elements.append(_note(chart.rows_error))
        return elements
    table = _chart_table(chart)
    drawing = _drawing(chart)
    if drawing is None:
        elements.append(table)
    else:
        drawing["fallback"] = table
        elements.append(drawing)
    shown = min(len(chart.rows), MAX_TABLE_ROWS if drawing is None else MAX_POINTS)
    total = max(chart.row_count, len(chart.rows))
    if chart.truncated or total > shown:
        elements.append(_note(f"Showing {shown} of {total} rows."))
    return elements


def _federated(answer: FederatedAnswer, include_text: bool) -> list[JsonValue]:
    body: list[JsonValue] = []
    if include_text:
        body.append(_text(answer.merged_text.strip() or NO_TEXT))
    for attributed in answer.charts:
        body.append(_note(f"From {attributed.workspace_title}"))
        body += chart_elements(attributed.chart)
    pending = answer.pending
    if pending is not None and pending.kind == "choose_workspace":
        body.append(_buttons([(choice.title, choice.title) for choice in pending.choices]))
    elif pending is not None:
        body += _questions(pending.questions)
    return body


def _drawing(chart: Chart) -> dict[str, JsonValue] | None:
    """Return the `Chart.*` element the rows can honestly carry, or None for a table."""
    series = to_series(chart)
    if series is None or series.kind not in DRAWN or len(series.lines) > MAX_SERIES:
        return None
    if not 2 <= len(series.categories) <= MAX_POINTS:
        return None
    kind = series.kind
    header: dict[str, JsonValue] = {"title": chart.title, "colorSet": "categorical"}
    axes: dict[str, JsonValue] = {
        "xAxisTitle": series.x_title,
        "yAxisTitle": series.lines[0].name if len(series.lines) == 1 else "",
    }
    if len(series.lines) == 1:
        points = _points(series, 0)
        if kind in ("pie", "donut"):
            return {
                "type": "Chart.Pie" if kind == "pie" else "Chart.Donut",
                **header,
                "data": [{"legend": x, "value": y} for x, y in points],
            }
        if kind in ("column", "bar"):
            return {
                "type": "Chart.VerticalBar" if kind == "column" else "Chart.HorizontalBar",
                **header,
                **axes,
                "data": [{"x": x, "y": y} for x, y in points],
            }
    grouped: list[JsonValue] = [
        {"legend": line.name, "values": [{"x": x, "y": y} for x, y in _points(series, i)]}
        for i, line in enumerate(series.lines)
    ]
    if kind in ("line", "area"):
        return {"type": "Chart.Line", **header, **axes, "data": grouped}
    if kind in ("column", "bar"):
        return {"type": "Chart.VerticalBar.Grouped", **header, **axes, "data": grouped}
    return None


def _points(series: Series, index: int) -> list[tuple[str, float]]:
    line = series.lines[index]
    return [(x, y) for x, y in zip(series.categories, line.values, strict=True) if y is not None]


def _chart_table(chart: Chart) -> dict[str, JsonValue]:
    header = [c.name for c in chart.attributes] + [c.name for c in chart.metrics]
    pairs = zip(chart.row_labels, chart.formatted_rows, strict=False)
    rows: list[list[JsonValue]] = [[*labels, *shown] for labels, shown in pairs]
    return _table(header, rows[:MAX_TABLE_ROWS])


def _questions(questions: Sequence[ClarifyingQuestion]) -> list[JsonValue]:
    elements: list[JsonValue] = []
    for question in questions:
        elements.append(_text(question.text, bold=True))
        options = question.options[:MAX_OPTIONS]
        if options:
            elements.append(_buttons([(option, option) for option in options]))
    return elements


def _buttons(choices: Sequence[tuple[str, str]]) -> dict[str, JsonValue]:
    """Return buttons that each post their text back to the bot as if the user typed it."""
    actions: list[JsonValue] = [
        {
            "type": "Action.Submit",
            "title": title,
            "data": {"msteams": {"type": "messageBack", "text": text, "displayText": title}},
        }
        for title, text in choices[:MAX_OPTIONS]
    ]
    return {"type": "ActionSet", "actions": actions}


def _table(header: Sequence[str], rows: Sequence[Sequence[JsonValue]]) -> dict[str, JsonValue]:
    table: list[JsonValue] = [{"type": "TableRow", "cells": [_cell(name, bold=True) for name in header]}]
    table += [{"type": "TableRow", "cells": [_cell(value) for value in row]} for row in rows]
    return {
        "type": "Table",
        "firstRowAsHeader": True,
        "showGridLines": True,
        "columns": [{"width": 1} for _ in header],
        "rows": table,
    }


def _cell(value: JsonValue, *, bold: bool = False) -> dict[str, JsonValue]:
    text = "" if value is None else str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    return {"type": "TableCell", "items": [_text(text, bold=bold)]}


def _text(text: str, *, bold: bool = False) -> dict[str, JsonValue]:
    block: dict[str, JsonValue] = {"type": "TextBlock", "text": text, "wrap": True}
    if bold:
        block["weight"] = "Bolder"
    return block


def _heading(text: str) -> dict[str, JsonValue]:
    return {"type": "TextBlock", "text": text, "weight": "Bolder", "size": "Medium", "wrap": True}


def _note(text: str) -> dict[str, JsonValue]:
    return {"type": "TextBlock", "text": text, "wrap": True, "isSubtle": True, "size": "Small"}
