# (C) 2026 GoodData Corporation
import math

import pytest
from gooddata_a2a_client.answer import Chart, Column
from gooddata_a2a_client.series import SeriesLine, chart_kind, label, number, to_series

REGION = Column(name="Region", type="attribute")
MONTH = Column(name="Month", type="attribute")
REVENUE = Column(name="Revenue", type="metric")
ORDERS = Column(name="Orders", type="metric")


def test_one_attribute_and_several_metrics_make_a_series_per_metric() -> None:
    chart = Chart(
        id="c",
        type="column_chart",
        columns=(REGION, REVENUE, ORDERS),
        row_labels=(("East",), ("West",)),
        rows=((100, 3), (250.5, 7)),
        formatted_rows=(("$100", "3"), ("$250.50", "7")),
    )
    series = to_series(chart)
    assert series is not None
    assert (series.kind, series.x_title, series.categories) == ("column", "Region", ("East", "West"))
    assert series.lines == (
        SeriesLine(name="Revenue", values=(100.0, 250.5), formatted=("$100", "$250.50")),
        SeriesLine(name="Orders", values=(3.0, 7.0), formatted=("3", "7")),
    )


def test_two_attributes_and_one_metric_pivot_the_second_attribute_into_series() -> None:
    chart = Chart(
        id="c",
        type="line_chart",
        columns=(MONTH, REGION, REVENUE),
        row_labels=(("Jan", "East"), ("Jan", "West"), ("Feb", "East")),
        rows=((1,), (2,), (3,)),
    )
    series = to_series(chart)
    assert series is not None
    assert series.categories == ("Jan", "Feb")
    assert [(line.name, line.values) for line in series.lines] == [("East", (1.0, 3.0)), ("West", (2.0, None))]
    assert series.lines[1].formatted == ("2", "")


def test_missing_and_non_numeric_values_and_empty_labels() -> None:
    chart = Chart(
        id="c",
        type="bar_chart",
        columns=(REGION, REVENUE),
        row_labels=((None,), ("West",)),
        rows=(("n/a",), (None,)),
    )
    series = to_series(chart)
    assert series is not None
    assert series.categories == ("(empty)", "West")
    assert series.lines[0].values == (None, None)


@pytest.mark.parametrize(
    "chart",
    [
        Chart(id="no rows", columns=(REGION, REVENUE)),
        Chart(id="metrics only", columns=(REVENUE,), rows=((1,),), row_labels=((),)),
        Chart(id="attributes only", columns=(REGION,), rows=((),), row_labels=(("East",),)),
        Chart(
            id="three attributes",
            columns=(REGION, MONTH, Column(name="Y", type="attribute"), REVENUE),
            rows=((1,),),
            row_labels=(("a", "b", "c"),),
        ),
        Chart(id="two by two", columns=(REGION, MONTH, REVENUE, ORDERS), rows=((1, 2),), row_labels=(("a", "b"),)),
    ],
    ids=lambda c: c.id,
)
def test_shapes_that_form_no_series_are_tables(chart: Chart) -> None:
    assert to_series(chart) is None


def test_helpers() -> None:
    assert (chart_kind("donut_chart"), chart_kind(None), chart_kind("table")) == ("donut", "table", "table")
    assert label(("Jan", None, 2024)) == "Jan · (empty) · 2024"
    assert (number("1.5"), number(2), number(True), number(math.nan), number("x"), number([1])) == (
        1.5,
        2.0,
        None,
        None,
        None,
        None,
    )
