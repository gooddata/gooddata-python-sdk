# (C) 2026 GoodData Corporation
"""Render a chat turn's non-text parts into the prose an evaluator can read."""

import json
import math
import re
from decimal import Decimal
from typing import Any

from gooddata_eval.core.chat.chart_reading import ChartReading, ChartValue
from gooddata_eval.core.models import AacBucketRef, AacQueryField, ChatResult, CreatedVisualization

# How the line that describes a chart starts; the judge prompt in ``agentic/general_question.py`` names it too.
CHART_LINE_START = "[Chart shown to the user:"
_MAX_UNHANDLED_PART_CHARS = 2000
# Filter keys whose value names a query field or an object; any other value is a literal.
_REFERENCE_KEYS = frozenset({"using", "by", "attribute", "metric", "metrics"})
# Values of one filter list written out; the rest are counted.
_MAX_FILTER_VALUES = 10


def _number(value: float) -> str:
    """A raw number as the chart holds it, never in exponent notation, for the number format to round.

    No thousands separators: the judge reads a comma right after the digits of a number format as a
    division by 1,000, and the cells of a row are separated by commas. A whole number is written as the
    shortest decimal that reads back as the same double, so every digit it holds shows and none it lacks;
    any other to 15 significant digits, the precision a double keeps, so binary noise does not show.
    """
    value = float(value)
    if not math.isfinite(value):
        return str(value)
    if value.is_integer():
        return format(Decimal(repr(value)).to_integral_value(), "f")
    text = format(Decimal(f"{value:.15g}"), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _ref(using: str) -> str:
    return f"{{{using}}}" if "/" in using else using


def _field_ref(query_field: AacQueryField | str | None) -> str:
    """A query field as the objects it uses, e.g. ``{metric/revenue}`` or ``SUM of {fact/price}``.

    A derived metric is named by its kind, and a metric's own filter is written after it.
    """
    if query_field is None:
        return "?"
    if isinstance(query_field, str):
        return _ref(query_field)
    text = _ref(query_field.using)
    if query_field.aggregation:
        text = f"{query_field.aggregation} of {text}"
    if query_field.type:
        text = f"{query_field.type} of {text}"
    if query_field.filter_by:
        text += f" (filtered by {'; '.join(_filter(None, f) for f in query_field.filter_by.values())})"
    return text


def _bucket(viz: CreatedVisualization, items: list[AacBucketRef | str | None]) -> str:
    refs = []
    for item in items:
        if item is None:
            continue
        alias = item if isinstance(item, str) else item.field
        refs.append(_field_ref(viz.query.fields.get(alias)))
    return ", ".join(refs) or "none"


def _filter_value(viz: CreatedVisualization | None, key: str, value: Any) -> str:
    if isinstance(value, list):
        shown = [_filter_value(viz, key, item) for item in value[:_MAX_FILTER_VALUES]]
        more = len(value) - len(shown)
        return "[" + ", ".join(shown) + (f", … {more} more" if more > 0 else "") + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_filter_value(viz, k, v)}" for k, v in value.items()) + "}"
    if isinstance(value, str) and key in _REFERENCE_KEYS:
        if viz is not None and value in viz.query.fields:
            return _field_ref(viz.query.fields[value])
        if "/" in value:
            return _ref(value)
    return json.dumps(value, ensure_ascii=False)


def _filter(viz: CreatedVisualization | None, entry: dict) -> str:
    """One filter: its type, then each of its settings, with a field written as the objects it uses."""
    kind = str(entry.get("type") or "filter")
    settings = ", ".join(f"{k}: {_filter_value(viz, k, v)}" for k, v in entry.items() if k != "type")
    return f"{kind} ({settings})" if settings else kind


def _filters(viz: CreatedVisualization) -> str:
    return "; ".join(_filter(viz, f) for f in viz.query.filter_by.values()) or "none"


def _one_line(number_format: str) -> str:
    """A number format on one line: a format with conditions puts each section on its own line."""
    return re.sub(r"\s*\n\s*", " ", number_format.strip())


def _cell(cell: ChartValue, *, with_format: bool) -> str:
    if cell.value is None:
        value = "(empty value)" if cell.is_attribute else "no data"
    elif isinstance(cell.value, str):
        value = cell.value
    else:
        value = _number(cell.value)
    if with_format and cell.format and not isinstance(cell.value, str):
        return f'{cell.title} = {value} (number format "{_one_line(cell.format)}")'
    return f"{cell.title} = {value}"


def _reading(reading: ChartReading) -> str:
    if reading.skipped is not None:
        return f"values: not read ({reading.skipped})"
    if reading.error is not None:
        return f"values: unavailable ({reading.error})"
    total = reading.total_rows if reading.total_rows is not None else len(reading.rows)
    if total > len(reading.rows):
        return f"values: not listed (the chart has {total} rows)"
    if not reading.rows:
        return "values: no data"
    note = " as the agent read them" if reading.source == "agent" else ""
    if len(reading.rows) == 1:
        return f"values{f' ({note.strip()})' if note else ''}: " + "; ".join(
            _cell(c, with_format=True) for c in reading.rows[0]
        )
    rows = " | ".join(
        f"row {i}: " + ", ".join(_cell(c, with_format=False) for c in row) for i, row in enumerate(reading.rows, 1)
    )
    formats = list(
        dict.fromkeys(
            (c.title, c.format) for row in reading.rows for c in row if c.format and not isinstance(c.value, str)
        )
    )
    tail = "; number formats: " + ", ".join(f'{t} "{_one_line(f)}"' for t, f in formats) if formats else ""
    return f"values (all {len(reading.rows)} rows{note}): {rows}{tail}"


def render_visualization(viz: CreatedVisualization, reading: ChartReading | None) -> str:
    """One line describing a chart the user sees under the reply, and the rows it shows when ``reading`` is given.

    Object references stay ``{type/id}`` tokens, so the caller writes them out as titles together with
    those of the reply text. A raw number is given with the metric's number format, because the eval does
    not reimplement how the UI formats numbers; a value the agent read is already the display string.
    """
    parts = [f'{viz.type} "{viz.title or "untitled"}"', f"metrics: {_bucket(viz, viz.metrics)}"]
    for label, items in (
        ("view by", viz.view_by),
        ("segment by", viz.segment_by),
        ("rows", viz.rows),
        ("columns", viz.columns),
        ("size by", viz.size_by),
        ("from", [viz.from_] if viz.from_ is not None else []),
        ("to", [viz.to] if viz.to is not None else []),
    ):
        if items:
            parts.append(f"{label}: {_bucket(viz, list(items))}")
    parts.append(f"filters: {_filters(viz)}")
    if reading is not None:
        parts.append(_reading(reading))
    return f"{CHART_LINE_START} " + "; ".join(parts) + "]"


def render_search_results(part: dict) -> str:
    """Render one ``searchResults`` part as the list of objects it resolved."""
    objects = part.get("objects") or []
    if not objects:
        return ""
    lines = []
    for obj in objects:
        title = str(obj.get("title") or "").strip()
        obj_id = str(obj.get("id") or "").strip()
        obj_type = str(obj.get("type") or "").strip()
        label = f"{title} ({obj_type}/{obj_id})" if obj_id else title
        description = str(obj.get("description") or "").strip()
        lines.append(f"- {label}: {description}" if description else f"- {label}")
    requested = str(part.get("requestedObjectType") or "object").strip()
    return f"Search results ({len(objects)} {requested}):\n" + "\n".join(lines)


def render_unhandled_part(part: dict) -> str:
    """Render an unmodelled part, preserving questionnaires and capping other payloads."""
    ptype = str(part.get("type") or "unknown")
    body = json.dumps({k: v for k, v in part.items() if k != "type"}, ensure_ascii=False)
    if ptype != "clarifyingQuestions" and len(body) > _MAX_UNHANDLED_PART_CHARS:
        body = body[:_MAX_UNHANDLED_PART_CHARS] + "… (truncated)"
    return f"[{ptype}]\n{body}"


def render_answer_text(result: ChatResult) -> str:
    """Everything the agent said this turn: prose plus the content-bearing parts.

    Alert proposals are excluded -- ``agentic.alert_skill.render_alert_proposal`` renders
    those, and importing it here would close a cycle. Returns "" for a turn that produced
    nothing, so callers can keep using falsiness as their "the agent is stuck" signal.
    """
    chunks = [(result.text_response or "").strip()]
    chunks += [render_search_results(part) for part in result.search_results]
    chunks += [render_unhandled_part(part) for part in result.unhandled_parts]
    return "\n\n".join(chunk for chunk in chunks if chunk)
