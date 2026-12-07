# (C) 2026 GoodData Corporation
import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any, Literal

import pytest
from gooddata_a2a_client import Chart, Column
from gooddata_a2a_client._wire import TaskFolder, from_json
from gooddata_a2a_client.readers import read_task
from gooddata_a2a_client.render.vega import KINDS, SCHEMA, to_vega_lite
from gooddata_a2a_client.testing import load_stream, stream_names
from jsonschema import Draft7Validator

# The published v5 schema with its descriptions removed to keep the file small; validation is unchanged.
SCHEMA_FILE = Path(__file__).parent / "schemas" / "vega-lite-v5.json"


@cache
def validator() -> Draft7Validator:
    return Draft7Validator(json.loads(SCHEMA_FILE.read_text(encoding="utf-8")))


def assert_valid(spec: Mapping[str, Any]) -> None:
    errors = sorted(validator().iter_errors(spec), key=lambda e: list(e.absolute_path))
    assert not errors, [f"{list(e.absolute_path)}: {e.message}" for e in errors[:5]]


def chart(kind: str, *, metrics: int = 1, attributes: int = 1) -> Chart:
    columns = tuple(Column(name=f"A{i}", type="attribute") for i in range(attributes))
    columns += tuple(Column(name=f"M{i}.x", type="metric") for i in range(metrics))
    labels = tuple(tuple(f"v{r}-{a}" for a in range(attributes)) for r in range(4))
    rows = tuple(tuple(float(r * 10 + m) for m in range(metrics)) for r in range(4))
    return Chart(
        id=f"{kind}-chart",
        type=f"{kind}_chart",
        title=f"{kind} title",
        columns=columns,
        row_labels=labels,
        rows=rows,
        formatted_rows=tuple(tuple(f"${v}" for v in row) for row in rows),
        row_count=4,
    )


@pytest.mark.parametrize("protocol", ["1.0", "0.3"])
@pytest.mark.parametrize("name", stream_names())
def test_every_recorded_chart_is_valid_vega_lite_or_a_table(name: str, protocol: Literal["1.0", "0.3"]) -> None:
    folder = TaskFolder()
    for event in load_stream(name, protocol)[0].events:
        folder.apply(from_json(event))
    for recorded in read_task(folder.task).charts:
        rendered = to_vega_lite(recorded)
        if rendered.fallback is None:
            assert rendered.spec is not None
            assert_valid(rendered.spec)
        else:
            assert rendered.spec is None


@pytest.mark.parametrize("kind", sorted(KINDS))
@pytest.mark.parametrize("metrics", [1, 2, 3])
def test_every_kind_is_valid_vega_lite(kind: str, metrics: int) -> None:
    rendered = to_vega_lite(chart(kind, metrics=metrics))
    if kind == "scatter" and metrics < 2:
        assert rendered.fallback == "table"
        return
    assert rendered.fallback is None
    assert rendered.spec is not None
    assert rendered.spec["$schema"] == SCHEMA
    assert rendered.spec["title"] == f"{kind} title"
    assert_valid(rendered.spec)


@pytest.mark.parametrize("kind", ["bar", "column", "line", "area"])
def test_two_attributes_pivot_into_coloured_series(kind: str) -> None:
    spec = to_vega_lite(chart(kind, attributes=2)).spec
    assert spec is not None
    assert_valid(spec)
    encoding = spec["encoding"]
    assert isinstance(encoding, dict)
    assert encoding["color"] == {"field": "series", "type": "nominal", "title": None, "sort": None}


def test_bar_is_horizontal_and_column_vertical() -> None:
    bar, column = to_vega_lite(chart("bar")).spec, to_vega_lite(chart("column")).spec
    assert bar is not None and column is not None
    assert isinstance(bar["encoding"], dict) and isinstance(column["encoding"], dict)
    assert (
        bar["encoding"]["y"]
        == column["encoding"]["x"]
        == {
            "field": "category",
            "type": "nominal",
            "title": "A0",
            "sort": None,
        }
    )


def test_tooltips_show_goodData_formatting_and_missing_values_are_left_out() -> None:
    source = chart("column")
    source = source.model_copy(update={"rows": ((1.0,), (None,), ("n/a",), (4.0,))})
    spec = to_vega_lite(source).spec
    assert spec is not None
    data = spec["data"]
    assert isinstance(data, dict)
    assert data["values"] == [
        {"category": "v0-0", "series": "M0.x", "value": 1.0, "formatted": "$0.0"},
        {"category": "v3-0", "series": "M0.x", "value": 4.0, "formatted": "$30.0"},
    ]


def test_pie_draws_the_first_metric_only() -> None:
    spec = to_vega_lite(chart("pie", metrics=2)).spec
    assert spec is not None
    data = spec["data"]
    assert isinstance(data, dict) and isinstance(data["values"], list)
    assert {str(v["series"]) for v in data["values"] if isinstance(v, dict)} == {"M0.x"}


@pytest.mark.parametrize("kind", ["table", "headline", "treemap", None])
def test_kinds_vega_lite_is_not_given_fall_back_to_a_table(kind: str | None) -> None:
    source = chart("column").model_copy(update={"type": kind or ""})
    rendered = to_vega_lite(source)
    assert (rendered.chart_id, rendered.spec, rendered.fallback) == ("column-chart", None, "table")


def test_a_chart_without_rows_falls_back_to_a_table() -> None:
    assert to_vega_lite(chart("line").model_copy(update={"rows": ()})).fallback == "table"
