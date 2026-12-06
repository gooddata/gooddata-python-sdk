# (C) 2026 GoodData Corporation
"""An answer as a Slack message: mrkdwn text and Block Kit blocks.

A chart becomes Slack's own `data_visualization` block, drawn from the raw values, with its rows
under it in a sortable `data_table` that shows GoodData's formatted values. Slack checks every
limit of those blocks and refuses the whole message when one is broken, so the limits are module
constants, enforced here, and every message also carries `fallback_blocks`: the same answer with
no chart or table blocks, to send when Slack refuses the first.

Clarifying questions, suggestions and workspace choices become buttons. Each button's `value` is
JSON with the text to send back as the user's next question; route their clicks with
`ACTION_ID_PATTERN`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import JsonValue

from gooddata_a2a_client.answer import Answer, Chart, ClarifyingQuestion, FoundObject
from gooddata_a2a_client.render._shared import NO_TEXT, object_table
from gooddata_a2a_client.series import EMPTY_LABEL, number, to_series

if TYPE_CHECKING:
    # Not imported at run time: the federation package imports the renderers.
    from gooddata_a2a_client.federation.models import FederatedAnswer

SECTION_CHARS = 2900
MAX_BLOCKS = 50
CHARTS_PER_MESSAGE = 2
CHART_CATEGORIES = 20
CHART_SERIES = 12
PIE_SEGMENTS = 12
LABEL_CHARS = 20
TITLE_CHARS = 50
TABLE_ROWS = 200
TABLE_COLUMNS = 20
TABLE_CHARS = 20_000
PAGE_SIZE = 10
MAX_BUTTONS = 5
BUTTON_CHARS = 75
ACTION_ID_PREFIX = "gooddata_reply_"
ACTION_ID_PATTERN = re.compile(rf"^{ACTION_ID_PREFIX}\d+_\d+$")
_SLACK_CHART = {"column": "bar", "bar": "bar", "line": "line", "area": "area", "pie": "pie", "donut": "pie"}


@dataclass(frozen=True)
class SlackMessage:
    """An answer ready for `chat.postMessage` or `chat.update`.

    Attributes:
        blocks: The message blocks, charts and tables included.
        text: The answer as mrkdwn, for notifications and screen readers.
        fallback_blocks: The same answer without chart and table blocks, for when Slack refuses
            `blocks` (`invalid_blocks`).
        dropped_charts: Charts shown as a table only, because a message draws at most
            `CHARTS_PER_MESSAGE`.
    """

    blocks: tuple[JsonValue, ...]
    text: str
    fallback_blocks: tuple[JsonValue, ...]
    dropped_charts: int = 0


def to_slack_mrkdwn(markdown: str) -> str:
    """Convert GoodData's Markdown to Slack mrkdwn.

    Bold, italic, strikethrough, headings and links are rewritten outside code spans and blocks;
    `&`, `<` and `>` are escaped everywhere, as Slack requires.
    """
    parts = re.split(r"(```.*?```|`[^`\n]+`)", markdown, flags=re.DOTALL)
    return "".join(_escape(part) if i % 2 else _convert(part) for i, part in enumerate(parts))


def to_slack_blocks(
    answer: Answer | FederatedAnswer, *, button_data: Mapping[str, JsonValue] | None = None
) -> SlackMessage:
    """Render the answer as Slack blocks.

    Args:
        answer: The answer to render.
        button_data: Extra fields put in every button's JSON `value`, such as the thread the
            reply belongs to.

    Returns:
        The message, with its text-only fallback.
    """
    extra = dict(button_data or {})
    charts: list[tuple[str | None, Chart]]
    choices: list[tuple[str, str]]
    objects: tuple[FoundObject, ...]
    if isinstance(answer, Answer):
        text = to_slack_mrkdwn(answer.text.strip() or (answer.error.user_message if answer.error else NO_TEXT))
        charts = [(None, chart) for chart in answer.charts]
        questions = list(answer.questions)
        heading, choices = "*You could also ask:*", [(s.text, s.query or s.text) for s in answer.suggestions]
        objects = answer.objects if not answer.charts else ()
    else:
        text = to_slack_mrkdwn(answer.merged_text.strip() or NO_TEXT)
        charts = [(c.workspace_title, c.chart) for c in answer.charts]
        pending = answer.pending
        choosing = pending is not None and pending.kind == "choose_workspace"
        questions = list(pending.questions) if pending is not None and not choosing else []
        heading = "*Which workspace should I use?*"
        choices = [(c.title, c.title) for c in pending.choices] if pending is not None and choosing else []
        objects = ()

    sections: list[JsonValue] = [_section(text[i : i + SECTION_CHARS]) for i in range(0, len(text), SECTION_CHARS)]
    drawn, plain = list(sections), list(sections)
    table_chars = TABLE_CHARS // max(len(charts), 1)
    dropped = 0
    for index, (workspace, chart) in enumerate(charts):
        if workspace:
            source = _context(f"From {_escape(workspace)}")
            drawn.append(source)
            plain.append(source)
        elements, skipped = _chart(chart, draw=index < CHARTS_PER_MESSAGE, table_chars=table_chars)
        drawn += elements
        dropped += skipped
        plain.append(_context(f"*{_escape(chart.title or 'Result')}*: Slack could not show this chart."))
    if objects:
        drawn += _objects(objects)
        plain.append(_context("Slack could not show the workspace objects GoodData found."))
    tail: list[JsonValue] = []
    for i, question in enumerate(questions):
        tail += _question(i, question, extra)
    if choices:
        tail += [_section(heading), _buttons(len(questions), choices, extra)]
    drawn += tail
    plain += tail
    return SlackMessage(
        blocks=tuple(drawn[:MAX_BLOCKS]),
        text=text,
        fallback_blocks=tuple(plain[:MAX_BLOCKS]),
        dropped_charts=dropped,
    )


def _convert(text: str) -> str:
    text = _escape(text)
    text = re.sub(r"(?<![*\w])\*(?!\*|\s)(.+?)(?<![\s*])\*(?![*\w])", r"_\1_", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"__(.+?)__", r"*\1*", text)
    text = re.sub(r"~~(.+?)~~", r"~\1~", text)
    text = re.sub(r"^#{1,6}\s+(.+?)\s*#*$", r"*\1*", text, flags=re.MULTILINE)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", text)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _section(text: str) -> dict[str, JsonValue]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _context(text: str) -> dict[str, JsonValue]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _chart(chart: Chart, *, draw: bool, table_chars: int) -> tuple[list[JsonValue], int]:
    """Return a chart's blocks (drawing, table, note) and 1 when a drawing was left out by the limit."""
    title = _escape(chart.title or "Result")
    if chart.rows_error:
        return [_section(f"*{title}*\n_{_escape(chart.rows_error)}_")], 0
    blocks: list[JsonValue] = []
    notes: list[str] = []
    drawing, note = _visualization(chart)
    skipped = 0
    if drawing is not None and draw:
        blocks.append(drawing)
        if note:
            notes.append(note)
    elif drawing is not None:
        skipped = 1
    table, shown = _chart_table(chart, table_chars)
    if table is not None:
        blocks.append(table)
    total = max(chart.row_count, len(chart.rows))
    if chart.truncated or total > shown:
        notes.append(f"The table shows {shown} of {total} rows.")
    if notes:
        blocks.append(_context(" ".join(notes)))
    if not blocks:
        blocks.append(_section(f"*{title}*"))
    return blocks, skipped


def _visualization(chart: Chart) -> tuple[dict[str, JsonValue] | None, str | None]:
    """Return Slack's chart block for the rows, or None, with a note on what it leaves out.

    Slack checks every limit: at most 20 categories and 12 series, labels and series names up to
    20 characters, and every series needs a point for every category.
    """
    series = to_series(chart)
    chart_type = _SLACK_CHART.get(series.kind) if series is not None else None
    if series is None or chart_type is None or len(series.lines) > CHART_SERIES or len(series.categories) < 2:
        return None, None
    block: dict[str, JsonValue] = {"type": "data_visualization", "title": _clip(chart.title or "Result", TITLE_CHARS)}
    if chart_type == "pie":
        if len(series.lines) != 1:
            return None, None
        points = zip(series.categories, series.lines[0].values, strict=True)
        segments = sorted(((x, y) for x, y in points if y is not None and y > 0), key=lambda p: p[1], reverse=True)
        if len(segments) < 2:
            return None, None
        pie_note = None
        if len(segments) > PIE_SEGMENTS:
            rest = segments[PIE_SEGMENTS - 1 :]
            segments = [*segments[: PIE_SEGMENTS - 1], ("Other", sum(y for _, y in rest))]
            pie_note = f"The chart groups the smallest {len(rest)} slices as Other."
        names = _labels([x for x, _ in segments])
        block["chart"] = {
            "type": "pie",
            "segments": [{"label": name, "value": y} for name, (_, y) in zip(names, segments, strict=True)],
        }
        return block, pie_note
    categories = list(series.categories)
    # Time runs left to right, so a long line keeps its latest points; a bar chart keeps its first.
    kept = categories[:CHART_CATEGORIES] if chart_type == "bar" else categories[-CHART_CATEGORIES:]
    offset = 0 if chart_type == "bar" else len(categories) - len(kept)
    names = _labels(kept)
    drawn_series: list[JsonValue] = []
    for name, line in zip(_labels([line.name for line in series.lines]), series.lines, strict=True):
        values = line.values[offset : offset + len(kept)]
        if chart_type != "bar" and any(v is None for v in values):
            return None, None  # a gap drawn as zero would be a dip that is not there
        drawn_series.append(
            {"name": name, "data": [{"label": n, "value": v or 0} for n, v in zip(names, values, strict=True)]}
        )
    axis: dict[str, JsonValue] = {"categories": list(names)}
    if series.x_title:
        axis["x_label"] = _clip(series.x_title, TITLE_CHARS)
    if len(chart.metrics) == 1 and chart.metrics[0].name:
        axis["y_label"] = _clip(chart.metrics[0].name, TITLE_CHARS)
    block["chart"] = {"type": chart_type, "series": drawn_series, "axis_config": axis}
    note = None
    if len(kept) < len(categories):
        which = "first" if chart_type == "bar" else "last"
        note = f"The chart shows the {which} {len(kept)} of {len(categories)} categories."
    return block, note


def _chart_table(chart: Chart, chars: int) -> tuple[dict[str, JsonValue] | None, int]:
    """Return the rows as a `data_table` of formatted values, and how many rows fit.

    Number cells carry the raw value too, so the column sorts as numbers.
    """
    header = [c.name or " " for c in chart.attributes] + [c.name or " " for c in chart.metrics]
    formatted = chart.formatted_rows if len(chart.formatted_rows) == len(chart.rows) else chart.rows
    rows: list[list[dict[str, JsonValue]]] = [[_text_cell(name) for name in header]]
    rows += [
        [*map(_text_cell, labels), *map(_number_cell, values, shown)]
        for labels, values, shown in zip(chart.row_labels, chart.rows, formatted, strict=False)
    ]
    return _data_table(chart.title or "Result", rows, chars)


def _objects(objects: Sequence[FoundObject]) -> list[JsonValue]:
    caption, header, rows = object_table(objects)
    table, shown = _data_table(caption, [[_text_cell(v) for v in row] for row in [header, *rows]], TABLE_CHARS)
    blocks: list[JsonValue] = [table] if table is not None else []
    if shown < len(rows):
        blocks.append(_context(f"The table shows {shown} of {len(rows)} objects."))
    return blocks


def _data_table(
    caption: str, rows: list[list[dict[str, JsonValue]]], chars: int
) -> tuple[dict[str, JsonValue] | None, int]:
    """Return a header and as many rows as Slack takes, with how many data rows fit."""
    kept = [rows[0][:TABLE_COLUMNS]]
    used = sum(_size(cell) for cell in kept[0])
    for row in rows[1 : TABLE_ROWS + 1]:
        size = sum(_size(cell) for cell in row[:TABLE_COLUMNS])
        if used + size > chars:
            break
        kept.append(row[:TABLE_COLUMNS])
        used += size
    if len(kept) < 2:
        return None, 0
    table: list[JsonValue] = [list(row) for row in kept]
    return {"type": "data_table", "caption": _clip(caption, TITLE_CHARS), "page_size": PAGE_SIZE, "rows": table}, len(
        kept
    ) - 1


def _size(cell: dict[str, JsonValue]) -> int:
    text = cell.get("text")
    return len(text) if isinstance(text, str) else 0


def _text_cell(value: JsonValue) -> dict[str, JsonValue]:
    return {"type": "raw_text", "text": EMPTY_LABEL if value is None or value == "" else str(value)}


def _number_cell(value: JsonValue, shown: JsonValue) -> dict[str, JsonValue]:
    text = "–" if shown is None or shown == "" else str(shown)
    raw = number(value)
    if raw is None:
        return {"type": "raw_text", "text": text}
    return {"type": "raw_number", "value": raw, "text": text}


def _question(index: int, question: ClarifyingQuestion, extra: dict[str, JsonValue]) -> list[JsonValue]:
    blocks: list[JsonValue] = [_section(f"*{_escape(question.text)}*")]
    if question.options:
        blocks.append(_buttons(index, [(option, option) for option in question.options], extra))
    return blocks


def _buttons(group: int, choices: Sequence[tuple[str, str]], extra: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Return buttons whose value carries the text to send back as the user's next question."""
    elements: list[JsonValue] = [
        {
            "type": "button",
            "action_id": f"{ACTION_ID_PREFIX}{group}_{j}",
            "text": {"type": "plain_text", "text": _clip(title, BUTTON_CHARS)},
            "value": json.dumps({**extra, "text": reply}),
        }
        for j, (title, reply) in enumerate(choices[:MAX_BUTTONS])
    ]
    return {"type": "actions", "elements": elements}


def _labels(texts: Sequence[str]) -> list[str]:
    """Return each text cut to Slack's 20 characters, still distinct from the others."""
    out: list[str] = []
    for text in texts:
        text = text or EMPTY_LABEL
        short, n = _clip(text, LABEL_CHARS), 2
        while short in out:
            suffix = f" {n}"
            short, n = _clip(text, LABEL_CHARS - len(suffix)) + suffix, n + 1
        out.append(short)
    return out


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
