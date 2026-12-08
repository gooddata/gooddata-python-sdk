# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""Multipart capture (sse_client) and rendering (render)."""

import json

import pytest
from gooddata_eval.core.chat.chart_reading import ChartReading, ChartValue
from gooddata_eval.core.chat.render import (
    render_answer_text,
    render_search_results,
    render_visualization,
)
from gooddata_eval.core.chat.sse_client import _KNOWN_PART_TYPES, UNHANDLED_PART_TYPES, parse_sse_lines
from gooddata_eval.core.models import ChatResult, CreatedVisualization

_SEARCH_PART = {
    "type": "searchResults",
    "requestedObjectType": "metric",
    "keywords": ["key driver analysis"],
    "objects": [
        {"id": "total_net_revenue", "type": "metric", "title": "Total Net Revenue", "score": 0.9},
        {"id": "order_count", "type": "metric", "title": "Order Count", "description": "Orders placed"},
    ],
}


def _multipart_lines(*parts: dict) -> list[str]:
    return [
        "data: " + json.dumps({"item": {"role": "assistant", "content": {"type": "multipart", "parts": list(parts)}}}),
        "",
    ]


# --- capture ---------------------------------------------------------------------------


def test_search_results_part_is_captured_alongside_the_text_part():
    lines = _multipart_lines({"type": "text", "text": "Found **10 metrics**:"}, _SEARCH_PART)
    result = parse_sse_lines(lines)
    assert result.text_response == "Found **10 metrics**:"
    assert len(result.search_results) == 1
    assert result.search_results[0]["objects"][0]["title"] == "Total Net Revenue"


def test_a_turn_whose_only_part_is_non_text_still_carries_its_answer():
    result = parse_sse_lines(_multipart_lines(_SEARCH_PART))
    assert result.text_response is None
    assert render_answer_text(result) != ""
    assert "Total Net Revenue" in render_answer_text(result)


def test_an_unmodelled_part_type_is_kept_not_dropped():
    result = parse_sse_lines(_multipart_lines({"type": "kda", "kda": {"drivers": ["price"]}}))
    assert len(result.unhandled_parts) == 1
    assert result.unhandled_parts[0]["type"] == "kda"
    assert "kda" in render_answer_text(result)


def test_a_document_part_is_kept_verbatim_without_an_unknown_type_warning(caplog: pytest.LogCaptureFixture) -> None:
    part = {
        "type": "document",
        "document_ref": "document_1",
        "format": "aac-v1",
        "document": {
            "id": "sales_overview",
            "type": "document",
            "title": "Sales overview",
            "period": {"start": "2026-01-01", "end": "2026-06-30"},
            "pages": [
                {
                    "id": "page1",
                    "kind": "cover",
                    "format": "widescreen",
                    "layout": {
                        "column": [{"id": "coverTitle", "weight": 2, "heading": "{documentName}", "style": "h1"}]
                    },
                },
                {
                    "id": "page2",
                    "kind": "content",
                    "format": "widescreen",
                    "layout": {
                        "column": [
                            {"id": "pageTitle", "weight": 2, "heading": "Revenue", "style": "h1"},
                            {"id": "widget1", "weight": 9, "visualization": "revenue_trend", "date": "date"},
                        ]
                    },
                },
            ],
        },
        "page_count": 2,
        "base_document_id": None,
        "saved_document_id": None,
    }
    with caplog.at_level("WARNING", logger="gooddata_eval.core.chat.sse_client"):
        result = parse_sse_lines(_multipart_lines({"type": "text", "text": "I've put together a document."}, part))
    assert result.unhandled_parts == [part]
    assert "unknown multipart part type" not in caplog.text


def test_an_unresolved_visualization_part_is_not_treated_as_content():
    result = parse_sse_lines(_multipart_lines({"type": "visualization", "visualization": None}))
    assert result.unhandled_parts == []
    assert render_answer_text(result) == ""


def test_every_unhandled_part_type_lands_in_unhandled_parts():
    for ptype in sorted(UNHANDLED_PART_TYPES):
        result = parse_sse_lines(_multipart_lines({"type": ptype, ptype: {}}))
        assert [part["type"] for part in result.unhandled_parts] == [ptype], ptype


def test_alert_proposal_part_still_goes_to_its_own_field():
    result = parse_sse_lines(_multipart_lines({"type": "alertProposal", "alertProposal": {"cta": "Create"}}))
    assert result.alert_proposals == [{"cta": "Create"}]
    assert result.unhandled_parts == []


def test_known_part_types_matches_the_documented_gen_ai_union():
    gen_ai_message_part_union = {
        "text",
        "visualization",
        "dashboard",
        "dashboardPatch",
        "report",
        "document",
        "kda",
        "whatIf",
        "searchResults",
        "alertProposal",
        "clarifyingQuestions",
    }
    assert gen_ai_message_part_union == _KNOWN_PART_TYPES


# --- rendering -------------------------------------------------------------------------


def test_render_search_results_lists_the_objects_the_judge_must_grade():
    rendered = render_search_results(_SEARCH_PART)
    assert "Search results (2 metric):" in rendered
    assert "- Total Net Revenue (metric/total_net_revenue)" in rendered
    assert "- Order Count (metric/order_count): Orders placed" in rendered
    assert "0.9" not in rendered


def test_render_search_results_of_an_empty_panel_is_empty():
    assert render_search_results({"type": "searchResults", "objects": [], "keywords": []}) == ""


def test_render_answer_text_of_a_silent_turn_is_empty():
    assert render_answer_text(ChatResult()) == ""


def test_render_answer_text_joins_prose_and_parts():
    result = parse_sse_lines(_multipart_lines({"type": "text", "text": "Found 2:"}, _SEARCH_PART))
    rendered = render_answer_text(result)
    assert rendered.startswith("Found 2:")
    assert "Total Net Revenue" in rendered


def test_a_huge_unmodelled_part_is_truncated():
    result = parse_sse_lines(_multipart_lines({"type": "whatIf", "blob": "x" * 50_000}))
    rendered = render_answer_text(result)
    assert "(truncated)" in rendered
    assert len(rendered) < 3_000


def test_long_questionnaire_keeps_every_offered_option() -> None:
    questions: list[dict] = []
    for question_index in range(4):
        options = [
            {"text": "{dashboard/00000000-0000-4000-8000-" + f"{question_index * 6 + option_index:012d}" + "}"}
            for option_index in range(6)
        ]
        questions.append(
            {
                "text": (
                    f"Which dashboard should receive the alert for metric {question_index}, considering the department, "
                    "reporting period, audience, and the business context in my original request? "
                    "For example: choose the closest match."
                ),
                "control": {"type": "singleChoice", "options": options},
            }
        )
    result = parse_sse_lines(
        _multipart_lines(
            {"type": "text", "text": "Pick one for each metric."},
            {"type": "clarifyingQuestions", "questions": questions},
        )
    )

    rendered = render_answer_text(result)

    assert "Pick one for each metric." in rendered
    for question in questions:
        assert question["text"] in rendered
        for option in question["control"]["options"]:
            assert option["text"] in rendered


@pytest.mark.parametrize("ptype", ["dashboard", "dashboardPatch", "report", "kda", "whatIf", "clarifyingQuestions"])
def test_no_known_part_type_is_silently_dropped(ptype):
    result = parse_sse_lines(_multipart_lines({"type": ptype, "payload": {"a": 1}}))
    assert result.unhandled_parts, f"{ptype} was dropped"


# --- charts ------------------------------------------------------------------------------


def _chart(**overrides) -> CreatedVisualization:
    spec = {
        "id": "viz-1",
        "title": "Current Discount Rate",
        "type": "headline_chart",
        "query": {"fields": {"m0": {"using": "metric/discount_rate"}}},
        "metrics": ["m0"],
    }
    return CreatedVisualization.model_validate({**spec, **overrides})


def test_a_headline_renders_its_value_with_the_metric_format():
    reading = ChartReading(rows=[[ChartValue(title="Discount Rate", value=0.00912, format="#,##0.0%")]])
    assert render_visualization(_chart(), reading) == (
        '[Chart shown to the user: headline_chart "Current Discount Rate"; metrics: {metric/discount_rate}; '
        'filters: none; values: Discount Rate = 0.00912 (number format "#,##0.0%")]'
    )


def test_a_large_value_is_written_without_an_exponent():
    reading = ChartReading(rows=[[ChartValue(title="Revenue", value=18123456.789)]])
    assert "values: Revenue = 18123456.789]" in render_visualization(_chart(), reading)


def test_a_value_with_no_data_says_so():
    reading = ChartReading(rows=[[ChartValue(title="Discount Rate", value=None, format="#,##0.0%")]])
    assert 'Discount Rate = no data (number format "#,##0.0%")' in render_visualization(_chart(), reading)


def test_a_chart_that_could_not_be_executed_gives_the_reason():
    rendered = render_visualization(_chart(), ChartReading(error="execute: HTTP 400"))
    assert rendered.endswith("values: unavailable (execute: HTTP 400)]")


def test_a_chart_without_a_reading_lists_its_layout_and_filters_and_no_values():
    chart = _chart(
        type="bar_chart",
        title="Revenue by Store",
        query={
            "fields": {"m0": {"using": "fact/price", "aggregation": "SUM"}, "d0": {"using": "label/store.name"}},
            "filter_by": {"f0": {"type": "date_filter", "using": "dataset/date", "granularity": "YEAR", "from": -1}},
        },
        view_by=["d0"],
    )
    assert render_visualization(chart, None) == (
        '[Chart shown to the user: bar_chart "Revenue by Store"; metrics: SUM of {fact/price}; '
        'view by: {label/store.name}; filters: date_filter (using: {dataset/date}, granularity: "YEAR", from: -1)]'
    )


def test_a_filter_on_a_query_field_names_the_object_the_field_uses():
    chart = _chart(
        query={
            "fields": {"m0": {"using": "metric/revenue"}, "d0": {"using": "label/store.name"}},
            "filter_by": {"top": {"type": "ranking_filter", "using": "m0", "attribute": "d0", "top": 3}},
        }
    )
    assert "filters: ranking_filter (using: {metric/revenue}, attribute: {label/store.name}, top: 3)]" in (
        render_visualization(chart, None)
    )


def test_a_literal_filter_value_that_equals_a_field_alias_stays_a_literal():
    chart = _chart(
        query={
            "fields": {"m0": {"using": "metric/revenue"}, "d0": {"using": "label/store.name"}},
            "filter_by": {"f0": {"type": "attribute_filter", "using": "d0", "state": {"include": ["d0", "m0"]}}},
        }
    )
    assert 'attribute_filter (using: {label/store.name}, state: {include: ["d0", "m0"]})' in (
        render_visualization(chart, None)
    )


def test_an_empty_bucket_position_is_skipped_and_an_unknown_alias_is_marked():
    chart = _chart(
        type="bubble_chart", query={"fields": {"m1": {"using": "metric/revenue"}}}, metrics=[None, "m1", "gone"]
    )
    assert "metrics: {metric/revenue}, ?;" in render_visualization(chart, None)


def test_an_untitled_chart_is_named_as_such():
    assert render_visualization(_chart(title=None), None).startswith(
        '[Chart shown to the user: headline_chart "untitled";'
    )


def test_a_long_filter_list_is_cut_and_counts_the_rest():
    values = [f"value {i}" for i in range(100)]
    chart = _chart(
        query={
            "fields": {"m0": {"using": "metric/discount_rate"}},
            "filter_by": {
                "f0": {"type": "attribute_filter", "using": "label/store.name", "state": {"include": values}}
            },
        }
    )
    rendered = render_visualization(chart, None)
    assert '"value 9", … 90 more]}' in rendered
    assert '"value 10"' not in rendered


def test_a_derived_and_a_filtered_metric_say_what_they_compute():
    chart = _chart(
        query={
            "fields": {
                "m0": {"using": "metric/revenue", "type": "previous_period"},
                "m1": {
                    "using": "metric/revenue",
                    "filter_by": {
                        "f": {"type": "attribute_filter", "using": "label/region", "state": {"include": ["East"]}}
                    },
                },
            }
        },
        metrics=["m0", "m1"],
    )
    assert (
        "metrics: previous_period of {metric/revenue}, {metric/revenue} (filtered by attribute_filter "
        '(using: {label/region}, state: {include: ["East"]}))'
    ) in render_visualization(chart, None)


def test_a_bubble_and_a_sankey_list_their_size_and_ends():
    fields = {"m0": {"using": "metric/revenue"}, "a": {"using": "label/from"}, "b": {"using": "label/to"}}
    bubble = _chart(type="bubble_chart", query={"fields": fields}, size_by=["m0"])
    sankey = _chart(type="sankey_chart", query={"fields": fields}, **{"from": "a", "to": "b"})
    assert "size by: {metric/revenue}" in render_visualization(bubble, None)
    assert "from: {label/from}; to: {label/to}" in render_visualization(sankey, None)


def test_a_chart_longer_than_what_was_read_gives_only_its_row_count():
    reading = ChartReading(total_rows=57)
    assert render_visualization(_chart(type="bar_chart"), reading).endswith(
        "values: not listed (the chart has 57 rows)]"
    )


def test_a_chart_that_was_not_executed_says_why():
    reading = ChartReading(skipped="AI on data is off for this workspace")
    assert render_visualization(_chart(), reading).endswith("values: not read (AI on data is off for this workspace)]")


def test_every_row_of_a_chart_is_listed_with_each_number_format_once():
    def _row(store: str, revenue: float) -> list[ChartValue]:
        return [
            ChartValue(title="Store", value=store, is_attribute=True),
            ChartValue(title="Revenue", value=revenue, format="#,##0"),
        ]

    reading = ChartReading(rows=[_row("Boston", 2400000.0), _row("Austin", 1900000.0)], total_rows=2)
    assert render_visualization(_chart(type="bar_chart"), reading).endswith(
        "values (all 2 rows): row 1: Store = Boston, Revenue = 2400000 | "
        'row 2: Store = Austin, Revenue = 1900000; number formats: Revenue "#,##0"]'
    )


def test_two_formats_under_one_title_are_both_given_in_order():
    reading = ChartReading(
        rows=[
            [ChartValue(title="Value", value=1.5, format="#,##0.0")],
            [ChartValue(title="Value", value=0.5, format="#,##0%")],
        ]
    )
    assert 'number formats: Value "#,##0.0", Value "#,##0%"]' in render_visualization(_chart(), reading)


def test_an_empty_attribute_value_is_told_apart_from_a_metric_without_data():
    reading = ChartReading(
        rows=[[ChartValue(title="Store", value=None, is_attribute=True), ChartValue(title="Revenue", value=None)]]
    )
    assert "Store = (empty value); Revenue = no data]" in render_visualization(_chart(), reading)


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (0.00912, "0.00912"),
        (0.000001234567, "0.000001234567"),
        (-0.5, "-0.5"),
        (12.3456789, "12.3456789"),
        (3.0, "3"),
        (999.9999999, "999.9999999"),
        (1234.5678, "1234.5678"),
        (0.1 + 0.2, "0.3"),
        (1e20, "100000000000000000000"),
        (1000000000000001.0, "1000000000000001"),
        (1e23, "100000000000000000000000"),
        (2400000.0, "2400000"),
        (-7.0, "-7"),
        (float("nan"), "nan"),
        (float("inf"), "inf"),
    ],
)
def test_a_raw_number_keeps_its_precision_without_an_exponent(value: float, text: str):
    reading = ChartReading(rows=[[ChartValue(title="Rate", value=value)]])
    assert render_visualization(_chart(), reading).endswith(f"values: Rate = {text}]")


def test_a_chart_with_no_rows_says_it_has_no_data():
    assert render_visualization(_chart(), ChartReading(rows=[], total_rows=0)).endswith("values: no data]")


def test_values_the_agent_read_are_marked_as_such():
    reading = ChartReading(rows=[[ChartValue(title="Discount Rate", value="0.9%")]], total_rows=1, source="agent")
    assert render_visualization(_chart(), reading).endswith("values (as the agent read them): Discount Rate = 0.9%]")


def test_a_table_lists_its_rows_and_columns():
    chart = _chart(
        type="table",
        query={"fields": {"m0": {"using": "metric/revenue"}, "a0": {"using": "label/store.name"}, "a1": "label/year"}},
        metrics=["m0"],
        rows=["a0"],
        columns=["a1"],
    )
    assert "metrics: {metric/revenue}; rows: {label/store.name}; columns: {label/year}; filters" in (
        render_visualization(chart, None)
    )


def test_a_number_format_with_one_section_per_line_is_written_on_one_line():
    multi_line = "[>=1000000]$#,,.0 M;\n[>=1000]$#,.0 K;\n[>=0]$#,##0"
    reading = ChartReading(rows=[[ChartValue(title="Net Sales", value=5123456.0, format=multi_line)]])
    rendered = render_visualization(_chart(), reading)
    assert "\n" not in rendered
    assert 'Net Sales = 5123456 (number format "[>=1000000]$#,,.0 M; [>=1000]$#,.0 K; [>=0]$#,##0")' in rendered
