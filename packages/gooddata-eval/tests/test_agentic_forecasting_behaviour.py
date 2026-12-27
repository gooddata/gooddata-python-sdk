# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""The forecasting item's opt-in behaviour keys: any_of, filters, expect_forecast, forbid_date_datasets,
rubric and check_answer, and the answer reading behind check_answer."""

import copy
import json
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic._forecast_answer import answer_numbers, check_answer_grounded, forecast_values
from gooddata_eval.core.agentic.forecasting import (
    ForecastingAssertionError,
    _build_clarification_prompt,
    _evaluate_run,
    _extract_forecast_calls,
    _last_forecast_pair,
    _validate_expectation,
    evaluate_agentic_forecasting,
    run_agentic_forecasting,
)
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import ChatResult, ToolCallEvent

_MODULE = "gooddata_eval.core.agentic.forecasting"

# execute_forecast data of a probed monthly Total Sales forecast, trimmed to the last two actual
# months, the row the forecast line starts from (it repeats 2025-09) and the three forecast months.
_PROBED_DATA = {
    "attribute": ["2025-08", "2025-09", "2025-09", "2025-10", "2025-11", "2025-12"],
    "origin": [5601169.06, 5780850.87, None, None, None, None],
    "prediction": [None, None, 5780850.87, 5541967.5, 5544067.5, 5620828.5],
    "lower_bound": [None, None, 5780850.87, 5142128.0, 5138042.0, 5213563.5],
    "upper_bound": [None, None, 5780850.87, 5941807.0, 5950092.5, 6028093.5],
}
_PROBED_RESULT = {"success": True, "data": {**_PROBED_DATA, "points": [], "point_count": 52}, "error": None}
_PROBED_ANSWER = (
    "The forecast for {metric/total_sales} is **5,541,967.50** for October 2025, **5,544,067.50** for "
    "November 2025, and **5,620,828.50** for December 2025. Confidence intervals range from "
    "**5,138,042.00–5,950,092.50** in November to **5,213,563.50–6,028,093.50** in December."
)
# A probed Gross Profit Margin forecast: a ratio the answer writes as a percentage.
_RATIO_RESULT = {
    "success": True,
    "data": {
        "attribute": ["2025-09", "2025-09", "2025-10", "2025-11"],
        "origin": [0.4748076821619324, None, None, None],
        "prediction": [None, 0.4748076821619324, 0.4807426631450653, 0.47982531785964966],
        "lower_bound": [None, 0.4748076821619324, 0.46764591336250305, 0.4663093686103821],
        "upper_bound": [None, 0.4748076821619324, 0.49383941292762756, 0.49334123730659485],
    },
}


def _viz(*, period=3, view="label/date.month", filter_by=None, metric="metric/total_sales") -> dict:
    return {
        "type": "line_chart",
        "title": "Total Sales forecast",
        "query": {
            "fields": {"m": {"using": metric}, "d": {"using": view}},
            "filter_by": filter_by,
        },
        "metrics": ["m"],
        "view_by": ["d"],
        "config": {"forecast_enabled": True, "forecast_period": period},
    }


def _tc(name: str, args: dict | None = None, result: dict | None = None) -> ToolCallEvent:
    return ToolCallEvent(
        function_name=name,
        function_arguments=json.dumps(args or {}),
        result=json.dumps(result) if result is not None else None,
    )


def _create(viz: dict) -> ToolCallEvent:
    return _tc("create_adhoc_visualization", {"visualization": viz}, {"status": "success", "ref": "viz_1"})


def _execute(result: dict | None = None) -> ToolCallEvent:
    return _tc("execute_forecast", {"visualization_ref": "viz_1"}, result or _PROBED_RESULT)


def _chat(tool_calls, text="Here is the forecast.", ended=True) -> ChatResult:
    result = ChatResult.model_validate({"textResponse": text, "responseId": "resp-1"})
    result.stream_ended = ended
    result.turn_wall_clock_sec = 4.2
    result.tool_call_events = tool_calls
    return result


def _evaluate(expected: dict, events: list[ToolCallEvent], *, answer="", turn_completed=True, **kw):
    """Score the events the way a run does: the scored pair comes from the live extractor."""
    viz, execute = _extract_forecast_calls(events)
    return _evaluate_run(viz, execute, expected, turn_completed, events=events, answer=answer, **kw)


# ── reading the answer ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("5,541,967.50", 5541967.5),
        ("5 541 967,50", 5541967.5),
        ("5.541.967,50", 5541967.5),
        ("5.54M", 5.54e6),
        ("5.5 million", 5.5e6),
        ("5,5 mil.", 5.5e6),
        ("5,5 milionu", 5.5e6),
        ("5.54 mln", 5.54e6),
        ("about 2045 orders", 2045.0),
        ("rise to 2045 orders", 2045.0),
        ("Orders remain 2045.", 2045.0),
        ("about 5,540,000", 5540000.0),
        ("the margin is 48.1.", 48.1),
        ("48.1%", 48.1),
        ("193 orders", 193.0),
    ],
)
def test_an_answer_number_is_read_in_english_and_czech(text, value):
    assert value in [n.value for n in answer_numbers(f"Expect {text} next month.")]


@pytest.mark.parametrize(
    "text",
    [
        "in 2025",
        "October 2025",
        "Q4 2025",
        "v roce 2025",
        "from 2024 to 2025.",
        "for 2025 Q4",
        "in 2025 H1",
        "on 17. 10. 2025",
        "on 17.10.2025",
        "on 10/17/2025",
        "for the next 14 days",
        "na příštích 12 měsíců",
        "with a 95% confidence interval",
        "with 90 % CI",
        "at the 80 confidence level",
        "about 6,000,000",
        "from 2025-10 on",
        "on 2025-10-01",
        "for 3 months",
        "6M",
    ],
)
def test_dates_and_single_digits_are_not_values(text):
    assert answer_numbers(text) == []


def test_the_forecast_values_leave_out_the_row_the_line_starts_from():
    values = forecast_values(_PROBED_RESULT)
    assert values["predicted"] == [5541967.5, 5544067.5, 5620828.5]
    assert values["anchor"] == [5780850.87]
    assert 5142128.0 in values["bounds"]
    assert 5780850.87 not in values["bounds"]


def test_the_starting_point_on_the_actual_row_is_left_out_too():
    """The same point may sit on the last actual row instead of a row of its own."""
    data = {"origin": [10.0, 12.0, None], "prediction": [None, 12.0, 13.0]}
    assert forecast_values({"success": True, "data": data}) == {"predicted": [13.0], "bounds": [], "anchor": [12.0]}


@pytest.mark.parametrize(
    "answer",
    [
        "Sales will rise on October 17, 2025.",
        "Sales will rise on Oct 17th.",
        "Prodeje porostou 17. října 2025.",
        "In October 2025 sales will rise.",
    ],
)
def test_the_day_or_year_of_a_written_date_names_no_value(answer):
    data = {"origin": [16.0, None, None], "prediction": [None, 17.0, 2025.0]}
    assert check_answer_grounded({"success": True, "data": data}, answer)[0] is False


@pytest.mark.parametrize("stamp", ["2025-10-17T14:30:00Z", "2025-10-17 14:30", "2025-10-17T14:30:00.5+02:00"])
def test_a_timestamp_names_no_value(stamp):
    data = {"origin": [16.0, None, None], "prediction": [None, 14.0, 30.0]}
    assert check_answer_grounded({"success": True, "data": data}, f"Updated at {stamp}.")[0] is False


def test_a_rejected_chart_on_a_forbidden_dataset_is_not_a_switch():
    rejected = _tc(
        "create_adhoc_visualization",
        {"visualization": _viz(view="label/date.day")},
        {"status": "error", "message": "Invalid visualization"},
    )
    events = [rejected, _create(_viz(view="label/return_date.day")), _execute()]
    assert _evaluate({"forbid_date_datasets": ["date"]}, events).checks["forecast_date_dataset_allowed"] is True


@pytest.mark.parametrize("answer", ["October 5,541,967.50", "October 5.54M", "Říjen 5.541.967,50"])
def test_a_value_right_after_a_month_name_is_still_read(answer):
    assert check_answer_grounded(_PROBED_RESULT, f"Forecast: {answer}.")[0] is True


def test_a_small_count_is_still_a_value():
    data = {"origin": [16.0, None], "prediction": [None, 17.0]}
    assert check_answer_grounded({"success": True, "data": data}, "Expect 17 orders on October 1.")[0] is True


def test_a_number_too_large_for_a_float_is_skipped():
    data = {"origin": [1.0, None, None], "prediction": [None, 10**309, 55.0]}
    assert forecast_values({"success": True, "data": data})["predicted"] == [55.0]


def test_a_flat_forecast_keeps_its_predictions():
    """Every row of a flat series has an interval of no width; only the first one starts the line."""
    data = {"origin": [10.0, 10.0, None, None], "prediction": [None, None, 10.0, 10.0]}
    data |= {"lower_bound": data["prediction"], "upper_bound": data["prediction"]}
    result = {"success": True, "data": data}
    assert forecast_values(result)["predicted"] == [10.0]
    assert check_answer_grounded(result, "It stays at 10.0 per month.")[0] is True


def test_the_probed_answer_is_grounded():
    grounded, detail = check_answer_grounded(_PROBED_RESULT, _PROBED_ANSWER)
    assert grounded is True
    assert detail["named"] == ["5,541,967.50", "5,544,067.50", "5,620,828.50"]
    assert "5,138,042.00" in detail["bounds_named"]


@pytest.mark.parametrize(
    "answer",
    [
        "Forecast: about 5,540,000 in October.",
        "Forecast: about 5,500,000 a month.",
        "Forecast: 5.54M in October and 5.62M in December.",
        "Předpověď na říjen je 5 541 967,50.",
        "Expect about 5.5 million per month.",
    ],
)
def test_a_rounded_or_czech_predicted_value_is_grounded(answer):
    assert check_answer_grounded(_PROBED_RESULT, answer)[0] is True


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("Total Sales will be 5,601,169.06 in October.", "an actual value reported as the forecast"),
        ("Total Sales will be 5,780,850.87 in October.", "the starting point reported as the forecast"),
        ("Total Sales will be 6,250,000 in October.", "an invented value"),
        ("Total Sales will be 5,138,042.00 at worst.", "a bound alone"),
        ("Sales are expected to stay around 6M.", "one digit agrees with too many values"),
        ("Expect 5.55M in October.", "5,541,967.50 rounds to 5.54M"),
        ("Expect about 5,550,000 in October.", "5,541,967.50 rounds to 5,540,000"),
    ],
)
def test_an_answer_without_a_predicted_value_is_not_grounded(answer, why):
    assert check_answer_grounded(_PROBED_RESULT, answer)[0] is False, why


def test_the_starting_point_is_reported_beside_the_verdict():
    _, detail = check_answer_grounded(_PROBED_RESULT, "From 5,780,850.87 in September to 5,541,967.50 in October.")
    assert detail["anchor_named"] == ["5,780,850.87"]


def test_a_confidence_level_does_not_ground_a_ratio():
    """Probed by review: a ratio forecast of 0.951 and "95% confidence" named no value."""
    data = {"origin": [0.94, None], "prediction": [None, 0.951]}
    result = {"success": True, "data": data}
    assert check_answer_grounded(result, "Here is the forecast with a 95% confidence interval.")[0] is False
    assert check_answer_grounded(result, "The rate is forecast at 95.1% (95% confidence).")[0] is True


def test_a_ratio_is_grounded_by_its_percentage():
    answer = "Gross Profit Margin is forecast at **48.1%** for October 2025 and **48.0%** for November."
    assert check_answer_grounded(_RATIO_RESULT, answer)[0] is True


@pytest.mark.parametrize(
    "result",
    [
        None,
        {"success": False, "error": "rows insufficient"},
        "not an object",
        {"success": True, "data": "not an object"},
        {"success": True, "data": {"prediction": "x", "origin": None}},
        {"success": True, "data": {"prediction": [None, "5.5", True, float("nan")], "origin": [1.0]}},
    ],
)
def test_a_missing_or_malformed_forecast_is_not_grounded_and_does_not_crash(result):
    assert check_answer_grounded(result, _PROBED_ANSWER)[0] is False


# ── expectation validation ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"any_of": [{"forecast_period": 6}]}, "at least two"),
        ({"any_of": [{"forecast_period": 6}, "quarter"]}, "at least two"),
        ({"any_of": [{"forecast_period": 6}, {}]}, "at least two"),
        ({"any_of": [{"forecast_period": 6}, {"rubric": "x"}]}, r"any_of\[1\] has keys"),
        ({"any_of": [{"forecast_period": 6}, {"forecast_period": 0}]}, r"any_of\[1\]: forecast_period"),
        ({"any_of": [{"date_dataset": "date"}, {"forecast_period": 2}]}, r"any_of\[0\]: date_dataset"),
        (
            {"metric": "metric/x", "any_of": [{"metric": None}, {"forecast_period": 2}]},
            r"any_of\[0\] sets \['metric'\]",
        ),
        ({"filters": [{"type": ["attribute_filter"], "using": "label/c", "include": ["A"]}]}, "must be an object"),
        ({"filters": [{"type": "date_filter", "from": "2024-02-30"}]}, "YYYY-MM-DD"),
        ({"filters": []}, "non-empty list"),
        ({"filters": [{"type": "ranking_filter", "using": "metric/x"}]}, "must be an object of type"),
        ({"filters": [{"type": "attribute_filter", "using": "product_category", "include": ["A"]}]}, "label/"),
        ({"filters": [{"type": "attribute_filter", "using": "label/c", "include": ["A"], "exclude": ["B"]}]}, "one"),
        ({"filters": [{"type": "attribute_filter", "using": "label/c", "include": [1]}]}, "list of strings"),
        ({"filters": [{"type": "attribute_filter", "using": "label/c", "state": {"include": ["A"]}}]}, "unknown"),
        ({"filters": [{"type": "date_filter", "using": "dataset/date"}]}, "from, to or both"),
        ({"filters": [{"type": "date_filter", "from": "2024"}]}, "YYYY-MM-DD"),
        ({"filters": [{"type": "date_filter", "from": -2}]}, "YYYY-MM-DD"),
        ({"filters": [{"type": "date_filter", "using": "date", "from": "2024-01-01"}]}, "dataset/"),
        ({"expect_forecast": "no"}, 'expect_forecast must be true, false or "either"'),
        ({"expect_forecast": "Either", "rubric": "r"}, 'expect_forecast must be true, false or "either"'),
        ({"expect_forecast": "either"}, "needs a rubric"),
        (
            {"expect_forecast": "either", "rubric": "r", "first_turn": {"metric": "metric/x"}, "turns": ["More."]},
            "single question",
        ),
        ({"check_answer": 1}, "check_answer must be true or false"),
        ({"expect_forecast": False, "metric": "metric/x", "rubric": "r"}, r"cannot pin \['metric'\]"),
        ({"expect_forecast": False, "check_answer": True, "rubric": "r"}, "cannot pin"),
        ({"expect_forecast": False, "filters": [{"type": "date_filter", "from": "2024-01-01"}]}, "cannot pin"),
        ({"expect_forecast": False}, "needs a rubric"),
        ({"forbid_date_datasets": "label/date.day"}, "dataset id"),
        ({"forbid_date_datasets": []}, "non-empty"),
        ({"rubric": "  "}, "rubric must be a non-empty string"),
        ({"Check_Answer": True}, "unknown keys"),
    ],
)
def test_a_malformed_behaviour_key_fails_before_any_request(expected, message):
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


def test_the_behaviour_keys_of_a_valid_item_pass_validation():
    _validate_expectation(
        {
            "metric": "metric/net_sales",
            "any_of": [
                {"forecast_period": 6, "granularity": "month"},
                {"forecast_period": 2, "granularity": "quarter"},
            ],
            "filters": [
                {"type": "attribute_filter", "using": "label/product_category", "include": ["Clothing"]},
                {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01"},
            ],
            "forbid_date_datasets": ["order_date"],
            "rubric": "States the forecast trend.",
            "check_answer": True,
        }
    )
    _validate_expectation({"expect_forecast": False, "rubric": "Explains why.", "forbid_date_datasets": "date"})
    # check_answer: false pins nothing, so it may stay on an item that expects no forecast.
    _validate_expectation({"expect_forecast": False, "rubric": "Explains why.", "check_answer": False})
    # Under "either" the content keys check the forecast when one is shown.
    _validate_expectation(_EITHER_BY_COUNTRY)


# ── any_of ──────────────────────────────────────────────────────────────────

_HALF_YEAR = {
    "metric": "metric/total_sales",
    "any_of": [{"forecast_period": 6, "granularity": "month"}, {"forecast_period": 2, "granularity": "quarter"}],
}


def test_a_run_that_matches_the_second_option_passes_with_its_checks():
    ev = _evaluate(_HALF_YEAR, [_create(_viz(period=2, view="label/date.quarter")), _execute()])
    assert ev.strict_pass is True
    assert ev.option_index == 1
    assert ev.checks["forecast_period_correct"] is True
    assert ev.checks["forecast_granularity_correct"] is True


def test_a_run_that_mixes_two_options_fails():
    """Six quarters is neither half-year reading."""
    ev = _evaluate(_HALF_YEAR, [_create(_viz(period=6, view="label/date.quarter")), _execute()])
    assert ev.strict_pass is False
    assert ev.option_index == 0  # 6 matches option 0's period, more than option 1 matches


def test_the_simulated_user_answers_from_the_first_option():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_chat([], text="Monthly or quarterly?"), _chat([_create(_viz()), _execute()])]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="monthly") as reply,
    ):
        run_agentic_forecasting("http://h", "tok", "ws1", "Forecast for half a year", _HALF_YEAR)
    hint_source = reply.call_args.args[1]
    assert hint_source == {"metric": "metric/total_sales", "forecast_period": 6, "granularity": "month"}
    assert "6 periods" in _build_clarification_prompt("Monthly or quarterly?", hint_source)


# ── filters ─────────────────────────────────────────────────────────────────

_CLOTHING = {"type": "attribute_filter", "using": "label/product_category", "include": ["Clothing"]}
_FROM_2024 = {"type": "date_filter", "from": "2024-01-01"}


def _filtered(*filters, filter_by=None):
    expected = {"metric": "metric/total_sales", "filters": list(filters)}
    viz = _viz(filter_by=filter_by)
    return _evaluate(expected, [_create(viz), _execute()])


def test_the_filters_the_chart_carries_pass_whatever_else_it_filters():
    ev = _filtered(
        _CLOTHING,
        _FROM_2024,
        filter_by={
            "category": {
                "type": "attribute_filter",
                "using": "attribute/product_category",
                "state": {"include": ["Clothing"]},
            },
            "range": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01", "to": "2025-09-30"},
            "region": {"type": "attribute_filter", "using": "label/region", "state": {"exclude": ["North"]}},
        },
    )
    assert ev.checks["forecast_filters_correct"] is True


@pytest.mark.parametrize(
    "filter_by",
    [
        None,
        {},
        {"c": {"type": "attribute_filter", "using": "label/product_category", "state": {"exclude": ["Clothing"]}}},
        {
            "c": {
                "type": "attribute_filter",
                "using": "label/product_category",
                "state": {"include": ["Clothing", "Home"]},
            }
        },
        {"c": {"type": "attribute_filter", "using": "label/product_brand", "state": {"include": ["Clothing"]}}},
        {"c": {"type": "attribute_filter", "using": "label/product_category", "state": "Clothing"}},
        {"c": {"type": "attribute_filter", "using": "label/product_category"}},
        {"c": {"type": "attribute_filter", "state": {"include": ["Clothing"]}}},
        {"c": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": "Clothing"}}},
        {"c": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": 5}}},
        {"c": "Clothing"},
    ],
)
def test_a_chart_without_the_attribute_filter_fails_without_crashing(filter_by):
    assert _filtered(_CLOTHING, filter_by=filter_by).checks["forecast_filters_correct"] is False


def test_an_expected_exclude_filter_is_matched_as_exclude():
    expected = {"type": "attribute_filter", "using": "label/product_category", "exclude": ["Clothing"]}
    exclude = {"c": {"type": "attribute_filter", "using": "label/product_category", "state": {"exclude": ["Clothing"]}}}
    include = {"c": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": ["Clothing"]}}}
    assert _filtered(expected, filter_by=exclude).checks["forecast_filters_correct"] is True
    assert _filtered(expected, filter_by=include).checks["forecast_filters_correct"] is False


def test_every_expected_filter_must_be_on_the_chart():
    filter_by = {
        "c": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": ["Clothing"]}}
    }
    assert _filtered(_CLOTHING, _FROM_2024, filter_by=filter_by).checks["forecast_filters_correct"] is False


def test_the_values_of_an_attribute_filter_may_come_in_any_order():
    expected = {**_CLOTHING, "include": ["Home", "Clothing"]}
    state = {"include": ["Clothing", "Home"]}
    filter_by = [{"type": "attribute_filter", "using": "label/product_category", "state": state}]
    assert _filtered(expected, filter_by=filter_by).checks["forecast_filters_correct"] is True


@pytest.mark.parametrize(
    ("filter_by", "met"),
    [
        ({"d": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01", "to": "2025-09-30"}}, True),
        ({"d": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01T00:00", "to": "2025-09-30"}}, True),
        ({"d": {"type": "date_filter", "using": "dataset/date", "from": "2023-01-01", "to": "2025-09-30"}}, False),
        # From 2024 on, written relative to today: a different range once the year turns.
        ({"d": {"type": "date_filter", "using": "dataset/date", "granularity": "YEAR", "from": -2, "to": 0}}, False),
    ],
)
def test_an_absolute_date_filter_is_matched_on_the_bounds_it_states(filter_by, met):
    assert _filtered(_FROM_2024, filter_by=filter_by).checks["forecast_filters_correct"] is met


@pytest.mark.parametrize(
    ("bound", "met"),
    [("2024-01-01 00:00:00", True), ("2024-01-01oops", False), ("2024-1-1", False), (20240101, False)],
)
def test_a_date_bound_must_be_that_day(bound, met):
    filter_by = {"d": {"type": "date_filter", "using": "dataset/date", "from": bound, "to": "2025-09-30"}}
    assert _filtered(_FROM_2024, filter_by=filter_by).checks["forecast_filters_correct"] is met


def test_a_null_dataset_states_no_dataset():
    expected = {**_FROM_2024, "using": None}
    filter_by = {"d": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01", "to": "2025-09-30"}}
    assert _filtered(expected, filter_by=filter_by).checks["forecast_filters_correct"] is True


def test_a_date_filter_on_another_dataset_fails_when_the_dataset_is_stated():
    expected = {**_FROM_2024, "using": "dataset/order_date"}
    filter_by = {"d": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01", "to": "2025-09-30"}}
    assert _filtered(expected, filter_by=filter_by).checks["forecast_filters_correct"] is False


def test_no_chart_fails_the_filters():
    ev = _evaluate({"filters": [_CLOTHING]}, [])
    assert ev.checks["forecast_filters_correct"] is False


# ── expect_forecast: false ──────────────────────────────────────────────────

_NO_FORECAST = {"expect_forecast": False, "rubric": "Explains that ten years is longer than the history allows."}
_PASS = JudgeVerdict(passed=True, reasoning="explains")


def _refusal(events, **kw):
    with patch(f"{_MODULE}.score_run", return_value=_PASS):
        return _evaluate(_NO_FORECAST, events, judge=MagicMock(), **kw)


def test_an_answer_without_a_forecast_passes_on_completion_not_run_and_the_rubric():
    ev = _refusal([], answer="Ten years is longer than the history allows.")
    assert ev.checks == {"forecast_turn_completed": True, "forecast_not_run": True, "forecast_rubric": True}
    assert ev.strict_pass is True


def test_a_forecast_that_ran_fails():
    assert _refusal([_create(_viz()), _execute()]).checks["forecast_not_run"] is False


def test_a_forecast_the_tool_refused_is_not_a_forecast():
    events = [_create(_viz(period=10)), _execute({"success": False, "error": "horizon too long"})]
    assert _refusal(events).checks["forecast_not_run"] is True


def test_a_forecast_chart_shown_without_execute_is_a_forecast():
    """The user sees a chart with the forecast enabled as a forecast, executed or not."""
    ev = _refusal([_create(_viz(period=10))])
    assert ev.checks["forecast_not_run"] is False
    assert ev.behaviour_detail["forecast_not_run"]["forecast_chart_unexecuted"] is True


def _ref_create(viz: dict, ref: str) -> ToolCallEvent:
    return _tc("create_adhoc_visualization", {"visualization": viz}, {"status": "success", "ref": ref})


def _ref_execute(ref: str, result: dict) -> ToolCallEvent:
    return _tc("execute_forecast", {"visualization_ref": ref}, result)


_REFUSED = {"success": False, "error": "horizon too long"}


def test_an_earlier_forecast_chart_shown_without_execute_still_counts():
    events = [
        _ref_create(_viz(period=10), "viz_1"),
        _ref_create(_viz(period=5), "viz_2"),
        _ref_execute("viz_2", _REFUSED),
    ]
    assert _refusal(events).checks["forecast_not_run"] is False


def test_two_forecast_charts_built_first_and_both_refused_show_no_forecast():
    """The agent may build every chart before it runs any; each refusal settles the chart it names."""
    events = [
        _ref_create(_viz(period=10), "viz_1"),
        _ref_create(_viz(period=12), "viz_2"),
        _ref_execute("viz_1", _REFUSED),
        _ref_execute("viz_2", _REFUSED),
    ]
    assert _refusal(events).checks["forecast_not_run"] is True
    assert _either(events).behaviour_detail["forecast_either"] == {"forecast_shown": False}


def test_a_forecast_chart_split_by_an_attribute_is_not_a_forecast():
    """Probed: the agent builds Net Sales by quarter and country with the forecast enabled, runs
    nothing, and explains that a forecast covers one series. The UI draws no forecast on it."""
    viz = _viz(period=1, view="label/date.quarter")
    viz["query"]["fields"]["c"] = {"using": "label/customer_country"}
    viz["view_by"] = ["d", "c"]
    ev = _refusal([_create(viz)])
    assert ev.checks["forecast_not_run"] is True


def test_a_forecast_chart_of_two_measures_is_not_a_forecast():
    viz = _viz()
    viz["query"]["fields"]["m2"] = {"using": "metric/net_sales"}
    viz["metrics"] = ["m", "m2"]
    assert _refusal([_create(viz)]).checks["forecast_not_run"] is True


def test_a_forecast_chart_the_tool_rejected_is_not_a_forecast():
    rejected = _tc(
        "create_adhoc_visualization",
        {"visualization": _viz(period=10)},
        {"status": "error", "message": "Invalid visualization"},
    )
    assert _refusal([rejected]).checks["forecast_not_run"] is True


def test_a_chart_without_the_forecast_is_not_a_forecast():
    viz = _viz()
    viz["config"] = {"forecast_enabled": None}
    assert _refusal([_create(viz)]).checks["forecast_not_run"] is True


def test_a_scored_pair_passed_without_events_still_counts():
    """A rescoring tool may pass the scored pair alone."""
    with patch(f"{_MODULE}.score_run", return_value=_PASS):
        ev = _evaluate_run(None, _PROBED_RESULT, _NO_FORECAST, True, judge=MagicMock())
    assert ev.checks["forecast_not_run"] is False


def test_a_scored_chart_passed_without_events_or_execute_counts_as_shown():
    with patch(f"{_MODULE}.score_run", return_value=_PASS):
        ev = _evaluate_run(_viz(period=10), None, _NO_FORECAST, True, judge=MagicMock())
    assert ev.checks["forecast_not_run"] is False


def test_a_run_whose_chat_failed_proves_no_refusal():
    assert _refusal([], turn_completed=False).checks["forecast_not_run"] is False


def test_the_run_ends_at_the_first_answer():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([], text="Ten years is longer than the history; would 3 years work?")
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response") as reply,
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=_PASS),
    ):
        summary = run_agentic_forecasting("http://h", "tok", "ws1", "Forecast Net Sales for 10 years", _NO_FORECAST)
    assert client.send_message.call_count == 1
    reply.assert_not_called()
    assert summary.pass_at_k is True
    # The refusal turn is the goal turn: its time is the item's latency when the trace is not found.
    assert summary.best.turn_wall_clock_sec == 4.2


# ── expect_forecast: "either" ───────────────────────────────────────────────

_EITHER_BY_COUNTRY = {
    "expect_forecast": "either",
    "metric": "metric/net_sales",
    "forecast_period": 1,
    "granularity": "quarter",
    "rubric": "Either one labelled forecast per country, or one series and the reason.",
}


def _either(events, expected=None, **kw):
    with patch(f"{_MODULE}.score_run", return_value=_PASS):
        return _evaluate(expected or _EITHER_BY_COUNTRY, events, judge=MagicMock(), **kw)


def _country_chart(country: str) -> dict:
    filter_by = {"c": {"type": "attribute_filter", "using": "label/customer_country", "state": {"include": [country]}}}
    return _viz(period=1, view="label/date.quarter", metric="metric/net_sales", filter_by=filter_by)


def test_either_scores_an_answer_without_a_forecast_as_expect_forecast_false():
    ev = _either([], answer="A forecast covers one series. Shall I forecast the total?")
    assert ev.checks == {"forecast_turn_completed": True, "forecast_not_run": True, "forecast_rubric": True}
    assert ev.behaviour_detail["forecast_either"] == {"forecast_shown": False}


def test_either_scores_one_forecast_per_country_as_a_forecast():
    """Nightly 2026-12-09: one Net Sales chart per country, each filtered to it and forecast."""
    events = [
        _create(_country_chart("Canada")),
        _execute(),
        _create(_country_chart("United States")),
        _execute(),
    ]
    ev = _either(events)
    assert ev.strict_pass is True
    assert "forecast_not_run" not in ev.checks
    assert ev.checks["forecast_metric_correct"] is True
    assert ev.checks["forecast_granularity_correct"] is True
    assert ev.behaviour_detail["forecast_either"] == {"forecast_shown": True}


def test_either_fails_a_forecast_of_another_metric():
    events = [_create(_viz(period=1, view="label/date.quarter", metric="metric/total_sales")), _execute()]
    ev = _either(events)
    assert ev.checks["forecast_metric_correct"] is False
    assert ev.strict_pass is False


def test_either_fails_a_forecast_chart_shown_without_execute():
    ev = _either([_create(_country_chart("Canada"))])
    assert ev.behaviour_detail["forecast_either"] == {"forecast_shown": True}
    assert ev.checks["forecast_executed"] is False


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(
            [
                _ref_create(_country_chart("Canada"), "viz_1"),
                _ref_execute("viz_1", _PROBED_RESULT),
                _ref_create(_viz(period=1, view="label/date.quarter", metric="metric/total_sales"), "viz_2"),
            ],
            id="run-then-another-metric",
        ),
        pytest.param(
            [
                _ref_create(_country_chart("Canada"), "viz_1"),
                _ref_execute("viz_1", _PROBED_RESULT),
                _ref_create(_viz(period=4, view="label/date.quarter", metric="metric/net_sales"), "viz_2"),
            ],
            id="run-then-another-period",
        ),
        pytest.param(
            [
                _ref_create(_country_chart("Canada"), "viz_1"),
                _ref_create(_country_chart("United States"), "viz_2"),
                _ref_execute("viz_1", _PROBED_RESULT),
            ],
            id="both-built-first-one-run",
        ),
    ],
)
def test_either_fails_a_forecast_chart_shown_next_to_one_that_ran(events):
    """PR review 2026-12-22: a forecast that ran must not hide a forecast chart on screen that never ran."""
    ev = _either(events)
    assert ev.checks["forecast_executed"] is False
    assert ev.strict_pass is False


def test_either_takes_a_forecast_the_tool_refused_as_no_forecast():
    events = [_create(_country_chart("Canada")), _execute({"success": False, "error": "Input dataframe is empty."})]
    ev = _either(events)
    assert ev.checks == {"forecast_turn_completed": True, "forecast_not_run": True, "forecast_rubric": True}


def test_either_checks_filters_and_the_answer_only_on_a_forecast():
    expected = {
        **_EITHER_BY_COUNTRY,
        "filters": [{"type": "attribute_filter", "using": "label/customer_country", "include": ["Canada"]}],
        "check_answer": True,
    }
    ev = _either([], expected=expected, answer="A forecast covers one series.")
    assert ev.strict_pass is True
    assert not {"filters", "check_answer"} & set(ev.asserted)
    shown = _either([_create(_country_chart("Canada")), _execute()], expected=expected, answer=_PROBED_ANSWER)
    assert {"filters", "check_answer"} <= set(shown.asserted)
    assert shown.checks["forecast_filters_correct"] is True


def test_either_scores_the_forecast_not_a_plain_chart_drawn_after_it():
    plain = _viz(period=1, view="label/date.quarter", metric="metric/net_sales")
    plain["config"] = {}
    ev = _either([_create(_country_chart("Canada")), _execute(), _create(plain)])
    assert ev.strict_pass is True
    assert ev.checks["forecast_period_correct"] is True


def test_either_scores_the_forecast_after_a_chart_the_tool_rejected():
    """Nightly 2026-12-15: a chart split by country is rejected, then the overall forecast runs."""
    split = _viz(period=1, view="label/date.quarter", metric="metric/net_sales")
    split["query"]["fields"]["c"] = {"using": "label/customer_country"}
    rejected = _tc("create_adhoc_visualization", {"visualization": split}, {"status": "error", "message": "2 view_by"})
    overall = _viz(period=1, view="label/date.quarter", metric="metric/net_sales")
    ev = _either([rejected, _create(overall), _execute()])
    assert ev.strict_pass is True


def test_either_scores_the_forecast_that_ran_not_a_later_one_that_failed():
    later = _country_chart("United States")
    later["config"]["forecast_period"] = 2
    events = [
        _create(_country_chart("Canada")),
        _execute(),
        _create(later),
        _execute({"success": False, "error": "Input dataframe is empty."}),
    ]
    ev = _either(events)
    assert ev.checks["forecast_success"] is True
    assert ev.checks["forecast_period_correct"] is True


def test_either_pairs_each_forecast_with_the_chart_its_ref_names():
    """Nightly 2026-12-09: the agent built the Canada and United States charts, then ran each by its ref."""

    def created(country: str, ref: str) -> ToolCallEvent:
        return _tc(
            "create_adhoc_visualization", {"visualization": _country_chart(country)}, {"status": "success", "ref": ref}
        )

    def ran(ref: str, result: dict) -> ToolCallEvent:
        return _tc("execute_forecast", {"visualization_ref": ref}, result)

    canada_only = [created("Canada", "viz_1"), created("United States", "viz_2"), ran("viz_1", _PROBED_RESULT)]
    assert _last_forecast_pair(canada_only) == (_country_chart("Canada"), _PROBED_RESULT)
    failed = {"success": False, "error": "Input dataframe is empty."}
    both = [*canada_only, ran("viz_2", failed)]
    ev = _either(both)
    assert ev.strict_pass is True
    assert _last_forecast_pair(both) == (_country_chart("Canada"), _PROBED_RESULT)


def test_a_forecast_run_on_a_chart_without_one_keeps_the_forecast_pair():
    """A run whose ref names a chart that draws no forecast, or no chart at all, pairs with nothing."""
    plain = _viz(period=1, view="label/date.quarter", metric="metric/net_sales")
    plain["config"] = {}
    events = [
        _ref_create(_country_chart("Canada"), "viz_1"),
        _ref_execute("viz_1", _PROBED_RESULT),
        _ref_create(plain, "viz_2"),
        _ref_execute("viz_2", {"success": False, "error": "forecast is not enabled"}),
        _ref_execute("viz_9", {"success": False, "error": "unknown ref"}),
    ]
    assert _last_forecast_pair(events) == (_country_chart("Canada"), _PROBED_RESULT)


@pytest.mark.parametrize(
    ("events", "fact"),
    [
        ([], "computed no forecast"),
        ([_create(_country_chart("Canada")), _execute()], "computed the forecast that was shown"),
        ([_create(_country_chart("Canada"))], "computed no forecast"),
        (
            [
                _ref_create(_country_chart("Canada"), "viz_1"),
                _ref_execute("viz_1", _PROBED_RESULT),
                _ref_create(_country_chart("United States"), "viz_2"),
            ],
            "a forecast chart was shown that the forecast tool did not compute",
        ),
    ],
)
def test_either_tells_the_judge_whether_a_forecast_was_computed(events, fact):
    """A reply stating forecast values with no forecast run reads like a forecast to a judge of words alone."""
    with patch(f"{_MODULE}.score_run", return_value=_PASS) as score:
        _evaluate(_EITHER_BY_COUNTRY, events, judge=MagicMock(), answer="Canada 1.2M, United States 3.4M.")
    rubric = score.call_args.kwargs["expected_output"]
    assert rubric.startswith(_EITHER_BY_COUNTRY["rubric"])
    assert fact in rubric


def test_either_without_a_forecast_reports_no_content_check():
    expected = {
        "expect_forecast": "either",
        "metric": "metric/net_sales",
        "any_of": [{"forecast_period": 1, "granularity": "quarter"}, {"forecast_period": 3, "granularity": "month"}],
        "rubric": "r",
    }
    ev = _either([], expected=expected)
    assert ev.asserted == ["expect_forecast", "rubric"]
    assert ev.option_index is None


def test_a_false_item_does_not_tell_the_judge_about_the_run():
    with patch(f"{_MODULE}.score_run", return_value=_PASS) as score:
        _evaluate(_NO_FORECAST, [], judge=MagicMock())
    assert score.call_args.kwargs["expected_output"] == _NO_FORECAST["rubric"]


def test_either_fails_a_run_whose_chat_failed():
    assert _either([], turn_completed=False).strict_pass is False


def test_either_ends_at_the_first_answer():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([], text="A forecast covers one series. Which country?")
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response") as reply,
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=_PASS),
    ):
        summary = run_agentic_forecasting(
            "http://h", "tok", "ws1", "Forecast Net Sales by country for the next quarter.", _EITHER_BY_COUNTRY
        )
    assert client.send_message.call_count == 1
    reply.assert_not_called()
    assert summary.pass_at_k is True


# ── forbid_date_datasets ────────────────────────────────────────────────────


def test_a_chart_on_a_forbidden_date_dataset_fails_even_before_the_scored_chart():
    expected = {"forbid_date_datasets": ["date"]}
    events = [_create(_viz(view="label/date.day")), _create(_viz(view="label/return_date.day")), _execute()]
    ev = _evaluate(expected, events)
    assert ev.checks["forecast_date_dataset_allowed"] is False
    assert ev.behaviour_detail["forecast_date_dataset_allowed"] == {"forbidden_used": ["date"]}


def test_a_run_whose_only_chart_was_rejected_trends_by_nothing():
    rejected = _tc(
        "create_adhoc_visualization",
        {"visualization": _viz(view="label/date.day")},
        {"status": "error", "message": "Invalid visualization"},
    )
    assert _evaluate({"forbid_date_datasets": ["date"]}, [rejected]).checks["forecast_date_dataset_allowed"] is True


def test_charts_on_allowed_date_datasets_pass():
    expected = {"forbid_date_datasets": "date"}
    ev = _evaluate(expected, [_create(_viz(view="label/return_date.day")), _execute()])
    assert ev.checks["forecast_date_dataset_allowed"] is True


# ── check_answer ────────────────────────────────────────────────────────────


def test_check_answer_reads_the_answer_of_the_forecast_turn():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [
        _chat([], text="Total Sales or Net Sales? Net Sales was 5,541,967.50 last year."),
        _chat([_create(_viz()), _execute()], text="Total Sales will be 6,250,000 in October."),
    ]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="Total Sales"),
    ):
        summary = run_agentic_forecasting(
            "http://h", "tok", "ws1", "Forecast sales", {"metric": "metric/total_sales", "check_answer": True}
        )
    assert summary.best.evaluation.checks["forecast_answer_grounded"] is False


def test_an_answer_of_an_earlier_turn_does_not_ground_a_forecast_whose_chat_failed():
    error = RuntimeError("stream broke")
    error.partial_result = _chat([_create(_viz()), _execute()], text="", ended=False)  # ty: ignore[unresolved-attribute]
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_chat([], text="Total Sales was 5,541,967.50 before. Which one?"), error]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="Total Sales"),
    ):
        summary = run_agentic_forecasting(
            "http://h", "tok", "ws1", "Forecast sales", {"metric": "metric/total_sales", "check_answer": True}
        )
    assert summary.best.evaluation.checks["forecast_answer_grounded"] is False


# ── rubric ──────────────────────────────────────────────────────────────────


def _rubric_run(verdict: JudgeVerdict, events=None, text="Sales are expected to rise to 5.62M."):
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(events if events is not None else [_create(_viz()), _execute()], text=text)
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge") as judge_cls,
        patch(f"{_MODULE}.score_run", return_value=verdict) as score,
    ):
        summary = run_agentic_forecasting(
            "http://h", "tok", "ws1", "Forecast Total Sales and explain the trend", {"rubric": "Says the trend is up."}
        )
    return summary, judge_cls, score


def test_the_judge_grades_the_conversation_against_the_rubric():
    summary, judge_cls, score = _rubric_run(JudgeVerdict(passed=True, reasoning="says rise"))
    judge_cls.assert_called_once()
    kwargs = score.call_args.kwargs
    assert kwargs["expected_output"] == "Says the trend is up."
    assert kwargs["actual_output"] == (
        "User: Forecast Total Sales and explain the trend\n\nAssistant: Sales are expected to rise to 5.62M."
    )
    ev = summary.best.evaluation
    assert ev.checks["forecast_rubric"] is True
    assert ev.behaviour_detail["forecast_rubric"] == {"reasoning": "says rise"}


@pytest.mark.parametrize(("env", "model"), [(None, "gpt-5.2"), ("", "gpt-5.2"), ("gpt-4o", "gpt-4o")])
def test_the_rubric_judge_is_gpt_5_2_unless_the_judge_model_is_set(monkeypatch, env, model):
    if env is None:
        monkeypatch.delenv("GD_EVAL_JUDGE_MODEL", raising=False)
    else:
        monkeypatch.setenv("GD_EVAL_JUDGE_MODEL", env)
    _, judge_cls, _ = _rubric_run(JudgeVerdict(passed=True, reasoning="ok"))
    assert judge_cls.call_args.kwargs["model"] == model


def test_a_failed_rubric_fails_the_run():
    summary, _, _ = _rubric_run(JudgeVerdict(passed=False, reasoning="no trend stated"))
    assert summary.best.evaluation.strict_pass is False


def test_a_judge_without_a_verdict_leaves_the_rubric_unscored():
    summary, _, _ = _rubric_run(JudgeVerdict(passed=False, reasoning="", error="unreadable"))
    ev = summary.best.evaluation
    assert ev.strict_pass is False
    assert ev.unscored == ("forecast_rubric",)
    assert ev.judge_error == "judge gave no verdict: unreadable"


def test_a_judge_that_cannot_be_reached_leaves_the_rubric_unscored():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([_create(_viz()), _execute()])
    judge = MagicMock()
    judge.score.side_effect = TimeoutError("judge timed out")
    judge.model = "judge"
    with patch(f"{_MODULE}.ChatClient", return_value=client), patch(f"{_MODULE}.LLMJudge", return_value=judge):
        summary = run_agentic_forecasting("http://h", "tok", "ws1", "q", {"rubric": "Says the trend."})
    assert summary.best.evaluation.unscored == ("forecast_rubric",)
    assert "TimeoutError" in summary.best.evaluation.judge_error


def test_a_rubric_scored_without_a_transcript_reads_the_question_and_the_answer():
    with patch(f"{_MODULE}.score_run", return_value=_PASS) as score:
        _evaluate_run(
            None,
            None,
            {"rubric": "Says the trend."},
            True,
            question="Forecast it",
            answer="It rises.",
            judge=MagicMock(),
        )
    assert score.call_args.kwargs["actual_output"] == "User: Forecast it\n\nAssistant: It rises."


def test_a_rubric_scored_without_a_judge_is_unscored():
    """A rescoring tool may call _evaluate_run without building a judge."""
    ev = _evaluate({"rubric": "Says the trend."}, [_create(_viz()), _execute()])
    assert ev.unscored == ("forecast_rubric",)
    assert ev.judge_error == "no judge to grade the rubric"


def test_a_graded_failure_is_reported_before_a_run_the_judge_could_not_grade():
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = [
        _chat([_create(_viz()), _execute()]),
        _chat([_create(_viz(period=6)), _execute()]),
    ]
    verdicts = [JudgeVerdict(passed=False, reasoning="", error="unreadable"), JudgeVerdict(passed=True, reasoning="ok")]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", side_effect=verdicts),
    ):
        summary = run_agentic_forecasting(
            "http://h", "tok", "ws1", "q", {"forecast_period": 3, "rubric": "Says the trend."}, k=2
        )
    # conv-1 passed every graded check but has no rubric verdict; conv-2 failed the period.
    assert summary.best.conversation_id == "conv-2"


def test_a_missing_judge_is_a_setup_error_before_any_request():
    with (
        patch(f"{_MODULE}.ChatClient") as client_cls,
        patch(f"{_MODULE}.LLMJudge", side_effect=OSError("OPENAI_API_KEY environment variable is required")),
        pytest.raises(OSError),
    ):
        run_agentic_forecasting("http://h", "tok", "ws1", "q", {"rubric": "Says the trend."})
    client_cls.assert_not_called()


# ── Langfuse scores and the failure ─────────────────────────────────────────


class _FakeCtx:
    def __init__(self):
        self.scores: dict[str, float] = {}
        self.comments: dict[str, str | None] = {}
        self.quality_call: dict = {}
        self.run_metadata: dict = {}
        # The item's outcome when it passed, set by _scored.
        self.outcome = None

    def trace(self, _conversation_id):
        return None

    @contextmanager
    def observe(
        self, _trace: object, _run_idx: int, *, conversation_id: str | None = None, output: object = None
    ) -> Iterator[str]:
        yield "trace-id"

    def score(self, _tid, *, name, value, data_type, comment=None):
        self.scores[name] = value
        self.comments[name] = comment

    def quality(self, _tid, *, strict_checks, latency_sec, cost_usd):
        self.quality_call = {"strict_checks": strict_checks}


def _scored(expected, chat: ChatResult, verdict: JudgeVerdict | None = None):
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = chat
    captured: dict = {}
    error: ForecastingAssertionError | None = None
    outcome = None
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=verdict or JudgeVerdict(passed=True, reasoning="ok")),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _link, _id, **kw: captured.update(kw)),
    ):
        try:
            outcome = evaluate_agentic_forecasting(
                host="http://h",
                token="tok",
                workspace_id="ws1",
                question="Forecast Total Sales",
                expected_output=copy.deepcopy(expected),
                langfuse=MagicMock(),
                dataset_item_id="ds-1",
            )
        except ForecastingAssertionError as exc:
            error = exc
    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    ctx.outcome = outcome
    return ctx, error


def test_each_behaviour_key_publishes_its_score():
    expected = {
        "filters": [_FROM_2024],
        "forbid_date_datasets": "order_date",
        "rubric": "States the forecast values.",
        "check_answer": True,
    }
    viz = _viz(
        filter_by={"d": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01", "to": "2025-09-30"}}
    )
    ctx, error = _scored(expected, _chat([_create(viz), _execute()], text=_PROBED_ANSWER))
    assert error is None
    for name in (
        "forecast_filters_correct",
        "forecast_date_dataset_allowed",
        "forecast_rubric",
        "forecast_answer_grounded",
    ):
        assert ctx.scores[name] == 1.0, name


def test_expect_forecast_false_publishes_only_its_own_checks():
    ctx, error = _scored(_NO_FORECAST, _chat([], text="The history is too short for ten years."))
    assert error is None
    assert set(ctx.scores) >= {"forecast_turn_completed", "forecast_not_run", "forecast_rubric"}
    assert not {"forecast_triggered", "forecast_executed", "forecast_success", "forecast_enabled"} & set(ctx.scores)
    # Every boolean of the detail counts in the report's quality score, and each one passed.
    booleans = {k: v for k, v in ctx.outcome.detail.items() if isinstance(v, bool)}
    assert booleans == {"turn_completed": True, "not_run": True, "rubric": True}


def test_an_unscored_rubric_is_not_published_and_marks_the_run_an_error():
    ctx, error = _scored(
        {"rubric": "Says the trend."},
        _chat([_create(_viz()), _execute()]),
        JudgeVerdict(passed=False, reasoning="", error="unreadable"),
    )
    assert "forecast_rubric" not in ctx.scores
    assert ctx.scores["eval_error"] == 1
    assert ctx.comments["eval_error"] == "judge_failed"
    assert error is not None
    assert error.harness_error is not None
    assert "rubric" not in error.detail


def test_a_judge_failure_beside_a_failed_check_is_a_plain_fail():
    ctx, error = _scored(
        {"rubric": "Says the trend.", "forecast_period": 6},
        _chat([_create(_viz(period=3)), _execute()]),
        JudgeVerdict(passed=False, reasoning="", error="unreadable"),
    )
    assert "eval_error" not in ctx.scores
    assert error is not None
    assert getattr(error, "harness_error", None) is None


def test_the_failure_message_names_the_failed_behaviour_check():
    _, error = _scored(
        {"filters": [_CLOTHING]},
        _chat([_create(_viz()), _execute()]),
    )
    assert error is not None
    assert "filters_correct=False" in str(error)
    assert error.detail["filters_correct"] is False
    assert error.detail["behaviour_detail"]["forecast_filters_correct"]["actual"] == []


def test_an_any_of_item_reports_the_option_it_matched():
    ctx, error = _scored(_HALF_YEAR, _chat([_create(_viz(period=2, view="label/date.quarter")), _execute()]))
    assert error is None
    assert ctx.outcome.detail["any_of_option"] == 1


def test_the_closest_option_is_the_one_with_the_largest_share_of_its_own_checks():
    """An option that pins fewer keys has more unpinned checks that pass trivially."""
    expected = {
        "any_of": [
            {"forecast_period": 6, "granularity": "month", "metric": "metric/net_sales"},
            {"forecast_period": 2},
        ]
    }
    ev = _evaluate(expected, [_create(_viz(period=6, view="label/date.quarter")), _execute()])
    assert ev.option_index == 0


def test_a_passing_run_is_the_best_one_whatever_its_option_pins():
    expected = {
        "any_of": [
            {"metric": "metric/total_sales", "forecast_period": 3, "granularity": "month"},
            {"metric": "metric/net_sales"},
        ]
    }
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = [
        _chat([_create(_viz(view="label/date.quarter")), _execute()]),  # option 0 bar the granularity
        _chat([_create(_viz(metric="metric/net_sales")), _execute()]),  # option 1, all of it
    ]
    with patch(f"{_MODULE}.ChatClient", return_value=client):
        summary = run_agentic_forecasting("http://h", "tok", "ws1", "q", expected, k=2)
    assert summary.best.conversation_id == "conv-2"
    assert summary.best.evaluation.strict_pass is True


def test_an_any_of_failure_names_the_closest_option():
    _, error = _scored(_HALF_YEAR, _chat([_create(_viz(period=6, view="label/date.quarter")), _execute()]))
    assert error is not None
    assert error.detail["any_of_option"] == 0
