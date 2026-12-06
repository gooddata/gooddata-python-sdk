# (C) 2026 GoodData Corporation
"""A chart's rows regrouped into the named series that chat and portal charts draw.

GoodData sends a chart as rows of attribute values and metric values. Teams' chart elements,
Slack's data visualization block and Vega-Lite all want categories and named series instead, so
the regrouping lives here, once.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from pydantic import JsonValue

from gooddata_a2a_client.answer import Chart

EMPTY_LABEL = "(empty)"
LABEL_SEPARATOR = " · "


@dataclass(frozen=True)
class SeriesLine:
    """One named series of a chart.

    Attributes:
        name: The series name: a metric, or a value of the second attribute.
        values: One value per category, None where the series has none or it is not a finite number.
        formatted: The values as GoodData formatted them, "" where there is none.
    """

    name: str
    values: tuple[float | None, ...]
    formatted: tuple[str, ...]


@dataclass(frozen=True)
class Series:
    """A chart as categories and series.

    Attributes:
        kind: The chart kind without the `_chart` suffix, such as `bar`, `column`, `line` or `pie`.
        x_title: The category axis title: the first attribute's name.
        categories: The category labels, in the order of the rows.
        lines: The series, each with one value per category.
    """

    kind: str
    x_title: str
    categories: tuple[str, ...]
    lines: tuple[SeriesLine, ...]


def chart_kind(declared: str | None) -> str:
    """Return a chart type as a kind: `column_chart` is `column`, a chart without a type is a table."""
    return (declared or "table").removesuffix("_chart")


def to_series(chart: Chart) -> Series | None:
    """Return the chart's rows as categories and series, or None when they form no series.

    Shapes covered: one attribute with one or more metrics (a series per metric), and two
    attributes with one metric (a series per value of the second attribute). Anything else, and a
    chart without rows, is a table.
    """
    attributes, metrics = chart.attributes, chart.metrics
    if not attributes or not metrics or not chart.rows:
        return None
    formatted = chart.formatted_rows if len(chart.formatted_rows) == len(chart.rows) else chart.rows
    if len(attributes) == 1:
        categories = tuple(label(labels) for labels in chart.row_labels)
        lines = tuple(
            SeriesLine(
                name=metric.name,
                values=tuple(number(_at(row, i)) for row in chart.rows),
                formatted=tuple(_text(_at(row, i)) for row in formatted),
            )
            for i, metric in enumerate(metrics)
        )
        return Series(chart_kind(chart.type), attributes[0].name, categories, lines)
    if len(attributes) == 2 and len(metrics) == 1:
        categories_seen: dict[str, None] = {}
        cells: dict[str, dict[str, tuple[float | None, str]]] = {}
        for labels, row, shown in zip(chart.row_labels, chart.rows, formatted, strict=False):
            category, name = label(labels[:1]), label(labels[1:])
            categories_seen.setdefault(category)
            cells.setdefault(name, {})[category] = (number(_at(row, 0)), _text(_at(shown, 0)))
        categories = tuple(categories_seen)
        lines = tuple(
            SeriesLine(
                name=name,
                values=tuple(points.get(c, (None, ""))[0] for c in categories),
                formatted=tuple(points.get(c, (None, ""))[1] for c in categories),
            )
            for name, points in cells.items()
        )
        return Series(chart_kind(chart.type), attributes[0].name, categories, lines)
    return None


def label(parts: tuple[JsonValue, ...] | list[JsonValue]) -> str:
    """Join attribute values into one label; a missing value shows as `(empty)`."""
    return LABEL_SEPARATOR.join(EMPTY_LABEL if p is None else str(p) for p in parts)


def number(value: JsonValue) -> float | None:
    """Return the value as a finite float; None for anything that is not a number, NaN or infinity."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        result = float(value)
    elif isinstance(value, str):
        try:
            result = float(value)
        except ValueError:
            return None
    else:
        return None
    return result if math.isfinite(result) else None


def _at(row: tuple[JsonValue, ...], index: int) -> JsonValue:
    return row[index] if index < len(row) else None


def _text(value: JsonValue) -> str:
    return "" if value is None else str(value)
