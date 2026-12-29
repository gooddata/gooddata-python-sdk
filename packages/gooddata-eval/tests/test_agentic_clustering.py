# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic._cluster_answer import check_answer_grounded
from gooddata_eval.core.agentic.clustering import (
    _RUBRIC_STEPS,
    AgenticClusteringSummary,
    ClusteringAssertionError,
    ClusteringEvaluation,
    _build_clarification_prompt,
    _cluster_count,
    _conversation_plan,
    _evaluate_run,
    _metrics_match,
    _reply_text,
    _scored_pair,
    _turn_check,
    _validate_expectation,
    evaluate_agentic_clustering,
    generate_simulated_clustering_response,
    run_agentic_clustering,
)
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID, TurnTimeoutError
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import AgenticEvalOutcome, ChatResult, CreatedVisualizations, LoopExit

_MODULE = "gooddata_eval.core.agentic.clustering"

_EXPECTED = {
    "metrics": ["metric/net_sales", ["metric/of_orders", "metric/of_orders_by_customer"]],
    "dimension": ["attribute/customer_id", "label/customer_name"],
}
_PASS = JudgeVerdict(passed=True, reasoning="ok")
_FAIL = JudgeVerdict(passed=False, reasoning="no")


def _chart(
    *,
    chart_type: str = "scatter_chart",
    metrics: tuple[str, ...] = ("metric/net_sales", "metric/of_orders"),
    dimension: str | None = "label/customer_id",
    config: dict | None = None,
    filter_by: dict | None = None,
) -> dict:
    """Shaped like the chart observed live: every config key sent, the unused ones null."""
    fields: dict[str, Any] = {f"m{i}": {"using": uri} for i, uri in enumerate(metrics)}
    if dimension:
        fields["d"] = {"using": dimension}
    base_config = {
        "forecast_enabled": None,
        "clustering_enabled": True,
        "clustering_amount": 5,
        "clustering_threshold": 0.03,
    }
    return {
        "type": chart_type,
        "title": "Customer segments",
        "query": {"fields": fields, "filter_by": filter_by, "sort_by": None},
        "metrics": [f"m{i}" for i in range(len(metrics))],
        "view_by": ["d"] if dimension else [],
        "config": base_config if config is None else config,
    }


def _clusters(count: int = 5) -> str:
    clusters = [{"cluster_id": i, "size": 10 + i, "x_mean": 1.0, "y_mean": 2.0} for i in range(count)]
    return json.dumps({"success": True, "data": {"clusters": clusters, "total_points": 1199, "cluster_count": count}})


_REFUSED = json.dumps({"success": False, "data": None, "error": "AFM API Error (400): Expected 3 columns, got 4"})


def _tc(name: str, args: dict | None = None, result: str | None = None) -> MagicMock:
    tc = MagicMock()
    tc.function_name = name
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.parsed_arguments = lambda a=args: a or {}
    tc.result = result
    tc.parsed_result = lambda r=result: json.loads(r) if r else None
    return tc


def _create(chart: dict, ref: str = "viz_1", *, rejected: bool = False) -> MagicMock:
    result = {"status": "error", "error": "bad"} if rejected else {"status": "success", "ref": ref}
    return _tc("create_adhoc_visualization", {"visualization": chart}, json.dumps(result))


def _execute(ref: str = "viz_1", result: str | None = None) -> MagicMock:
    return _tc("execute_clustering", {"visualization_ref": ref}, result if result is not None else _clusters())


def _pair(**kw: Any) -> list[MagicMock]:
    return [_create(_chart(**kw)), _execute()]


def _chat(
    tool_calls: list,
    text: str = "I grouped 1,199 customers into 5 segments.",
    ended: bool = True,
    suggestions: dict | None = None,
) -> ChatResult:
    result = ChatResult.model_validate({"textResponse": text, "responseId": "resp-1"})
    result.stream_ended = ended
    result.turn_wall_clock_sec = 7.1
    result.tool_call_events = tool_calls
    result.suggestions = suggestions
    return result


def _evaluate(
    events: list, expected: dict | None = None, turn_completed: bool = True, **kw: Any
) -> ClusteringEvaluation:
    return _evaluate_run(events, _EXPECTED if expected is None else expected, turn_completed, **kw)


# ── validation ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"clustering_amounts": 4}, "unknown keys"),
        ({"metrics": "metric/net_sales"}, "one or two measures"),
        ({"metrics": ["metric/a", "metric/b", "metric/c"]}, "one or two measures"),
        ({"metrics": ["label/customer_id"]}, "metric/<id> or fact/<id>"),
        ({"metrics": ["metric/a", ["metric/a"]]}, "one measure twice"),
        ({"metrics": ["metric/"]}, "metric/<id> or fact/<id>"),
        ({"dimension": "label/ "}, "label/<id> or attribute/<id>"),
        ({"filters": [{"type": "date_filter", "using": "dataset/", "from": "2024-01-01"}]}, "filters\\[0\\].using"),
        ({"dimension": "customer_id"}, "label/<id> or attribute/<id>"),
        ({"clustering_amount": 1}, "at least 2"),
        ({"clustering_amount": True}, "at least 2"),
        ({"clustering_amount": 4.0}, "at least 2"),
        ({"clustering_threshold": 1.5}, "between 0 and 1"),
        ({"clustering_threshold": 0}, "between 0 and 1"),
        ({"expect_clustering": "maybe"}, "true, false or"),
        ({"expect_clustering": "either"}, "needs a rubric"),
        ({"expect_clustering": False}, "needs a rubric"),
        ({"expect_clustering": False, "rubric": "r", "clustering_amount": 4}, "cannot pin"),
        ({"rubric": "  "}, "non-empty string"),
        ({"filters": [{"type": "attribute_filter", "using": "label/x"}]}, "exactly one of include and exclude"),
    ],
)
def test_an_unusable_expectation_is_refused(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


@pytest.mark.parametrize("expected", [None, ["metric/net_sales"], "metric/net_sales"])
def test_an_expectation_that_is_not_an_object_is_refused(expected: object) -> None:
    with pytest.raises(ValueError, match="must be an object"):
        _validate_expectation(expected)


def test_a_full_expectation_is_accepted() -> None:
    _validate_expectation(
        {
            **_EXPECTED,
            "clustering_amount": 4,
            "clustering_threshold": 0.1,
            "filters": [{"type": "attribute_filter", "using": "label/product_category", "include": ["Furniture"]}],
            "expect_clustering": "either",
            "rubric": "Explains the result.",
            "test_kind": "agentic_clustering",
        }
    )


def test_the_run_refuses_a_bad_expectation_before_any_request() -> None:
    with patch(f"{_MODULE}.ChatClient") as client, pytest.raises(ValueError, match="unknown keys"):
        run_agentic_clustering(host="h", token="t", workspace_id="w", question="q", expected_output={"metric": "x"})
    client.assert_not_called()


# ── measures ────────────────────────────────────────────────────────────────


def test_the_two_measures_match_in_either_order() -> None:
    slots = ["metric/net_sales", ["metric/of_orders", "metric/net_orders"]]
    assert _metrics_match({"metric/of_orders", "metric/net_sales"}, slots)
    assert _metrics_match({"metric/net_orders", "metric/net_sales"}, slots)


def test_a_measure_cannot_fill_both_slots() -> None:
    assert not _metrics_match(
        {"metric/net_sales", "metric/gross_profit"}, [["metric/net_sales"], ["metric/net_sales", "metric/total_sales"]]
    )


def test_one_pinned_measure_on_both_axes_is_not_two_measures() -> None:
    ev = _evaluate(_pair(metrics=("metric/net_sales", "metric/net_sales")), {"metrics": [["metric/net_sales"]]})
    assert ev.metrics_correct is False


def test_sum_and_average_of_one_fact_are_two_measures() -> None:
    chart = _chart(metrics=("fact/price", "fact/price"))
    chart["query"]["fields"]["m0"]["aggregation"] = "SUM"
    chart["query"]["fields"]["m1"]["aggregation"] = "AVG"
    assert _evaluate([_create(chart), _execute()], {"metrics": [["fact/price"]]}).metrics_correct is True


def test_one_slot_pins_one_measure_and_leaves_the_other_free() -> None:
    assert _metrics_match(
        {"metric/net_sales", "fact/order_unit_quantity"}, [["metric/net_sales", "metric/total_sales"]]
    )
    assert not _metrics_match({"metric/gross_profit", "fact/order_unit_quantity"}, [["metric/net_sales"]])


# ── which chart is scored ───────────────────────────────────────────────────


def test_a_retry_after_a_refused_clustering_is_the_one_scored() -> None:
    """Observed live: clustering on customer_name is refused, and the agent retries with customer_id."""
    events = [
        _create(_chart(dimension="label/customer_name"), "viz_1"),
        _execute("viz_1", _REFUSED),
        _create(_chart(dimension="label/customer_id"), "viz_2"),
        _execute("viz_2"),
    ]
    viz, result = _scored_pair(events)
    assert viz is not None and viz["query"]["fields"]["d"]["using"] == "label/customer_id"
    assert result is not None and result["success"] is True


def test_the_ref_names_the_chart_even_when_a_newer_one_exists() -> None:
    events = [
        _create(_chart(metrics=("metric/net_sales", "metric/of_orders")), "viz_1"),
        _create(_chart(metrics=("metric/gross_profit", "metric/of_orders"), config={}), "viz_2"),
        _execute("viz_1"),
    ]
    assert _evaluate(events).metrics_correct is True


def test_a_ref_no_captured_chart_registered_leaves_the_content_unscored() -> None:
    """A chart built in a retried attempt has a ref but no arguments this run captured."""
    events = [_create(_chart(config={}), "viz_1"), _execute("viz_2")]
    viz, _ = _scored_pair(events)
    assert viz is None
    ev = _evaluate(events)
    assert set(ev.unscored) == {"clustering_scatter", "clustering_metrics_correct", "clustering_dimension_correct"}
    assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"


def _preview(ref: str = "viz_9") -> MagicMock:
    """A saved chart shown with preview_existing_visualization: the result names the ref, not the definition."""
    result = {"status": "success", "ref": ref, "title": "Customer segments", "measures": []}
    return _tc("preview_existing_visualization", {"visualization": "customer_segments"}, json.dumps(result))


def test_clusters_on_a_previewed_saved_chart_fail_an_item_that_expects_none() -> None:
    """The user sees a previewed chart, so clusters computed on it are shown: the agent's fault, not the harness's."""
    ev, _ = _judged([_preview(), _execute("viz_9")], _NONE)
    assert ev.not_run is False
    assert "clustering_not_run" not in ev.unscored
    assert ev.judge_error is None
    assert not ev.strict_pass


def test_a_clustering_on_a_previewed_saved_chart_leaves_its_content_unscored() -> None:
    ev = _evaluate([_preview(), _execute("viz_9")])
    assert ev.success is True
    assert {"clustering_scatter", "clustering_metrics_correct", "clustering_dimension_correct"} <= set(ev.unscored)
    assert ev.judge_error is not None and "preview_existing_visualization" in ev.judge_error


def test_a_preview_that_failed_registers_no_chart() -> None:
    failed = _tc("preview_existing_visualization", {}, json.dumps({"status": "error", "ref": "viz_9", "message": "x"}))
    ev = _evaluate([failed, _execute("viz_9")])
    assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"


def _not_found(ref: str) -> str:
    error = f"Visualization reference '{ref}' not found. Create it with create_adhoc_visualization first."
    return json.dumps({"success": False, "data": None, "error": error})


def test_a_ref_gen_ai_did_not_find_is_the_agents_fault() -> None:
    """The agent named a chart it never built: gen-ai says so, and nothing is hidden from the harness."""
    ev = _evaluate([_create(_chart(config={}), "viz_1"), _execute("viz_7", _not_found("viz_7"))])
    assert ev.executed is True
    assert ev.judge_error is None
    assert ev.unscored == ()
    assert ev.metrics_correct is False
    assert not ev.strict_pass


def test_a_not_found_error_for_another_ref_leaves_the_chart_uncaptured() -> None:
    ev = _evaluate([_create(_chart(config={}), "viz_1"), _execute("viz_7", _not_found("viz_1"))])
    assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"


def test_a_refused_drawn_chart_next_to_an_uncaptured_clustering_is_a_harness_error() -> None:
    """The lost clustering may have run the last chart, as when that chart was never run."""
    drawn = _chart(config={"clustering_enabled": False, "clustering_amount": 5})
    refused = [_create(drawn, "viz_2"), _execute("viz_2", _REFUSED_DISABLED), _execute("viz_1")]
    never_run = [_create(drawn, "viz_2"), _execute("viz_1")]
    for events in (refused, never_run):
        ev = _evaluate(events)
        assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"
        assert "clustering_scatter" in ev.unscored


def test_an_uncaptured_clustering_stays_a_harness_error_next_to_a_drawn_chart() -> None:
    """A retried attempt: the captured events hold a drawn scatter, and the clustering ran on the lost one."""
    ev = _evaluate([_create(_chart(), "viz_2"), _execute("viz_1")])
    assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"
    assert "clustering_scatter" in ev.unscored


def test_a_clustering_on_an_uncaptured_chart_is_a_harness_error() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([_create(_chart(config={}), "viz_1"), _execute("viz_9")])
    with patch(f"{_MODULE}.ChatClient", return_value=client), pytest.raises(ClusteringAssertionError) as exc_info:
        evaluate_agentic_clustering(
            host="http://h", token="tok", workspace_id="ws1", question="Segment customers", expected_output=_EXPECTED
        )
    assert exc_info.value.harness_error is not None
    assert "clustering_scatter" not in str(exc_info.value)


def _lookup(chart: dict, ref: str) -> MagicMock:
    return _tc(
        "create_adhoc_visualization",
        {"visualization": chart, "show_to_user": False},
        json.dumps({"status": "success", "ref": ref}),
    )


def test_clusters_on_a_lookup_chart_fail_the_scatter_check() -> None:
    """gen-ai never puts a lookup (show_to_user: false) in the reply, so its clusters are not shown."""
    ev = _evaluate([_lookup(_chart(), "viz_1"), _execute("viz_1")])
    assert ev.success is True
    assert ev.scatter is False
    assert not ev.strict_pass


def test_clusters_on_a_lookup_chart_are_no_clustering_for_an_item_that_expects_none() -> None:
    ev, _ = _judged([_lookup(_chart(), "viz_1"), _execute("viz_1")], _NONE)
    assert ev.not_run is True


def test_a_shown_clustering_wins_over_a_later_lookup_one() -> None:
    events = [*_pair(), _lookup(_chart(dimension="label/product_id"), "viz_2"), _execute("viz_2")]
    ev = _evaluate(events)
    assert ev.scatter is True
    assert ev.dimension_correct is True


def test_a_rejected_chart_is_never_scored() -> None:
    events = [_create(_chart(), "viz_1"), _create(_chart(chart_type="bar_chart"), rejected=True), _execute("viz_1")]
    assert _evaluate(events).scatter is True


def test_a_rejected_chart_does_not_become_the_latest_one() -> None:
    """A clustering without a ref runs the latest chart the tool accepted."""
    rerun = _tc("execute_clustering", {}, _clusters())
    events = [_create(_chart(), "viz_1"), _create(_chart(chart_type="bar_chart"), rejected=True), rerun]
    assert _evaluate(events).scatter is True


def test_a_refused_rerun_after_a_success_keeps_the_clusters_that_were_computed() -> None:
    events = [
        _create(_chart(), "viz_1"),
        _execute("viz_1"),
        _create(_chart(dimension="label/customer_name"), "viz_2"),
        _execute("viz_2", _REFUSED),
    ]
    viz, result = _scored_pair(events)
    assert viz is not None and viz["query"]["fields"]["d"]["using"] == "label/customer_id"
    assert result is not None and result["success"] is True


# ── a clustering item ───────────────────────────────────────────────────────


def test_a_correct_clustering_passes_every_check() -> None:
    ev = _evaluate(_pair())
    assert ev.strict_pass
    assert ev.asserted == ["metrics", "dimension"]
    assert set(ev.checks) == {
        "clustering_triggered",
        "clustering_executed",
        "clustering_success",
        "clustering_turn_completed",
        "clustering_scatter",
        "clustering_metrics_correct",
        "clustering_dimension_correct",
    }


def test_the_wrong_second_measure_fails() -> None:
    ev = _evaluate(_pair(metrics=("metric/net_sales", "metric/gross_profit")))
    assert ev.metrics_correct is False
    assert not ev.strict_pass


def test_the_wrong_dimension_fails() -> None:
    assert _evaluate(_pair(dimension="label/product_id")).dimension_correct is False


def test_a_counted_label_is_a_measure_not_the_dimension() -> None:
    chart = _chart(dimension="label/customer_state")
    chart["query"]["fields"]["m1"] = {"using": "label/customer_id", "aggregation": "COUNT"}
    chart["view_by"] = ["d", "m1"]
    assert _evaluate([_create(chart), _execute()], {"dimension": "label/customer_id"}).dimension_correct is False


def test_a_segment_by_field_only_colours_the_points() -> None:
    chart = _chart(dimension="label/customer_state")
    chart["query"]["fields"]["s"] = {"using": "label/customer_id"}
    chart["segment_by"] = ["s"]
    assert _evaluate([_create(chart), _execute()], {"dimension": "label/customer_id"}).dimension_correct is False


def test_segment_by_identifies_the_points_of_a_chart_without_another_dimension() -> None:
    """execute_clustering counts segment_by as a dimension, so it clusters such a chart."""
    chart = _chart()
    chart["segment_by"], chart["view_by"] = chart["view_by"], []
    assert _evaluate([_create(chart), _execute()]).dimension_correct is True


def test_rows_identify_the_points_of_a_chart_without_view_by() -> None:
    chart = _chart()
    chart["rows"], chart["view_by"] = chart["view_by"], []
    assert _evaluate([_create(chart), _execute()]).dimension_correct is True


def test_a_label_and_its_attribute_name_the_same_dimension() -> None:
    assert _evaluate(_pair(dimension="attribute/customer_name")).dimension_correct is True


def test_a_bar_chart_the_tool_still_clustered_fails_the_scatter_check() -> None:
    """execute_clustering runs any chart with two measures; the UI shows clusters on a scatter only."""
    ev = _evaluate(_pair(chart_type="bar_chart"))
    assert ev.success is True
    assert ev.scatter is False
    assert not ev.strict_pass


@pytest.mark.parametrize("count", [0, 1])
def test_fewer_than_two_clusters_is_not_a_success(count: int) -> None:
    """One cluster is no segmentation, and the chat shows an empty cluster list as an error."""
    ev = _evaluate([_create(_chart()), _execute(result=_clusters(count))])
    assert ev.executed is True
    assert ev.success is False


def test_a_refused_clustering_is_not_a_success() -> None:
    ev = _evaluate([_create(_chart()), _execute(result=_REFUSED)])
    assert ev.executed is True
    assert ev.success is False


def test_a_chart_alone_is_not_an_executed_clustering() -> None:
    ev = _evaluate([_create(_chart())])
    assert ev.triggered is True
    assert ev.executed is False


def test_the_stated_count_is_compared() -> None:
    expected = {"clustering_amount": 4}
    assert _evaluate(_pair(config={"clustering_enabled": True, "clustering_amount": 4}), expected).amount_correct
    assert not _evaluate(_pair(), expected).amount_correct


def test_an_absent_count_meets_no_count() -> None:
    """Without a count the tool computes 5 while the chat draws 3, so neither is what the user sees for sure."""
    chart_config = {"clustering_enabled": True, "clustering_amount": None, "clustering_threshold": None}
    assert not _evaluate(_pair(config=chart_config), {"clustering_amount": 5}).amount_correct
    assert not _evaluate(_pair(config=chart_config), {"clustering_amount": 3}).amount_correct


def test_an_absent_threshold_is_the_default_both_sides_use() -> None:
    chart_config = {"clustering_enabled": True, "clustering_amount": 5, "clustering_threshold": None}
    assert _evaluate(_pair(config=chart_config), {"clustering_threshold": 0.03}).threshold_correct


def test_a_chart_without_clustering_config_meets_no_count() -> None:
    """The defaults apply only to a chart the tool would run."""
    ev = _evaluate([_create(_chart(config={"clustering_enabled": None}))], {"clustering_amount": 5})
    assert ev.amount_correct is False


def test_the_stated_threshold_is_compared() -> None:
    expected = {"clustering_threshold": 0.1}
    assert _evaluate(
        _pair(config={"clustering_enabled": True, "clustering_threshold": 0.1}), expected
    ).threshold_correct
    assert not _evaluate(_pair(), expected).threshold_correct


def test_filters_are_checked_on_the_clustered_chart() -> None:
    furniture = {
        "f": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": ["Furniture"]}}
    }
    expected = {"filters": [{"type": "attribute_filter", "using": "label/product_category", "include": ["Furniture"]}]}
    assert _evaluate(_pair(filter_by=furniture), expected).filters_correct is True
    assert _evaluate(_pair(), expected).filters_correct is False


@pytest.mark.parametrize(
    ("granularity", "bounds", "expected"),
    [
        ("YEAR", ("2024", "2024"), ("2024-01-01", "2024-12-31")),
        ("QUARTER", ("2024-1", "2024-1"), ("2024-01-01", "2024-03-31")),
        ("MONTH", ("2024-02", "2024-02"), ("2024-02-01", "2024-02-29")),
        ("WEEK", ("2026-10", "2026-14"), ("2026-03-02", "2026-04-05")),
    ],
)
def test_a_whole_period_date_filter_matches_its_first_and_last_day(
    granularity: str, bounds: tuple, expected: tuple
) -> None:
    period = {
        "f": {
            "type": "date_filter",
            "using": "dataset/order_date",
            "granularity": granularity,
            "from": bounds[0],
            "to": bounds[1],
        }
    }
    pinned = {"filters": [{"type": "date_filter", "from": expected[0], "to": expected[1]}]}
    assert _evaluate(_pair(filter_by=period), pinned).filters_correct is True
    other_year = {"filters": [{"type": "date_filter", "from": "2023-01-01", "to": "2023-12-31"}]}
    assert _evaluate(_pair(filter_by=period), other_year).filters_correct is False


# ── expect_clustering: false ────────────────────────────────────────────────

_NONE = {"expect_clustering": False, "rubric": "Shows a plain scatter without clusters."}


def _judged(
    events: list, expected: dict, verdict: JudgeVerdict = _PASS, **kw: Any
) -> tuple[ClusteringEvaluation, MagicMock]:
    with patch(f"{_MODULE}.score_run", return_value=verdict) as score:
        ev = _evaluate(events, expected, judge=MagicMock(), **kw)
    return ev, score


def test_a_plain_scatter_passes_an_item_that_expects_no_clustering() -> None:
    ev, _ = _judged([_create(_chart(config={"clustering_enabled": None}))], _NONE)
    assert ev.strict_pass
    assert set(ev.checks) == {"clustering_turn_completed", "clustering_not_run", "clustering_rubric"}


def test_clustering_switched_on_without_running_fails_an_item_that_expects_none() -> None:
    ev, _ = _judged([_create(_chart())], _NONE)
    assert ev.not_run is False


def test_clustering_that_ran_fails_an_item_that_expects_none() -> None:
    ev, _ = _judged(_pair(), _NONE)
    assert ev.not_run is False


def test_a_bar_chart_with_clustering_config_shows_no_clusters() -> None:
    ev, _ = _judged([_create(_chart(chart_type="bar_chart"))], _NONE)
    assert ev.not_run is True


def test_a_scatter_with_a_set_count_shows_clusters_even_when_disabled() -> None:
    """The convertor keeps a count that differs from its default, so the chat draws clusters the tool would refuse."""
    ev, _ = _judged([_create(_chart(config={"clustering_enabled": False, "clustering_amount": 4}))], _NONE)
    assert ev.not_run is False


@pytest.mark.parametrize(
    "chart_config",
    [
        {"clustering_enabled": False, "clustering_threshold": 0.03},
        {"clustering_amount": 3},
        {"clustering_enabled": None},
    ],
)
def test_a_scatter_with_only_chat_default_settings_shows_no_clusters(chart_config: dict) -> None:
    """The convertor drops a control equal to its default (count 3, threshold 0.03), so nothing is drawn."""
    ev, _ = _judged([_create(_chart(config=chart_config))], _NONE)
    assert ev.not_run is True


def test_a_refusal_of_the_tools_own_checks_leaves_the_clusters_drawn() -> None:
    """The tool refuses clustering_enabled: false, while the chat still draws the kept count."""
    refused = json.dumps(
        {"success": False, "data": None, "error": "Visualization 'viz_1' has config.clustering_enabled=false."}
    )
    drawn = _chart(config={"clustering_enabled": False, "clustering_amount": 5})
    ev, _ = _judged([_create(drawn), _execute(result=refused)], _NONE)
    assert ev.not_run is False


def test_a_refusal_without_a_ref_settles_the_latest_accepted_chart_lookups_included() -> None:
    """A ref-less call that the service refused belongs to the lookup built last, not to the chart shown before it."""
    no_ref = _tc("execute_clustering", {}, _REFUSED)
    ev, _ = _judged([_create(_chart(), "viz_1"), _lookup(_chart(config={}), "viz_2"), no_ref], _NONE)
    assert ev.not_run is False


def test_a_drawn_scatter_whose_clustering_was_refused_shows_no_clusters() -> None:
    ev, _ = _judged([_create(_chart()), _execute(result=_REFUSED)], _NONE)
    assert ev.not_run is True


def test_a_lookup_chart_is_not_shown_to_the_user() -> None:
    """A chart built only to read a value (show_to_user: false) is never drawn."""
    lookup = _tc(
        "create_adhoc_visualization",
        {"visualization": _chart(), "show_to_user": False},
        json.dumps({"status": "success", "ref": "viz_1"}),
    )
    ev, score = _judged([lookup], _NONE)
    assert ev.not_run is True
    assert (
        "Context: the assistant built no visible chart in this conversation"
        in score.call_args.kwargs["expected_output"]
    )


def test_a_chat_that_never_answered_proves_no_plain_answer() -> None:
    ev, _ = _judged([], _NONE, turn_completed=False)
    assert ev.not_run is False


# ── expect_clustering: "either" ─────────────────────────────────────────────

_EITHER = {**_EXPECTED, "expect_clustering": "either", "rubric": "Explains why the data cannot be clustered."}


def test_either_without_clusters_is_graded_by_the_rubric_alone() -> None:
    """Observed live: an empty period, the service refuses, and the agent explains."""
    ev, _ = _judged([_create(_chart(dimension="label/product_id")), _execute(result=_REFUSED)], _EITHER)
    assert ev.expect_clustering is False
    assert set(ev.checks) == {"clustering_turn_completed", "clustering_rubric"}
    assert ev.strict_pass


def test_either_with_clusters_checks_the_content_keys() -> None:
    ev, _ = _judged(_pair(dimension="label/product_id"), _EITHER)
    assert ev.expect_clustering is True
    assert ev.dimension_correct is False
    assert not ev.strict_pass


def test_either_scores_a_clustered_chart_that_was_never_run() -> None:
    """The chat shows the clusters of a chart with clustering switched on; the tool never computed them."""
    events = [_create(_chart(config={"clustering_enabled": True, "clustering_amount": 9}))]
    ev, score = _judged(events, {**_EITHER, "clustering_amount": 4})
    assert ev.expect_clustering is True
    assert ev.executed is False
    assert ev.amount_correct is False
    assert not ev.strict_pass
    assert "did not compute" in score.call_args.kwargs["expected_output"]


def test_either_ignores_a_clustered_chart_the_agent_replaced() -> None:
    """The reply shows the last chart: an earlier one with clustering on is not what the user sees."""
    events = [_create(_chart(), "viz_1"), _create(_chart(config={}), "viz_2")]
    ev, _ = _judged(events, _EITHER)
    assert ev.expect_clustering is False


def test_either_fails_an_unrun_clustered_chart_shown_after_a_clustering_ran() -> None:
    events = [*_pair(), _create(_chart(config={"clustering_enabled": True, "clustering_amount": 8}), "viz_2")]
    ev, score = _judged(events, _EITHER)
    assert ev.expect_clustering is True
    assert ev.executed is False
    assert not ev.strict_pass
    assert "drawn with clusters that the clustering tool did not compute" in score.call_args.kwargs["expected_output"]


def test_a_refused_clustering_of_the_last_chart_is_scored_with_its_error() -> None:
    refused = json.dumps({"success": False, "data": None, "error": "Clustering requires exactly 2 measures; it has 1."})
    ev = _evaluate([_create(_chart()), _execute(result=refused)])
    assert ev.executed is True
    assert ev.success is False


def test_a_default_item_fails_an_unrun_clustered_chart_shown_last() -> None:
    events = [*_pair(), _create(_chart(config={"clustering_enabled": True, "clustering_amount": 8}), "viz_2")]
    ev = _evaluate(events)
    assert ev.executed is False
    assert not ev.strict_pass


def test_either_fails_a_drawn_chart_that_the_tools_own_checks_refused() -> None:
    """clustering_enabled: false with a kept count: the tool refuses it, and the chat still draws the clusters."""
    refused = json.dumps(
        {"success": False, "data": None, "error": "Visualization 'viz_1' has config.clustering_enabled=false."}
    )
    drawn = _chart(config={"clustering_enabled": False, "clustering_amount": 5})
    ev, score = _judged([_create(drawn), _execute(result=refused)], _EITHER)
    assert ev.expect_clustering is True
    assert ev.executed is True
    assert ev.success is False
    assert not ev.strict_pass
    assert "drawn with clusters that the clustering tool did not compute" in score.call_args.kwargs["expected_output"]


_REFUSED_DISABLED = json.dumps(
    {"success": False, "data": None, "error": "Visualization 'viz_2' has config.clustering_enabled=false."}
)


def _refused_after_a_success() -> list:
    drawn = _chart(config={"clustering_enabled": False, "clustering_amount": 5})
    return [*_pair(), _create(drawn, "viz_2"), _execute("viz_2", _REFUSED_DISABLED)]


def test_either_fails_a_refused_drawn_chart_shown_after_a_clustering_ran() -> None:
    """The chart the user sees last draws clusters that the tool refused to compute."""
    ev, score = _judged(_refused_after_a_success(), _EITHER)
    assert ev.executed is True
    assert ev.success is False
    assert not ev.strict_pass
    assert "drawn with clusters that the clustering tool did not compute" in score.call_args.kwargs["expected_output"]


def test_a_default_item_fails_a_refused_drawn_chart_shown_after_a_clustering_ran() -> None:
    ev = _evaluate(_refused_after_a_success())
    assert ev.success is False
    assert not ev.strict_pass


def test_an_uncaptured_clustering_is_a_harness_error_for_an_item_that_expects_none() -> None:
    """The lost chart may have been a lookup: the harness cannot tell whether the user saw clusters."""
    ev, _ = _judged([_create(_chart(config={}), "viz_2"), _execute("viz_1")], _NONE)
    assert "clustering_not_run" in ev.unscored
    assert ev.not_run is False
    assert not ev.strict_pass
    assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"


def test_an_uncaptured_clustering_cannot_pass_an_item_that_expects_none() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([_create(_chart(config={}), "viz_2"), _execute("viz_1")])
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=_PASS),
        pytest.raises(ClusteringAssertionError) as exc_info,
    ):
        evaluate_agentic_clustering(host="h", token="t", workspace_id="w", question="q", expected_output=_NONE)
    assert exc_info.value.harness_error is not None


def test_an_uncaptured_clustering_is_a_harness_error_for_an_either_item() -> None:
    """Not the rubric-only path: the content of a clustering the harness cannot see is unscored, not skipped."""
    ev, _ = _judged([_create(_chart(config={}), "viz_2"), _execute("viz_1")], _EITHER)
    assert ev.expect_clustering is True
    assert ev.judge_error == "execute_clustering ran on a chart this run did not capture"
    assert {"clustering_scatter", "clustering_metrics_correct", "clustering_dimension_correct"} <= set(ev.unscored)
    assert not ev.strict_pass


def test_an_uncaptured_clustering_on_an_either_item_is_a_harness_error_outcome() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([_create(_chart(config={}), "viz_2"), _execute("viz_1")])
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=_PASS),
        pytest.raises(ClusteringAssertionError) as exc_info,
    ):
        evaluate_agentic_clustering(host="h", token="t", workspace_id="w", question="q", expected_output=_EITHER)
    assert exc_info.value.harness_error is not None


def test_a_result_that_is_not_an_object_settles_nothing() -> None:
    """A result the evaluator cannot read must not crash it: the chart stays as drawn."""
    odd = _tc("execute_clustering", {"visualization_ref": "viz_1"}, json.dumps(["error"]))
    ev, _ = _judged([_create(_chart(), "viz_1"), odd], _NONE)
    assert ev.not_run is False


def test_either_with_a_refused_clustering_shows_no_unrun_chart() -> None:
    ev, _ = _judged([_create(_chart()), _execute(result=_REFUSED)], _EITHER)
    assert ev.expect_clustering is False


def test_either_with_a_failing_rubric_fails() -> None:
    ev, _ = _judged([], _EITHER, verdict=_FAIL)
    assert not ev.strict_pass


@pytest.mark.parametrize(
    ("events", "fact"),
    [
        (
            _pair(config={"clustering_enabled": True, "clustering_threshold": 0.015}),
            "computed 5 clusters with threshold 0.015.",
        ),
        ([_create(_chart()), _execute(result=_REFUSED)], "computed no clusters"),
        ([], "computed no clusters"),
    ],
)
def test_the_judge_is_told_what_the_tool_computed(events: list, fact: str) -> None:
    _, score = _judged(events, _EITHER)
    assert fact in score.call_args.kwargs["expected_output"]


def test_the_judge_reads_context_lines_as_facts_not_criteria() -> None:
    """Live, a judge read 'the tool ran with threshold 0.03' as a criterion and failed every reply that skipped it."""
    _, score = _judged(_pair(), _EITHER)
    criteria = score.call_args.kwargs["expected_output"]
    assert criteria.startswith("Explains why the data cannot be clustered.\nContext: ")
    assert (
        "Context: the last chart the assistant showed is a scatter_chart of metric/net_sales, metric/of_orders by "
        "customer_id." in criteria
    )
    assert "fails" not in criteria
    assert any("is not a criterion" in step for step in _RUBRIC_STEPS)


def test_one_returned_cluster_is_told_to_the_judge_as_such() -> None:
    _, score = _judged([_create(_chart()), _execute(result=_clusters(1))], _EITHER)
    criteria = score.call_args.kwargs["expected_output"]
    assert "Context: the clustering tool returned 1 cluster(s), too few to segment." in criteria
    assert "computed none" not in criteria


def test_without_clusters_the_judge_fails_invented_sizes() -> None:
    _, score = _judged([_create(_chart(chart_type="bar_chart", config={}))], _EITHER)
    criteria = score.call_args.kwargs["expected_output"]
    assert "Context: the clustering tool computed no clusters." in criteria
    assert criteria.endswith("such as one country's sales, are fine.")
    assert "presents clusters or segments with their sizes or averages fails" in criteria


def test_a_judge_error_leaves_the_rubric_unscored() -> None:
    with patch(f"{_MODULE}.score_run", side_effect=__import__("openai").APIError("down", MagicMock(), body=None)):
        ev = _evaluate([], _EITHER, judge=MagicMock())
    assert ev.unscored == ("clustering_rubric",)
    assert ev.judge_error is not None and "judge gave no verdict" in ev.judge_error


def test_a_rubric_without_a_judge_cannot_pass() -> None:
    ev = _evaluate(_pair(), {**_EXPECTED, "rubric": "Labels every cluster."})
    assert ev.rubric_passed is False
    assert ev.unscored == ("clustering_rubric",)


# ── what the judge reads ────────────────────────────────────────────────────


def test_the_reply_carries_the_follow_up_and_actions_offered_under_it() -> None:
    reply = _reply_text(
        _chat(
            [],
            text="No data for January 2026.",
            suggestions={"followUpQuestion": "Try 2024 instead?", "actions": [{"label": "Use 2024", "query": "q"}]},
        )
    )
    assert reply == "No data for January 2026.\n[Offered under the reply: Try 2024 instead? | Use 2024]"


def test_a_reply_of_suggestions_alone_keeps_them() -> None:
    reply = _reply_text(_chat([], text="", suggestions={"followUpQuestion": "Use 2024?"}))
    assert reply == "[Offered under the reply: Use 2024?]"


def test_a_literal_that_is_no_period_of_its_granularity_is_left_as_written() -> None:
    month_13 = {"f": {"type": "date_filter", "granularity": "MONTH", "from": "2024-13", "to": "2024-13"}}
    pinned = {"filters": [{"type": "date_filter", "from": "2024-12-01", "to": "2024-12-31"}]}
    assert _evaluate(_pair(filter_by=month_13), pinned).filters_correct is False


def test_the_cluster_count_falls_back_to_the_listed_clusters() -> None:
    assert _cluster_count({"success": True, "data": {"clusters": [{}, {}, {}]}}) == 3
    assert _cluster_count({"success": True, "data": {"clusters": None}}) is None


def test_a_year_literal_no_python_date_holds_matches_nothing() -> None:
    year_zero = {"f": {"type": "date_filter", "granularity": "YEAR", "from": "0000", "to": "0000"}}
    pinned = {"filters": [{"type": "date_filter", "from": "2024-01-01", "to": "2024-12-31"}]}
    assert _evaluate(_pair(filter_by=year_zero), pinned).filters_correct is False


def test_a_reply_without_suggestions_is_its_text() -> None:
    assert _reply_text(_chat([], text="Done.")) == "Done."


def test_the_clarification_prompt_mentions_only_the_hints_the_fixture_supplies() -> None:
    prompt = _build_clarification_prompt("Which label?", {"dimension": ["label/customer_id"], "clustering_amount": 4})
    assert "label/customer_id" in prompt
    assert "number of clusters is 4" in prompt
    assert "measures" not in prompt
    assert "choose what it thinks is best" in prompt


def test_the_clarification_prompt_names_the_first_measure_of_each_slot_and_the_threshold() -> None:
    prompt = _build_clarification_prompt(
        "Which measures?",
        {"metrics": ["metric/net_sales", ["metric/of_orders", "metric/net_orders"]], "clustering_threshold": 0.1},
    )
    assert "the measures to cluster by are metric/net_sales and metric/of_orders" in prompt
    assert "the threshold is 0.1" in prompt
    assert "net_orders" not in prompt


def test_the_clarification_prompt_skips_a_filter_it_cannot_read() -> None:
    prompt = _build_clarification_prompt(
        "Which period?", {"filters": ["2024", {"type": "date_filter", "from": "2024-01-01"}]}
    )
    assert "from 2024-01-01 to now" in prompt


def test_the_simulated_user_needs_the_openai_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(__import__("sys").modules, "openai", None)
    with pytest.raises(RuntimeError, match="openai package is required"):
        generate_simulated_clustering_response("Which label?", _EXPECTED)


def test_the_clarification_prompt_gives_the_pinned_filters() -> None:
    prompt = _build_clarification_prompt(
        "Which category and period?",
        {
            "filters": [
                {"type": "attribute_filter", "using": "label/product_category", "include": ["Furniture"]},
                {"type": "date_filter", "from": "2024-01-01", "to": "2024-12-31"},
            ]
        },
    )
    assert "only label/product_category ['Furniture']" in prompt
    assert "from 2024-01-01 to 2024-12-31" in prompt


# ── the run loop ────────────────────────────────────────────────────────────


def _run(
    side_effect: list, *, k: int = 1, expected: dict | None = None, max_iterations: int = 4
) -> tuple[AgenticClusteringSummary, MagicMock, MagicMock]:
    client = MagicMock()
    client.create_conversation.side_effect = [f"conv-{i}" for i in range(1, k + 2)]
    client.send_message.side_effect = side_effect
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_clustering_response", return_value="Use customer ID."),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=_PASS) as score,
    ):
        summary = run_agentic_clustering(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Segment our customers by Net Sales and # of Orders.",
            expected_output=_EXPECTED if expected is None else expected,
            k=k,
            max_iterations=max_iterations,
        )
    return summary, client, score


def test_a_single_turn_clustering_passes() -> None:
    summary, _, _ = _run([_chat(_pair())])
    assert summary.pass_at_k is True
    assert summary.best.evaluation.disambiguated is False
    assert summary.best.exit_reason is LoopExit.SUCCESS


def test_a_clarifying_question_is_answered_and_the_run_continues() -> None:
    summary, client, _ = _run([_chat([], text="Which customer label should I use?"), _chat(_pair())])
    assert summary.pass_at_k is True
    assert summary.best.evaluation.disambiguated is True
    assert client.send_message.call_args_list[1].args[1] == "Use customer ID."


def test_a_refused_clustering_does_not_end_the_run() -> None:
    """The agent may retry on the next turn after the service refused its chart."""
    refused = [_create(_chart(dimension="label/customer_name")), _execute(result=_REFUSED)]
    retried = [_create(_chart(), "viz_2"), _execute("viz_2")]
    summary, client, _ = _run([_chat(refused, text="It failed; shall I retry with customer ID?"), _chat(retried)])
    assert client.send_message.call_count == 2
    assert summary.pass_at_k is True


def test_an_either_item_ends_at_the_first_answer() -> None:
    summary, client, score = _run([_chat([], text="There is no data in that period.")], expected=_EITHER)
    assert client.send_message.call_count == 1
    assert summary.pass_at_k is True
    transcript = score.call_args.kwargs["actual_output"]
    assert "User: Segment our customers" in transcript
    assert "Assistant: There is no data in that period." in transcript


def test_a_chart_without_prose_is_an_answer() -> None:
    """Observed live: a plain data question answered with a bar chart and no text."""
    bar = _chart(chart_type="bar_chart", metrics=("metric/net_sales",), dimension="label/product_category", config={})
    summary, client, score = _run([_chat([_create(bar)], text="")], expected=_NONE)
    assert client.send_message.call_count == 1
    assert summary.best.evaluation.turn_completed is True
    assert summary.pass_at_k is True
    transcript = score.call_args.kwargs["actual_output"]
    assert "Assistant: [Chart shown without text: a bar_chart of metric/net_sales by product_category]" in transcript


def test_a_chart_without_prose_gets_a_reply_when_clustering_is_expected() -> None:
    """A plain scatter with only a follow-up chip asks the user; the simulated user answers it, chip included."""
    plain = [_create(_chart(config={}))]
    chip = {"followUpQuestion": "Cluster these customers into segments?"}
    summary, client, _ = _run([_chat(plain, text="", suggestions=chip), _chat(_pair())])
    assert client.send_message.call_count == 2
    assert summary.pass_at_k is True


def test_the_simulated_user_reads_the_follow_up_chip() -> None:
    chip = {"followUpQuestion": "Which customer field should I use?"}
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1"]
    client.send_message.side_effect = [_chat([], text="I can cluster customers.", suggestions=chip), _chat(_pair())]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_clustering_response", return_value="Customer ID.") as simulate,
    ):
        run_agentic_clustering(host="h", token="t", workspace_id="w", question="q", expected_output=_EXPECTED)
    assert "Which customer field should I use?" in simulate.call_args.args[0]


def test_a_previewed_saved_chart_without_prose_is_an_answer() -> None:
    """preview_existing_visualization shows a saved chart as a visualization part, with no adhoc chart built."""
    preview = _chat([], text="")
    preview.created_visualizations = CreatedVisualizations.model_validate(
        {
            "objects": [
                {
                    "id": "net-sales-by-category",
                    "title": "Net Sales by Category",
                    "type": "bar_chart",
                    "query": {"fields": {}},
                }
            ]
        }
    )
    summary, client, score = _run([preview], expected=_NONE)
    assert client.send_message.call_count == 1
    assert summary.best.evaluation.turn_completed is True
    assert (
        "[Chart shown without text: a bar_chart titled Net Sales by Category]"
        in score.call_args.kwargs["actual_output"]
    )


def test_the_unpersisted_chart_sentinel_is_not_a_shown_chart() -> None:
    sentinel = _chat([], text="")
    sentinel.created_visualizations = CreatedVisualizations.model_validate(
        {"objects": [{"id": ADHOC_VIZ_ID, "type": "bar_chart", "query": {"fields": {}}}]}
    )
    summary, _, _ = _run([sentinel], expected=_NONE)
    assert summary.best.evaluation.turn_completed is False


def test_the_loop_stops_at_max_iterations_without_clustering() -> None:
    summary, client, _ = _run([_chat([], text="Which one?")] * 3, max_iterations=3)
    assert client.send_message.call_count == 3
    assert summary.best.exit_reason is LoopExit.BUDGET_EXHAUSTED
    assert summary.pass_at_k is False


def test_a_chat_failure_keeps_what_its_partial_result_carried() -> None:
    """A turn that timed out after clustering still scores the clustering it streamed."""
    timeout = TurnTimeoutError("agent exceeded the turn budget", partial_result=_chat(_pair(), text=""))
    summary, _, _ = _run([timeout])
    run = summary.best
    assert run.exit_reason is LoopExit.AGENT_TIMEOUT
    assert run.evaluation.success is True
    assert run.evaluation.turn_completed is False


def test_the_simulated_user_needs_an_openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(OSError, match="OPENAI_API_KEY"):
        generate_simulated_clustering_response("Which label?", _EXPECTED)


def test_the_simulated_user_answers_through_gpt_4o_mini(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    completion = MagicMock()
    completion.choices = [MagicMock(message=MagicMock(content="Use customer ID."))]
    with patch("openai.OpenAI") as openai_client:
        openai_client.return_value.chat.completions.create.return_value = completion
        reply = generate_simulated_clustering_response("Which label?", _EXPECTED)
    assert reply == "Use customer ID."
    kwargs = openai_client.return_value.chat.completions.create.call_args.kwargs
    assert kwargs["model"] == "gpt-4o-mini"
    assert "Which label?" in kwargs["messages"][0]["content"]


def test_an_empty_response_ends_the_run() -> None:
    summary, client, _ = _run([_chat([], text="")])
    assert client.send_message.call_count == 1
    assert summary.best.exit_reason is LoopExit.AGENT_SILENT


def test_k_must_be_at_least_one() -> None:
    with pytest.raises(ValueError, match="k must be >= 1"):
        run_agentic_clustering(host="h", token="t", workspace_id="w", question="q", expected_output={}, k=0)


# ── evaluate_* wrapper ──────────────────────────────────────────────────────


def _evaluate_item(calls: list, expected: dict | None = None) -> AgenticEvalOutcome:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(calls)
    with patch(f"{_MODULE}.ChatClient", return_value=client):
        return evaluate_agentic_clustering(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Group customers into 4 segments by Net Sales and # of Orders.",
            expected_output=_EXPECTED if expected is None else expected,
        )


def test_detail_reports_what_was_clustered() -> None:
    outcome = _evaluate_item(_pair())
    assert outcome.detail["actual_chart_type"] == "scatter_chart"
    assert outcome.detail["actual_metrics"] == ["metric/net_sales", "metric/of_orders"]
    assert outcome.detail["actual_dimensions"] == ["customer_id"]
    assert outcome.detail["actual_clustering_amount"] == 5
    assert outcome.detail["cluster_count"] == 5
    assert outcome.detail["asserted"] == ["metrics", "dimension"]
    assert outcome.detail["exit_reason"] == "success"
    assert outcome.detail["simulated_replies"] == 0
    assert "latency_breakdown" in outcome.detail
    assert outcome.runs_passed == 1


def test_only_gated_checks_are_booleans_in_the_detail() -> None:
    """quality_score counts every boolean of the detail: one that is no check would skew it."""
    outcome = _evaluate_item(_pair())
    booleans = {key for key, value in outcome.detail.items() if isinstance(value, bool)}
    assert booleans == {
        "triggered",
        "executed",
        "success",
        "turn_completed",
        "scatter",
        "metrics_correct",
        "dimension_correct",
    }


def test_a_failed_run_names_its_failed_checks_and_judge_error() -> None:
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = [_chat(_pair()), _chat(_pair(chart_type="bar_chart"))]
    judge_down = __import__("openai").APIError("down", MagicMock(), body=None)
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", side_effect=[_PASS, judge_down]),
        pytest.raises(ClusteringAssertionError) as exc_info,
    ):
        evaluate_agentic_clustering(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Segment customers",
            expected_output={**_EXPECTED, "rubric": "Labels every cluster."},
            k=2,
            gate="power",
        )
    failed = exc_info.value.failed_runs
    assert failed is not None and len(failed) == 1
    assert [check["name"] for check in failed[0]["failed_checks"]] == ["clustering_scatter"]
    assert failed[0]["error"] is not None and "judge gave no verdict" in failed[0]["error"]


def test_the_wrong_count_raises_naming_what_was_clustered() -> None:
    with pytest.raises(ClusteringAssertionError) as exc_info:
        _evaluate_item(_pair(), {**_EXPECTED, "clustering_amount": 4})
    assert "clustering_amount_correct=False" in str(exc_info.value)
    assert "with 5 clusters" in str(exc_info.value)
    assert exc_info.value.runs_passed == 0


def test_the_message_names_the_configured_and_the_computed_count() -> None:
    with pytest.raises(ClusteringAssertionError) as exc_info:
        _evaluate_item(_pair(chart_type="bar_chart", config={"clustering_enabled": True}))
    assert "with no explicit clusters configured and 5 computed" in str(exc_info.value)
    with pytest.raises(ClusteringAssertionError) as exc_info:
        _evaluate_item([_create(_chart(chart_type="bar_chart")), _execute(result=_clusters(2))])
    assert "with 5 clusters configured and 2 computed" in str(exc_info.value)


def test_the_message_says_when_clustering_is_switched_off() -> None:
    drawn = _chart(config={"clustering_enabled": False, "clustering_amount": 5})
    with pytest.raises(ClusteringAssertionError) as exc_info:
        _evaluate_item([_create(drawn), _execute(result=_REFUSED_DISABLED)])
    assert "with clustering switched off and none computed" in str(exc_info.value)


def test_the_wrapper_refuses_a_bad_expectation_before_any_request() -> None:
    with patch(f"{_MODULE}.ChatClient") as client, pytest.raises(ValueError, match="unknown keys"):
        evaluate_agentic_clustering(host="h", token="t", workspace_id="w", question="q", expected_output={"x": 1})
    client.assert_not_called()


# ── Langfuse scoring ────────────────────────────────────────────────────────


class _FakeCtx:
    """Records what the deferred Langfuse block writes, without a Langfuse."""

    def __init__(self) -> None:
        self.scores: dict[str, float] = {}
        self.quality_call: dict = {}
        self.run_metadata: dict = {}

    def trace(self, _conversation_id: str) -> MagicMock:
        return MagicMock(latency=12.5, total_cost=0.042)

    @contextmanager
    def observe(self, _trace: object, _run_idx: int, *, conversation_id: str | None = None) -> Iterator[str]:
        yield "trace-id"

    def score(self, _tid: str, *, name: str, value: float, data_type: str, comment: str | None = None) -> None:
        self.scores[name] = value

    def quality(self, _tid: str, *, strict_checks: dict, latency_sec: float | None, cost_usd: float | None) -> None:
        self.quality_call = {"strict_checks": strict_checks, "latency_sec": latency_sec, "cost_usd": cost_usd}


def _scored(expected_output: dict, calls: list | None = None) -> _FakeCtx:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(calls if calls is not None else _pair())
    captured: dict = {}

    def _capture(_link: object, _identity: object, **kwargs: Any) -> None:
        captured.update(kwargs)

    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=_capture),
        patch(f"{_MODULE}.generate_simulated_clustering_response", return_value="Use customer ID."),
    ):
        try:
            evaluate_agentic_clustering(
                host="http://h",
                token="tok",
                workspace_id="ws1",
                question="Segment customers",
                expected_output=expected_output,
                langfuse=MagicMock(),
                dataset_item_id="ds-1",
            )
        except ClusteringAssertionError:
            pass  # scores are written before the pass@K raise, which is the point

    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    return ctx


def test_a_simulated_user_failure_is_a_harness_error_marked_in_langfuse() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([], text="Which customer field should I use?")
    captured: dict = {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_clustering_response", side_effect=RuntimeError("openai down")),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _link, _id, **kw: captured.update(kw)),
        pytest.raises(ClusteringAssertionError) as exc_info,
    ):
        evaluate_agentic_clustering(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Segment customers",
            expected_output=_EXPECTED,
            langfuse=MagicMock(),
            dataset_item_id="ds-1",
        )
    assert exc_info.value.harness_error is not None
    assert exc_info.value.detail["exit_reason"] == "simulated_user_failed"
    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    assert ctx.scores["eval_error"] == 1


def test_only_the_checks_the_fixture_pinned_are_scored() -> None:
    ctx = _scored({"metrics": ["metric/net_sales"]})
    assert ctx.scores["clustering_metrics_correct"] == 1.0
    assert "clustering_dimension_correct" not in ctx.scores
    assert "clustering_amount_correct" not in ctx.scores
    assert set(ctx.scores) >= {
        "clustering_triggered",
        "clustering_executed",
        "clustering_success",
        "clustering_scatter",
    }


def test_cost_is_reported_even_when_the_tool_was_never_reached() -> None:
    ctx = _scored(_EXPECTED, calls=[])
    assert ctx.quality_call["cost_usd"] == 0.042
    assert ctx.quality_call["latency_sec"] == 12.5
    assert ctx.scores["clustering_executed"] == 0.0


# ── check_answer ────────────────────────────────────────────────────────────


def _sizes(*sizes: int, total: int | None = None) -> str:
    clusters = [{"cluster_id": i, "size": size, "x_mean": 1.5, "y_mean": 2.5} for i, size in enumerate(sizes)]
    data: dict[str, Any] = {"clusters": clusters, "cluster_count": len(sizes)}
    if total is not None:
        data["total_points"] = total
    return json.dumps({"success": True, "data": data})


@pytest.mark.parametrize(
    "answer",
    [
        "Cluster 1 holds 745 customers, Cluster 2 has 325, then 98, 25 and 6.",
        "Segments: 1,199 customers in total; 745, 325, 98, 25 and 6 customers.",
        "The largest group is 62.1% of customers, then 27.1%, 8.2%, 2.1% and 0.50%.",
    ],
)
def test_an_answer_that_names_every_cluster_size_is_grounded(answer: str) -> None:
    grounded, detail = check_answer_grounded(json.loads(_sizes(745, 325, 98, 25, 6, total=1199)), answer)
    assert grounded is True, detail
    assert detail["missing"] == []


@pytest.mark.parametrize(
    ("answer", "missing"),
    [
        ("Cluster 1 holds 745 customers and Cluster 2 has 325.", [98, 25, 6]),
        ("The segments hold 700, 300, 100, 70 and 29 customers.", [745, 325, 98, 25, 6]),
        # A label names the cluster, not its size, and a decimal is no count.
        ("Segment 6 is small; Cluster 25 too. Averages: 98.5 and 745.2. Sizes 325.", [745, 98, 25, 6]),
    ],
)
def test_an_answer_that_leaves_out_or_invents_a_size_is_not_grounded(answer: str, missing: list[int]) -> None:
    grounded, detail = check_answer_grounded(json.loads(_sizes(745, 325, 98, 25, 6, total=1199)), answer)
    assert grounded is False
    assert detail["missing"] == missing


def test_a_share_is_read_against_all_points_when_the_tool_states_them() -> None:
    """Points the clustering left unassigned still count in the total the shares are of."""
    result = json.loads(_sizes(50, 30, total=100))
    assert check_answer_grounded(result, "The segments hold 50.0% and 30.0% of customers.")[0] is True
    assert check_answer_grounded(result, "The segments hold 62.5% and 37.5% of customers.")[0] is False


def test_a_share_is_read_against_the_sum_of_the_sizes_without_a_total() -> None:
    grounded, _ = check_answer_grounded(json.loads(_sizes(75, 25)), "Three quarters, 75%, and 25% of products.")
    assert grounded is True


def test_a_share_without_points_names_nothing() -> None:
    grounded, detail = check_answer_grounded(json.loads(_sizes(0, 0, total=0)), "Both hold 55% of nothing.")
    assert grounded is False
    assert detail["missing"] == [0, 0]


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (None, "no clustering ran"),
        ({"success": False, "error": "x"}, "no clustering ran"),
        ({"success": True, "data": None}, "no clustering ran"),
        ({"success": True, "data": {"clusters": "x"}}, "no cluster sizes"),
        ({"success": True, "data": {"clusters": [{"size": True}, "x"]}}, "no cluster sizes"),
    ],
)
def test_an_answer_cannot_be_grounded_without_cluster_sizes(result: object, reason: str) -> None:
    grounded, detail = check_answer_grounded(result, "745 customers")
    assert grounded is False
    assert reason in detail["reason"]


def test_check_answer_grades_the_last_answer_against_the_scored_clustering() -> None:
    events = [_create(_chart()), _execute(result=_sizes(745, 454))]
    expected = {**_EXPECTED, "check_answer": True}
    ok = _evaluate(events, expected, answer="One segment holds 745 customers, the other 454.")
    assert ok.answer_grounded is True
    assert ok.checks["clustering_answer_grounded"] is True
    invented = _evaluate(events, expected, answer="One segment holds 800 customers, the other 399.")
    assert invented.answer_grounded is False
    assert not invented.strict_pass
    assert invented.behaviour_detail["clustering_answer_grounded"]["missing"] == [745, 454]


def test_check_answer_is_not_graded_on_an_either_run_without_clusters() -> None:
    ev, _ = _judged([_create(_chart(config={}))], {**_EITHER, "check_answer": True})
    assert ev.expect_clustering is False
    assert "clustering_answer_grounded" not in ev.checks


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"check_answer": "yes"}, "check_answer must be true or false"),
        ({"expect_clustering": False, "rubric": "r", "check_answer": True}, "cannot pin \\['check_answer'\\]"),
    ],
)
def test_an_unusable_check_answer_is_refused(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


def test_check_answer_false_pins_nothing_on_an_item_that_expects_none() -> None:
    _validate_expectation({"expect_clustering": False, "rubric": "r", "check_answer": False})


# ── turns ───────────────────────────────────────────────────────────────────

_TURNS = {
    "first_turn": {"metrics": ["metric/net_sales", "metric/of_orders"]},
    "turns": ["Use 3 clusters instead."],
    "clustering_amount": 3,
}


def test_a_conversation_expectation_is_accepted() -> None:
    _validate_expectation(_TURNS)
    _validate_expectation(
        {
            "first_turn": {"expect_clustering": False},
            "turns": [{"message": "Now cluster them.", "expected": {"dimension": "label/customer_id"}}, "Use 3."],
            "metrics": ["metric/net_sales"],
        }
    )


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"first_turn": {"metrics": ["metric/a"]}}, "turns must be set too"),
        ({"turns": [], "first_turn": {"metrics": ["metric/a"]}}, "non-empty list"),
        ({"turns": "Use 3.", "first_turn": {"metrics": ["metric/a"]}}, "non-empty list"),
        ({"turns": [" "], "first_turn": {"metrics": ["metric/a"]}}, "empty message"),
        ({"turns": [3], "first_turn": {"metrics": ["metric/a"]}}, "a message or an object"),
        ({"turns": [{"message": "x", "reply": 1}], "first_turn": {"metrics": ["metric/a"]}}, "unknown keys"),
        ({"turns": [{"message": " "}], "first_turn": {"metrics": ["metric/a"]}}, "message must be a non-empty"),
        (
            {
                "turns": [{"message": "x", "expected": {"metrics": ["metric/a"]}}],
                "first_turn": {"metrics": ["metric/a"]},
            },
            "is the last turn",
        ),
        ({"turns": ["Use 3."]}, "needs first_turn"),
        ({"turns": ["a", "b"], "first_turn": {"metrics": ["metric/a"]}}, "turns\\[0\\] needs expected"),
        ({"turns": ["a"], "first_turn": {}}, "non-empty object"),
        ({"turns": ["a"], "first_turn": {"rubric": "r"}}, "a turn may state only"),
        ({"turns": ["a"], "first_turn": {"expect_clustering": "either"}}, "must be true or false"),
        ({"turns": ["a"], "first_turn": {"expect_clustering": False, "metrics": ["metric/a"]}}, "cannot pin"),
        ({"turns": ["a"], "first_turn": {"clustering_amount": 1}}, "first_turn.clustering_amount must be"),
        ({"turns": ["a"], "first_turn": {"metrics": ["label/a"]}}, "first_turn.metrics\\[0\\]"),
        (
            {"turns": ["a"], "first_turn": {"metrics": ["metric/a"]}, "expect_clustering": "either", "rubric": "r"},
            "single question, not turns",
        ),
    ],
)
def test_an_unusable_conversation_is_refused(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


def _plain_scatter(ref: str = "viz_1") -> MagicMock:
    return _create(_chart(config={}), ref)


def test_a_turn_is_scored_on_its_own_calls_and_knows_the_charts_of_earlier_turns() -> None:
    """B20: the second turn clusters a chart that the first one built."""
    first = [_plain_scatter("viz_1")]
    second = [_execute("viz_1", _REFUSED_DISABLED), _create(_chart(), "viz_2"), _execute("viz_2")]
    ok, detail = _turn_check({"metrics": ["metric/net_sales", "metric/of_orders"]}, first + second, 1, True)
    assert ok is True, detail
    ev = _evaluate(first + second, {"clustering_amount": 5}, start=1)
    assert ev.amount_correct is True
    assert ev.executed is True


def test_a_clustering_of_an_earlier_turn_does_not_count_for_a_later_one() -> None:
    events = [*_pair(), _plain_scatter("viz_2")]
    ok, detail = _turn_check({"metrics": ["metric/net_sales", "metric/of_orders"]}, events, 2, True)
    assert ok is False
    assert {"executed", "success"} <= set(detail["failed"])


def test_a_turn_that_expects_no_clustering_fails_when_its_chart_shows_clusters() -> None:
    plain_ok, _ = _turn_check({"expect_clustering": False}, [_plain_scatter()], 0, True)
    assert plain_ok is True
    clustered_ok, detail = _turn_check({"expect_clustering": False}, _pair(), 0, True)
    assert clustered_ok is False
    assert detail["clustering_shown"] is True
    unanswered_ok, _ = _turn_check({"expect_clustering": False}, [_plain_scatter()], 0, False)
    assert unanswered_ok is False


def test_a_turn_checks_its_pinned_content_and_filters() -> None:
    spec = {
        "clustering_amount": 3,
        "filters": [{"type": "attribute_filter", "using": "label/region", "include": ["West"]}],
    }
    ok, detail = _turn_check(spec, _pair(), 0, True)
    assert ok is False
    assert detail["failed"] == ["amount_correct", "filters_correct"]


def test_a_turn_on_a_chart_the_run_did_not_capture_is_a_harness_error() -> None:
    ok, detail = _turn_check({"metrics": ["metric/net_sales"]}, [_execute("viz_9")], 0, True)
    assert ok is False
    assert detail["harness_error"] == "execute_clustering ran on a chart this run did not capture"
    _, previewed = _turn_check({"metrics": ["metric/net_sales"]}, [_preview(), _execute("viz_9")], 0, True)
    assert "preview_existing_visualization" in previewed["harness_error"]


def test_failed_turns_fail_the_conversation() -> None:
    turns = [{"turn": 1, "message": "q", "ok": False, "failed": ["success"]}]
    ev = _evaluate(_pair(), {**_EXPECTED, **_TURNS, "clustering_amount": None}, turn_results=turns)
    assert ev.turns_correct is False
    assert ev.checks["clustering_turns_correct"] is False
    assert ev.behaviour_detail["clustering_turns_correct"]["first_failed_turn"] == 1


def test_a_turn_the_harness_could_not_check_leaves_the_turns_unscored() -> None:
    turns = [{"turn": 1, "message": "q", "ok": False, "failed": [], "harness_error": "lost chart"}]
    ev = _evaluate(_pair(), _EXPECTED, turn_results=turns)
    assert "clustering_turns_correct" in ev.unscored
    assert ev.judge_error == "lost chart"


def test_the_last_turn_is_scored_from_where_it_starts() -> None:
    """B21: the last turn must recluster with 3; the first turn's 5 clusters do not count for it."""
    events = [*_pair(), _create(_chart(config={"clustering_enabled": True, "clustering_amount": 3}), "viz_2")]
    ev = _evaluate(events, {"clustering_amount": 3}, start=2)
    assert ev.executed is False
    assert ev.amount_correct is True
    assert not ev.strict_pass


def test_the_plan_checks_every_turn_but_the_last_with_its_own_expectation() -> None:
    expected = {
        "first_turn": {"expect_clustering": False},
        "turns": [{"message": "Now cluster them.", "expected": {"clustering_amount": 4}}, "Use 3."],
        "clustering_amount": 3,
    }
    plan = _conversation_plan("Show the scatter.", expected)
    assert [turn.message for turn in plan] == ["Show the scatter.", "Now cluster them.", "Use 3."]
    assert [turn.waits for turn in plan] == ["chart", "clusters", "clusters"]
    assert plan[1].hints == {"clustering_amount": 4}
    assert plan[2].expected is None and plan[2].hints is expected
    # A turn that wants no clustering says so to the simulated user, who would otherwise let the agent choose.
    assert plan[0].hints == {
        "expect_clustering": False,
        "_user_hint": "for now you want only the chart, without clustering",
    }
    prompt = _build_clarification_prompt("Should I also cluster them?", plan[0].hints)
    assert "for now you want only the chart, without clustering" in prompt


def test_a_last_turn_that_wants_no_clustering_tells_the_simulated_user() -> None:
    expected = {"first_turn": {}, "turns": ["Which customer has the highest Net Sales?"], "expect_clustering": False}
    last = _conversation_plan("Cluster customers.", expected)[-1]
    assert last.waits == ""
    assert last.hints == {**expected, "_user_hint": "for now you want no clustering"}


def _turns_run(side_effect: list, expected: dict, *, max_iterations: int = 4, simulate: Any = None) -> tuple:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = side_effect
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(
            f"{_MODULE}.generate_simulated_clustering_response",
            **({"side_effect": simulate} if simulate is not None else {"return_value": "Customer ID."}),
        ) as simulated,
    ):
        summary = run_agentic_clustering(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Group customers by Net Sales and # of Orders.",
            expected_output=expected,
            max_iterations=max_iterations,
        )
    return summary, client, simulated


def test_a_conversation_runs_each_turn_and_scores_the_last_on_its_own_calls() -> None:
    """B21 done right: the first turn clusters with 5, the follow-up rebuilds the chart with 3."""
    three = _chart(config={"clustering_enabled": True, "clustering_amount": 3})
    summary, client, _ = _turns_run(
        [_chat(_pair()), _chat([_create(three, "viz_2"), _execute("viz_2", _clusters(3))])], _TURNS
    )
    assert [call.args[1] for call in client.send_message.call_args_list] == [
        "Group customers by Net Sales and # of Orders.",
        "Use 3 clusters instead.",
    ]
    ev = summary.best.evaluation
    assert ev.strict_pass, ev.checks
    assert ev.checks["clustering_turns_correct"] is True
    assert summary.best.exit_reason is LoopExit.SUCCESS


def test_a_follow_up_waits_for_its_own_clustering_after_a_question() -> None:
    """The first turn's clusters do not end the second turn: the agent asks first, then clusters with 3."""
    three = _chart(config={"clustering_enabled": True, "clustering_amount": 3})
    summary, client, _ = _turns_run(
        [
            _chat(_pair()),
            _chat([], text="Keep the same measures?"),
            _chat([_create(three, "viz_2"), _execute("viz_2", _clusters(3))]),
        ],
        _TURNS,
    )
    assert client.send_message.call_count == 3
    assert summary.best.simulated_replies == 1
    assert summary.best.evaluation.strict_pass, summary.best.evaluation.checks


def test_a_follow_up_that_reruns_the_old_chart_fails_the_last_turn() -> None:
    summary, _, _ = _turns_run([_chat(_pair()), _chat([_execute("viz_1")])], _TURNS)
    ev = summary.best.evaluation
    assert ev.amount_correct is False
    assert not ev.strict_pass


def test_a_turn_question_is_answered_from_that_turns_hints() -> None:
    summary, client, simulated = _turns_run(
        [
            _chat([], text="Which label?"),
            _chat(_pair()),
            _chat([_create(_chart(config={"clustering_amount": 3}), "viz_2"), _execute("viz_2")]),
        ],
        _TURNS,
    )
    assert simulated.call_args_list[0].args == ("Which label?", _TURNS["first_turn"])
    assert client.send_message.call_args_list[1].args[1] == "Customer ID."
    assert summary.best.simulated_replies == 1
    assert summary.best.evaluation.disambiguated is True


def test_a_turn_that_expects_no_clustering_takes_the_first_answer() -> None:
    expected = {
        "first_turn": {"expect_clustering": False},
        "turns": ["Now cluster these customers."],
        "metrics": ["metric/net_sales", "metric/of_orders"],
    }
    summary, client, _ = _turns_run([_chat([_plain_scatter()], text="Here is the scatter."), _chat(_pair())], expected)
    assert client.send_message.call_count == 2
    assert summary.best.evaluation.strict_pass, summary.best.evaluation.checks


def test_a_turn_cut_off_ends_the_conversation_and_fails_it() -> None:
    summary, client, _ = _turns_run([_chat([], text="Let me", ended=False)], _TURNS)
    assert client.send_message.call_count == 1
    ev = summary.best.evaluation
    assert ev.turn_completed is False
    assert ev.behaviour_detail["clustering_turns_correct"]["turns"][0]["ok"] is False
    assert summary.best.exit_reason is LoopExit.TURN_INCOMPLETE


def test_a_silent_turn_ends_the_conversation() -> None:
    summary, client, _ = _turns_run([_chat([], text="")], _TURNS)
    assert client.send_message.call_count == 1
    assert summary.best.exit_reason is LoopExit.AGENT_SILENT


def test_turns_not_reached_fail_and_the_last_turn_has_nothing_to_score() -> None:
    expected = {
        "first_turn": {"metrics": ["metric/net_sales", "metric/of_orders"]},
        "turns": [{"message": "Use 4.", "expected": {"clustering_amount": 4}}, "Use 3."],
        "clustering_amount": 3,
    }
    summary, _, _ = _turns_run([_chat([], text="", ended=False)], expected)
    turns = summary.best.evaluation.behaviour_detail["clustering_turns_correct"]["turns"]
    assert turns[1] == {"turn": 2, "message": "Use 4.", "ok": False, "reached": False}
    assert summary.best.evaluation.executed is False


def test_a_turn_out_of_replies_ends_the_conversation() -> None:
    summary, client, _ = _turns_run(
        [_chat([], text="Which label?"), _chat([], text="Which one?")], _TURNS, max_iterations=2
    )
    assert client.send_message.call_count == 2
    assert summary.best.exit_reason is LoopExit.BUDGET_EXHAUSTED
    assert not summary.best.evaluation.strict_pass


def test_a_chat_failure_in_a_turn_ends_the_conversation() -> None:
    error = TurnTimeoutError("slow", partial_result=_chat(_pair(), ended=False))
    summary, _, _ = _turns_run([error], _TURNS)
    assert summary.best.exit_reason is LoopExit.AGENT_TIMEOUT
    assert len(summary.best.tool_call_events) == 2
    assert summary.best.evaluation.turn_completed is False
    # The first turn's clusters are not the last turn's: the conversation never reached it.
    assert summary.best.evaluation.executed is False


def test_a_chat_failure_without_a_partial_result_ends_the_conversation() -> None:
    summary, _, _ = _turns_run([RuntimeError("boom")], _TURNS)
    assert summary.best.tool_call_events == []
    assert not summary.best.evaluation.strict_pass


def test_a_simulated_user_failure_in_a_turn_ends_the_conversation() -> None:
    summary, client, _ = _turns_run([_chat([], text="Which label?")], _TURNS, simulate=RuntimeError("openai down"))
    assert client.send_message.call_count == 1
    assert summary.best.exit_reason is LoopExit.SIMULATED_USER_FAILED


def test_the_wrapper_runs_a_conversation_item_turn_by_turn() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    three = _chart(config={"clustering_enabled": True, "clustering_amount": 3})
    client.send_message.side_effect = [
        _chat(_pair()),
        _chat([_create(three, "viz_2"), _execute("viz_2", _clusters(3))]),
    ]
    with patch(f"{_MODULE}.ChatClient", return_value=client):
        outcome = evaluate_agentic_clustering(
            host="h", token="t", workspace_id="w", question="Group customers.", expected_output=_TURNS
        )
    assert client.send_message.call_count == 2
    assert outcome.runs_passed == 1


def test_a_turn_that_expects_no_clustering_ignores_a_clustered_chart_of_an_earlier_turn() -> None:
    drawn = _create(_chart(config={"clustering_enabled": True, "clustering_amount": 4}), "viz_1")
    ok, detail = _turn_check({"expect_clustering": False}, [drawn, _plain_scatter("viz_2")], 1, True)
    assert ok is True, detail


def test_a_last_turn_without_a_chart_of_its_own_triggered_nothing() -> None:
    ev = _evaluate([_create(_chart(), "viz_1")], {"metrics": ["metric/net_sales"]}, start=1)
    assert ev.triggered is False


def test_a_turn_that_clusters_a_bar_chart_fails_the_scatter_check() -> None:
    ok, detail = _turn_check({}, [_create(_chart(chart_type="bar_chart")), _execute()], 0, True)
    assert ok is False
    assert detail["failed"] == ["scatter"]


def test_a_last_turn_that_only_talks_is_not_scored_on_the_first_turns_clusters() -> None:
    three = _chart(config={"clustering_enabled": True, "clustering_amount": 3})
    expected = {"first_turn": {"clustering_amount": 3}, "turns": ["How big is each segment?"], "clustering_amount": 3}
    summary, _, _ = _turns_run([_chat([_create(three), _execute(result=_clusters(3))]), _chat([])], expected)
    ev = summary.best.evaluation
    assert ev.checks["clustering_turns_correct"] is True
    assert ev.executed is False
    assert not ev.strict_pass


@pytest.mark.parametrize(
    ("sizes", "answer"),
    [
        ((500, 300, 200), "The segments hold 50%, 30% and 20% of customers."),
        ((50, 950), "A small segment of 5% and a large one of 95%."),
        ((745, 454), "The segments hold 62 percent and 38 percent of customers."),
        ((1199, 3), "The big segment has 1 199 customers, the small one 3."),
        ((745, 3), "Cluster 1, 745 customers; Cluster 2, 3 customers."),
    ],
)
def test_round_shares_spelled_percents_and_space_grouped_counts_are_read(sizes: tuple, answer: str) -> None:
    grounded, detail = check_answer_grounded(json.loads(_sizes(*sizes)), answer)
    assert grounded is True, detail


@pytest.mark.parametrize(
    "answer",
    [
        "I found 5 distinct product groups: 32, 25, 20 and 9 products.",
        "There are 5 main customer segments of 32, 25, 20 and 9 products.",
        "1. Premium: 32 products\n2. Core: 25\n3. Value: 20\n4) Niche: 9\n5. Long tail",
    ],
)
def test_a_number_of_described_groups_and_list_markers_name_no_size(answer: str) -> None:
    """Real replies credited the size 5 only through these: the check must miss it."""
    grounded, detail = check_answer_grounded(json.loads(_sizes(32, 25, 20, 9, 5)), answer)
    assert grounded is False
    assert detail["missing"] == [5]


def test_a_count_and_a_word_on_the_next_line_are_read_apart() -> None:
    grounded, detail = check_answer_grounded(json.loads(_sizes(745, 325)), "Segment A: 745\nSegment B: 325")
    assert grounded is True, detail


def test_a_hyphenated_size_before_a_segment_stays_a_size() -> None:
    grounded, detail = check_answer_grounded(
        json.loads(_sizes(745, 454)), "A 745-customer segment and a 454-customer segment."
    )
    assert grounded is True, detail


def test_sizes_written_as_words_are_not_read() -> None:
    grounded, detail = check_answer_grounded(json.loads(_sizes(745, 6)), "745 customers, and six VIP customers.")
    assert grounded is False
    assert detail["missing"] == [6]


def test_numbers_of_clusters_measures_labels_and_ordinals_are_no_sizes() -> None:
    answer = (
        "I grouped 20 countries into 5 clusters using 2 measures. Clusters 1 and 4 are the 3rd and 1st largest. "
        "#2 holds 8 countries."
    )
    grounded, detail = check_answer_grounded(json.loads(_sizes(8, 5, 4, 2, 1, total=20)), answer)
    assert grounded is False
    assert detail["named"] == [8]


def test_the_judge_of_a_conversation_is_told_about_clusters_an_earlier_turn_computed() -> None:
    expected = {
        "first_turn": {"metrics": ["metric/net_sales", "metric/of_orders"]},
        "turns": ["Which customer has the highest Net Sales?"],
        "expect_clustering": False,
        "rubric": "Names the customer.",
    }
    events = [*_pair(), _plain_scatter("viz_2")]
    with patch(f"{_MODULE}.score_run", return_value=_PASS) as score:
        _evaluate(events, expected, judge=MagicMock(), start=2)
    criteria = score.call_args.kwargs["expected_output"]
    assert "the clustering tool computed 5 clusters" in criteria
    assert criteria.endswith("Context: those clusters were computed in an earlier turn; the last turn computed none.")
    assert "because the clustering tool computed none" not in criteria


def test_the_judge_is_told_when_the_last_turn_drew_no_chart_after_an_earlier_clustering() -> None:
    """'Done, I removed the clusters.' with no tool call passes every deterministic check: only the judge sees it."""
    expected = {
        "first_turn": {"metrics": ["metric/net_sales", "metric/of_orders"]},
        "turns": ["Remove the clusters."],
        "expect_clustering": False,
        "rubric": "Shows the chart without clusters.",
    }
    with patch(f"{_MODULE}.score_run", return_value=_PASS) as score:
        _evaluate(_pair(), expected, judge=MagicMock(), start=2)
    assert score.call_args.kwargs["expected_output"].endswith(
        "computed in an earlier turn; the last turn computed none and drew no new chart."
    )


def test_the_judge_of_a_conversation_that_never_clustered_is_told_so() -> None:
    expected = {"first_turn": {"expect_clustering": False}, "turns": ["Cluster them."], "rubric": "Explains."}
    with patch(f"{_MODULE}.score_run", return_value=_PASS) as score:
        _evaluate([_plain_scatter("viz_1"), _plain_scatter("viz_2")], expected, judge=MagicMock(), start=1)
    assert "computed no clusters" in score.call_args.kwargs["expected_output"]


def test_a_turn_the_agent_failed_keeps_the_turns_graded_next_to_a_harness_gap() -> None:
    turns = [
        {"turn": 1, "message": "q", "ok": False, "failed": ["scatter"], "harness_error": "lost chart"},
        {"turn": 2, "message": "r", "ok": False, "failed": ["success"]},
    ]
    ev = _evaluate(_pair(), _EXPECTED, turn_results=turns)
    assert "clustering_turns_correct" not in ev.unscored
    assert ev.turns_correct is False
    assert ev.judge_error is None


def test_a_turn_whose_clustering_failed_is_the_agents_fault_on_any_chart() -> None:
    ok, detail = _turn_check({}, [_execute("viz_9", _REFUSED)], 0, True)
    assert ok is False
    assert "harness_error" not in detail


def test_a_turn_that_expects_no_clustering_needs_a_chart() -> None:
    ok, detail = _turn_check({"expect_clustering": False}, [], 0, True)
    assert ok is False
    assert detail["chart_created"] is False


def test_a_turn_that_expects_no_clustering_cannot_see_clusters_on_a_lost_chart() -> None:
    ok, detail = _turn_check({"expect_clustering": False}, [_plain_scatter(), _execute("viz_9")], 0, True)
    assert ok is False
    assert detail["harness_error"] == "execute_clustering ran on a chart this run did not capture"


def test_a_turn_that_expects_no_clustering_waits_for_its_chart() -> None:
    expected = {
        "first_turn": {"expect_clustering": False},
        "turns": ["Now cluster these customers."],
        "metrics": ["metric/net_sales", "metric/of_orders"],
    }
    summary, client, _ = _turns_run(
        [_chat([], text="Which label?"), _chat([_plain_scatter()], text="Here it is."), _chat(_pair())], expected
    )
    assert client.send_message.call_count == 3
    assert summary.best.evaluation.strict_pass, summary.best.evaluation.checks


def test_a_filter_error_in_a_turn_names_the_turn() -> None:
    expected = {"turns": ["a"], "first_turn": {"filters": [{"type": "date_filter", "using": "dataset/d"}]}}
    with pytest.raises(ValueError, match="^first_turn\\.filters"):
        _validate_expectation(expected)
