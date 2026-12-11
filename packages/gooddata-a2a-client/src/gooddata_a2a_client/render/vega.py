# (C) 2026 GoodData Corporation
"""A chart as a Vega-Lite v5 specification, for portals and notebooks.

The specification carries its data inline: raw values to draw, GoodData's formatted values in the
tooltips. Render it with vega-embed in a page or with Altair in a notebook; this module imports
neither. A chart kind Vega-Lite is not given here, or rows that form no series, comes back with
`fallback="table"` and no specification, so the caller shows the rows as a table instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

from gooddata_a2a_client.answer import Chart
from gooddata_a2a_client.series import Series, to_series

SCHEMA = "https://vega.github.io/schema/vega-lite/v5.json"
KINDS = frozenset({"bar", "column", "line", "area", "pie", "donut", "scatter"})

# Fixed field names: Vega-Lite reads dots and brackets in a field name as a path, and metric or
# attribute names may contain either.
_CATEGORY, _SERIES, _VALUE, _SHOWN = "category", "series", "value", "formatted"


@dataclass(frozen=True)
class VegaLiteSpec:
    """A chart as Vega-Lite.

    Attributes:
        chart_id: The id of the chart it was made from.
        spec: The Vega-Lite v5 specification; None when `fallback` is set.
        fallback: `table` when the chart cannot be drawn and its rows should be shown as a table.
    """

    chart_id: str
    spec: dict[str, JsonValue] | None
    fallback: Literal["table"] | None = None


def to_vega_lite(chart: Chart) -> VegaLiteSpec:
    """Return the chart as a Vega-Lite v5 specification, or a table fallback.

    Drawn: bar (horizontal), column, line, area, pie, donut, and scatter (the first two metrics,
    one point per category). Everything else, a chart without rows, and a scatter with fewer
    than two metrics fall back to a table.
    """
    series = to_series(chart)
    if series is None or series.kind not in KINDS:
        return VegaLiteSpec(chart_id=chart.id, spec=None, fallback="table")
    if series.kind == "scatter":
        body = _scatter(series)
    elif series.kind in ("pie", "donut"):
        body = _arc(series)
    else:
        body = _cartesian(series)
    if body is None:
        return VegaLiteSpec(chart_id=chart.id, spec=None, fallback="table")
    spec: dict[str, JsonValue] = {"$schema": SCHEMA}
    if chart.title:
        spec["title"] = chart.title
    spec.update(body)
    return VegaLiteSpec(chart_id=chart.id, spec=spec)


def _long(series: Series) -> list[JsonValue]:
    return [
        {_CATEGORY: category, _SERIES: line.name, _VALUE: value, _SHOWN: shown or str(value)}
        for line in series.lines
        for category, value, shown in zip(series.categories, line.values, line.formatted, strict=True)
        if value is not None
    ]


def _category(series: Series) -> dict[str, JsonValue]:
    # sort None keeps GoodData's row order, which is the order the agent chose
    return {"field": _CATEGORY, "type": "nominal", "title": series.x_title, "sort": None}


def _value(series: Series) -> dict[str, JsonValue]:
    title = series.lines[0].name if len(series.lines) == 1 else None
    return {"field": _VALUE, "type": "quantitative", "title": title}


def _tooltip(series: Series) -> list[JsonValue]:
    tips: list[JsonValue] = [{"field": _CATEGORY, "type": "nominal", "title": series.x_title}]
    if len(series.lines) > 1:
        tips.append({"field": _SERIES, "type": "nominal", "title": "Series"})
    value_title = series.lines[0].name if len(series.lines) == 1 else "Value"
    tips.append({"field": _SHOWN, "type": "nominal", "title": value_title})
    return tips


def _cartesian(series: Series) -> dict[str, JsonValue]:
    kind = series.kind
    mark: dict[str, JsonValue] = {"type": "bar" if kind in ("bar", "column") else kind}
    if kind == "line":
        mark["point"] = True
    category, value = _category(series), _value(series)
    encoding: dict[str, JsonValue] = {"y": category, "x": value} if kind == "bar" else {"x": category, "y": value}
    if len(series.lines) > 1:
        encoding["color"] = {"field": _SERIES, "type": "nominal", "title": None, "sort": None}
        if kind in ("bar", "column"):
            encoding["yOffset" if kind == "bar" else "xOffset"] = {"field": _SERIES, "sort": None}
    encoding["tooltip"] = _tooltip(series)
    return {"data": {"values": _long(series)}, "mark": mark, "encoding": encoding}


def _arc(series: Series) -> dict[str, JsonValue]:
    first = series.lines[0]
    only = Series(series.kind, series.x_title, series.categories, (first,))
    mark: dict[str, JsonValue] = {"type": "arc"}
    if series.kind == "donut":
        mark["innerRadius"] = 50
    encoding: dict[str, JsonValue] = {
        "theta": {"field": _VALUE, "type": "quantitative", "title": first.name},
        "color": {"field": _CATEGORY, "type": "nominal", "title": series.x_title, "sort": None},
        "tooltip": _tooltip(only),
    }
    return {"data": {"values": _long(only)}, "mark": mark, "encoding": encoding}


def _scatter(series: Series) -> dict[str, JsonValue] | None:
    if len(series.lines) < 2:
        return None
    x, y = series.lines[0], series.lines[1]
    values: list[JsonValue] = [
        {_CATEGORY: category, "x": xv, "y": yv, "x_formatted": xs or str(xv), "y_formatted": ys or str(yv)}
        for category, xv, yv, xs, ys in zip(
            series.categories, x.values, y.values, x.formatted, y.formatted, strict=True
        )
        if xv is not None and yv is not None
    ]
    encoding: dict[str, JsonValue] = {
        "x": {"field": "x", "type": "quantitative", "title": x.name},
        "y": {"field": "y", "type": "quantitative", "title": y.name},
        "tooltip": [
            {"field": _CATEGORY, "type": "nominal", "title": series.x_title},
            {"field": "x_formatted", "type": "nominal", "title": x.name},
            {"field": "y_formatted", "type": "nominal", "title": y.name},
        ],
    }
    return {"data": {"values": values}, "mark": {"type": "point"}, "encoding": encoding}
