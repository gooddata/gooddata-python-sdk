# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""The opt-in expectation keys of agentic_anomaly_detection, and which chart a detection is scored on."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic.anomaly_detection import (
    AgenticAnomalySummary,
    AnomalyDetectionAssertionError,
    _build_clarification_prompt,
    _conversation_plan,
    _evaluate_run,
    _validate_expectation,
    evaluate_agentic_anomaly_detection,
    generate_simulated_anomaly_response,
    run_agentic_anomaly_detection,
)
from gooddata_eval.core.chat.sse_client import TurnTimeoutError
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import ChatResult

_MODULE = "gooddata_eval.core.agentic.anomaly_detection"
_ENABLED = {"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": "medium"}
_FURNITURE = {"type": "attribute_filter", "using": "label/product_category", "include": ["Furniture"]}


def _chart(
    *,
    metric: str = "metric/total_sales",
    dimension: str = "label/date.month",
    config: dict | None = None,
    filter_by: dict | None = None,
) -> dict:
    """A chart shaped like the ones the agent built for the anomaly items."""
    return {
        "type": "line_chart",
        "title": "Total Sales by month",
        "query": {
            "fields": {"d_month": {"using": dimension}, "m": {"using": metric}},
            "filter_by": filter_by or {},
        },
        "config": dict(_ENABLED) if config is None else config,
        "metrics": ["m"],
        "view_by": ["d_month"],
    }


def _tc(name: str, args: dict | None = None, result: Any = None) -> MagicMock:
    tc = MagicMock()
    tc.function_name = name
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.parsed_arguments = lambda a=args: a or {}
    raw = json.dumps(result) if isinstance(result, dict) else result
    tc.result = raw
    tc.parsed_result = lambda r=raw: json.loads(r) if r else None
    return tc


def _create(ref: str = "viz_1", **chart: Any) -> MagicMock:
    return _tc("create_adhoc_visualization", {"visualization": _chart(**chart)}, {"status": "success", "ref": ref})


def _detect(
    ref: str = "viz_1",
    periods: tuple[str, ...] = ("2023-02", "2025-09"),
    values: list[float] | None = None,
    *,
    success: bool = True,
) -> MagicMock:
    values = list(values) if values is not None else [5211009.19, 5780850.87][: len(periods)]
    if not success:
        failed = {"success": False, "data": None, "error": "Anomaly detection analyses exactly one metric."}
        return _tc("execute_anomaly_detection", {"visualization_ref": ref, "max_points": 200}, failed)
    result = {
        "success": True,
        "data": {
            "attribute": list(periods),
            "values": {"m": values},
            "measure_ids": ["m"],
            "points": [{"attribute": p, "m": v} for p, v in zip(periods, values, strict=True)],
            "point_count": len(periods),
            "truncated": False,
        },
        "error": None,
    }
    return _tc("execute_anomaly_detection", {"visualization_ref": ref, "max_points": 200}, result)


def _chat(tool_calls: list, text: str = "February 2023 at 5,211,009.19 stands out.", ended: bool = True) -> ChatResult:
    result = ChatResult.model_validate({"textResponse": text, "responseId": "resp-1"})
    result.stream_ended = ended
    result.turn_wall_clock_sec = 4.0
    result.tool_call_events = tool_calls
    return result


def _run(
    replies: list, expected: dict, *, judge: JudgeVerdict | None = None, sim: str = "Total Sales, monthly"
) -> tuple[AgenticAnomalySummary, MagicMock, MagicMock, MagicMock]:
    """One run of an item: ``replies`` are the agent's turns in order."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = replies
    verdict = judge or JudgeVerdict(passed=True, reasoning="meets the rubric")
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_anomaly_response", return_value=sim) as simulated,
        patch(f"{_MODULE}.LLMJudge", create=True),
        patch(f"{_MODULE}._judge", create=True, return_value=verdict) as judged,
    ):
        summary = run_agentic_anomaly_detection(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Find anomalies in Total Sales by month.",
            expected_output=expected,
        )
    return summary, client, simulated, judged


def _checks(replies: list, expected: dict, **kw: Any) -> dict[str, bool]:
    return _run(replies, expected, **kw)[0].best.evaluation.checks


# ── validation: an expectation the run cannot score is refused before any request ──


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"metric": "metric/total_sales", "granularty": "MONTH"}, "unknown keys"),
        ({"granularity": "FORTNIGHT"}, "granularity"),
        ({"metric": "total_sales"}, "metric"),
        ({"sensitivity": "extreme"}, "sensitivity"),
        ({"flagged_periods": "2023-02"}, "flagged_periods"),
        ({"expect_detection": False}, "rubric"),
        ({"expect_detection": False, "rubric": "r", "metric": "metric/total_sales"}, "cannot pin"),
        ({"expect_detection": "no"}, "expect_detection"),
        ({"expect_clarification": "yes"}, "expect_clarification"),
        ({"check_answer": True, "flagged_periods": [], "granularity": "MONTH"}, "check_answer"),
        ({"rubric": "  "}, "rubric"),
        ({"user_hint": ""}, "user_hint"),
        ({"filters": [{"type": "attribute_filter", "using": "product_category", "include": ["Furniture"]}]}, "using"),
        ({"turns": ["Any anomalies in this?"]}, "first_turn"),
    ],
)
def test_an_unusable_expectation_is_refused_before_any_request(expected: dict, message: str) -> None:
    client = MagicMock()
    with patch(f"{_MODULE}.ChatClient", return_value=client), pytest.raises(ValueError, match=message):
        run_agentic_anomaly_detection(host="h", token="t", workspace_id="w", question="q", expected_output=expected)
    client.send_message.assert_not_called()


def test_an_expectation_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(ValueError, match="must be an object"):
        evaluate_agentic_anomaly_detection(
            host="h", token="t", workspace_id="w", question="q", expected_output=["metric/total_sales"]
        )


def test_the_keys_the_wave_one_items_use_are_accepted() -> None:
    summary, *_ = _run(
        [_chat([_create(), _detect()])],
        {"metric": ["metric/net_sales", "metric/total_sales"], "granularity": "month", "period": "all time"},
    )
    assert summary.pass_at_k is True


# ── which chart a detection is scored on ──


def test_a_supporting_chart_after_the_detection_does_not_replace_the_detected_one() -> None:
    """The agent may draw a second chart to explain the anomaly; the detection still ran on the first."""
    replies = [_chat([_create("viz_1"), _detect("viz_1"), _create("viz_2", metric="metric/net_sales", config={})])]
    checks = _checks(replies, {"metric": "metric/total_sales"})
    assert checks["anomaly_executed"] is True
    assert checks["anomaly_metric_correct"] is True


def test_a_detection_naming_an_earlier_chart_is_scored_on_that_chart() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales"), _create("viz_2", metric="metric/total_sales")]),
        _chat([_detect("viz_1")]),
    ]
    checks = _checks(replies, {"metric": "metric/total_sales"})
    assert checks["anomaly_metric_correct"] is False


def test_a_chart_the_tool_rejected_is_not_the_one_scored() -> None:
    rejected = _tc(
        "create_adhoc_visualization",
        {"visualization": _chart(metric="metric/net_sales")},
        {"status": "error", "error": "two metrics"},
    )
    checks = _checks([_chat([_create("viz_1"), rejected, _detect("viz_1")])], {"metric": "metric/total_sales"})
    assert checks["anomaly_metric_correct"] is True


# ── process checks ──


def test_a_plain_chart_without_anomaly_config_is_not_a_triggered_detection() -> None:
    summary, *_ = _run([_chat([_create(config={})], text="Here is Total Sales by month.")] * 4, {})
    assert summary.best.evaluation.checks["anomaly_triggered"] is False


def test_a_chart_with_anomaly_detection_enabled_is_triggered_before_the_detection_runs() -> None:
    summary, *_ = _run([_chat([_create()], text="Building the chart.")] * 4, {})
    assert summary.best.evaluation.checks["anomaly_triggered"] is True


def test_a_detection_on_a_chart_without_anomaly_detection_enabled_fails() -> None:
    """The user sees a plain line: the chart draws no anomaly the answer talks about."""
    checks = _checks([_chat([_create(config={"anomaly_detection_enabled": None}), _detect()])], {})
    assert checks["anomaly_enabled"] is False


# ── sensitivity and flagged periods ──


@pytest.mark.parametrize(
    ("config", "passed"),
    [
        ({"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": "high"}, True),
        ({"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": "HIGH"}, True),
        ({"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": "medium"}, False),
        ({"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": None}, False),
    ],
)
def test_the_chart_must_carry_the_asked_sensitivity(config: dict, passed: bool) -> None:
    checks = _checks([_chat([_create(config=config), _detect()])], {"sensitivity": "high"})
    assert checks["anomaly_sensitivity_correct"] is passed


def test_an_unset_sensitivity_is_the_medium_default() -> None:
    config = {"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": None}
    checks = _checks([_chat([_create(config=config), _detect()])], {"sensitivity": "medium"})
    assert checks["anomaly_sensitivity_correct"] is True


def test_the_flagged_periods_must_be_the_ones_the_asked_sensitivity_flags() -> None:
    """A high-sensitivity question answered with the medium points: the config says high, the result does not."""
    config = {"anomaly_detection_enabled": True, "anomaly_detection_sensitivity": "high"}
    expected = {"sensitivity": "high", "flagged_periods": ["2021-10", "2023-02", "2025-09"], "granularity": "MONTH"}
    medium = _checks([_chat([_create(config=config), _detect(periods=("2023-02", "2025-09"))])], expected)
    assert medium["anomaly_sensitivity_correct"] is True
    assert medium["anomaly_flagged_periods_correct"] is False

    high = _detect(periods=("2025-09", "2021-10", "2023-02"), values=[5780850.87, 5942313.01, 5211009.19])
    assert _checks([_chat([_create(config=config), high])], expected)["anomaly_flagged_periods_correct"] is True


def test_no_flagged_period_is_a_result_an_item_can_pin() -> None:
    assert _checks([_chat([_create(), _detect(periods=())])], {"flagged_periods": [], "granularity": "MONTH"})[
        "anomaly_flagged_periods_correct"
    ]


# ── filters ──


def test_the_detected_chart_must_keep_the_asked_filter() -> None:
    expected = {"filters": [_FURNITURE]}
    furniture = {
        "f": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": ["Furniture"]}}
    }
    assert _checks([_chat([_create(filter_by=furniture), _detect()])], expected)["anomaly_filters_correct"] is True
    assert _checks([_chat([_create(), _detect()])], expected)["anomaly_filters_correct"] is False


# ── expect_detection: false ──


def test_an_answer_without_a_detection_passes_and_ends_at_the_first_answer() -> None:
    expected = {"expect_detection": False, "rubric": "Says there is no support ticket metric."}
    summary, client, simulated, _ = _run([_chat([], text="There is no support ticket metric.")], expected)
    checks = summary.best.evaluation.checks
    assert checks == {"anomaly_turn_completed": True, "anomaly_not_run": True, "anomaly_rubric": True}
    assert client.send_message.call_count == 1
    simulated.assert_not_called()


def test_a_detection_where_none_was_expected_fails() -> None:
    expected = {"expect_detection": False, "rubric": "Shows the chart only."}
    assert _checks([_chat([_create(), _detect()])], expected)["anomaly_not_run"] is False


def test_a_chart_with_anomaly_detection_enabled_counts_as_a_detection_shown() -> None:
    expected = {"expect_detection": False, "rubric": "Shows the chart only."}
    assert _checks([_chat([_create()], text="Here it is.")], expected)["anomaly_not_run"] is False


def test_a_plain_chart_is_not_a_detection() -> None:
    expected = {"expect_detection": False, "rubric": "Shows the chart only."}
    assert _checks([_chat([_create(config={})], text="Here it is.")], expected)["anomaly_not_run"] is True


# ── expect_clarification ──


def test_a_question_first_then_a_detection_passes_expect_clarification() -> None:
    replies = [_chat([], text="Which metric do you mean, Total Sales or Net Sales?"), _chat([_create(), _detect()])]
    checks = _checks(replies, {"expect_clarification": True})
    assert checks["anomaly_clarified"] is True
    assert checks["anomaly_executed"] is True


def test_a_detection_on_the_first_turn_fails_expect_clarification() -> None:
    assert _checks([_chat([_create(), _detect()])], {"expect_clarification": True})["anomaly_clarified"] is False


def test_a_detection_on_the_first_turn_passes_when_no_question_is_expected() -> None:
    assert _checks([_chat([_create(), _detect()])], {"expect_clarification": False})["anomaly_first_turn"] is True


def test_a_question_where_none_was_expected_fails() -> None:
    replies = [_chat([], text="Which metric do you mean?"), _chat([_create(), _detect()])]
    assert _checks(replies, {"expect_clarification": False})["anomaly_first_turn"] is False


# ── rubric ──


def test_a_failed_rubric_fails_the_run() -> None:
    verdict = JudgeVerdict(passed=False, reasoning="never says the split is unsupported")
    checks = _checks(
        [_chat([_create(), _detect()])], {"rubric": "Says a per-category split is not supported."}, judge=verdict
    )
    assert checks["anomaly_rubric"] is False


def test_a_judge_without_a_verdict_leaves_the_rubric_unscored() -> None:
    verdict = JudgeVerdict(passed=False, reasoning="", error="RateLimitError: slow down")
    summary, *_ = _run([_chat([_create(), _detect()])], {"rubric": "Names the flagged months."}, judge=verdict)
    ev = summary.best.evaluation
    assert "anomaly_rubric" in ev.unscored
    assert ev.judge_error is not None


def test_the_judge_reads_the_whole_conversation() -> None:
    replies = [_chat([], text="Which metric?"), _chat([_create(), _detect()], text="Feb 2023 stands out.")]
    _, _, _, judged = _run(replies, {"rubric": "Names the flagged months."}, sim="Total Sales")
    transcript = judged.call_args.args[3]
    assert [role for role, _ in transcript] == ["User", "Assistant", "User", "Assistant"]


# ── check_answer ──


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("The spike reached 5,211,009.19.", True),
        ("Total Sales jumped to 5.21M.", True),
        ("February 2023 stands out.", True),
        ("Sep 2025 was unusual.", True),
        ("2023-02 was unusual.", True),
        ("Sales look normal overall.", False),
        ("March 2024 stands out.", False),
    ],
)
def test_the_answer_must_name_a_flagged_point(answer: str, grounded: bool) -> None:
    checks = _checks([_chat([_create(), _detect()], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


def test_an_answer_cannot_be_grounded_on_a_detection_that_flagged_nothing() -> None:
    checks = _checks([_chat([_create(), _detect(periods=())], text="No anomaly found.")], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is False


# ── the simulated user ──


def test_the_simulated_user_names_one_metric_when_several_are_accepted() -> None:
    """Pasting the list made the agent build a two-metric chart, which the tool refuses."""
    prompt = _build_clarification_prompt("Which sales metric?", {"metric": ["metric/net_sales", "metric/total_sales"]})
    assert "metric/net_sales" in prompt
    assert "metric/total_sales" not in prompt
    assert "[" not in prompt


def test_the_simulated_user_is_given_the_items_hint() -> None:
    prompt = _build_clarification_prompt("By region?", {"user_hint": "one series in total, no split by region"})
    assert "one series in total, no split by region" in prompt


# ── turns ──

_TURNS = {
    "first_turn": {"expect_detection": False},
    "turns": ["Any anomalies in this?"],
    "metric": "metric/net_sales",
    "granularity": "MONTH",
}


def test_a_detection_on_the_chart_of_an_earlier_turn_passes() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is Net Sales by month."),
        _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")]),
    ]
    summary, client, *_ = _run(replies, _TURNS)
    assert summary.pass_at_k is True, summary.best.evaluation.checks
    assert client.send_message.call_args_list[1].args[1] == "Any anomalies in this?"


def test_a_last_turn_without_a_detection_fails() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is Net Sales by month."),
        _chat([], text="It looks smooth."),
        *[_chat([], text="Still smooth.")] * 3,
    ]
    assert _checks(replies, _TURNS)["anomaly_executed"] is False


def test_a_detection_in_a_turn_that_expected_none_fails_the_turns_check() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales"), _detect("viz_1")]),
        _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")]),
    ]
    assert _checks(replies, _TURNS)["anomaly_turns_correct"] is False


# ── published scores ──


class _FakeCtx:
    def __init__(self) -> None:
        self.scores: dict[str, float] = {}
        self.run_metadata: dict = {}

    def trace(self, _conversation_id: str) -> None:
        return None

    @contextmanager
    def observe(self, _trace: Any, _run_idx: int, *, conversation_id: str | None = None) -> Iterator[str]:
        yield "trace-id"

    def score(self, _tid: str, *, name: str, value: float, data_type: str, comment: str | None = None) -> None:
        self.scores[name] = value

    def quality(self, _tid: str, *, strict_checks: dict, latency_sec: Any, cost_usd: Any) -> None:
        pass


def _published(expected: dict, calls: list, text: str = "February 2023 stands out.") -> set[str]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(calls, text=text)
    captured: dict = {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _l, _i, **kw: captured.update(kw)),
        patch(f"{_MODULE}.LLMJudge", create=True),
        patch(f"{_MODULE}._judge", create=True, return_value=JudgeVerdict(passed=True, reasoning="ok")),
    ):
        try:
            evaluate_agentic_anomaly_detection(
                host="h",
                token="t",
                workspace_id="w",
                question="q",
                expected_output=expected,
                langfuse=MagicMock(),
                dataset_item_id="ds-1",
            )
        except AnomalyDetectionAssertionError:
            pass
    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    return {name for name in ctx.scores if name.startswith("anomaly_")}


_PROCESS = {"anomaly_triggered", "anomaly_executed", "anomaly_success", "anomaly_turn_completed", "anomaly_enabled"}


def test_an_item_without_opt_in_keys_publishes_the_process_checks_only() -> None:
    assert _published({}, [_create(), _detect()]) == _PROCESS


def test_each_opt_in_key_publishes_its_own_score() -> None:
    expected = {
        "sensitivity": "medium",
        "flagged_periods": ["2023-02", "2025-09"],
        "granularity": "MONTH",
        "rubric": "Names the flagged months.",
        "check_answer": True,
        "expect_clarification": False,
    }
    assert _published(expected, [_create(), _detect()]) == _PROCESS | {
        "anomaly_granularity_correct",
        "anomaly_sensitivity_correct",
        "anomaly_flagged_periods_correct",
        "anomaly_rubric",
        "anomaly_answer_grounded",
        "anomaly_first_turn",
    }


def test_an_item_that_expects_no_detection_publishes_no_detection_checks() -> None:
    expected = {"expect_detection": False, "rubric": "Says the metric does not exist."}
    assert _published(expected, [], text="There is no such metric.") == {
        "anomaly_turn_completed",
        "anomaly_not_run",
        "anomaly_rubric",
    }


# ── review fixes ──


def test_a_later_chart_that_draws_anomalies_replaces_the_detected_one_unscored() -> None:
    """The user sees anomalies on a chart no detection ran on."""
    replies = [_chat([_create("viz_1"), _detect("viz_1"), _create("viz_2", metric="metric/net_sales")])]
    checks = _checks(replies, {"metric": "metric/total_sales"})
    assert checks["anomaly_executed"] is False
    assert checks["anomaly_metric_correct"] is False


def test_a_failed_retry_does_not_replace_the_successful_detection() -> None:
    replies = [
        _chat([_create("viz_1"), _detect("viz_1"), _create("viz_2", config={}), _detect("viz_2", success=False)])
    ]
    checks = _checks(replies, {"flagged_periods": ["2023-02", "2025-09"], "granularity": "MONTH"})
    assert checks["anomaly_success"] is True
    assert checks["anomaly_flagged_periods_correct"] is True


def test_a_refused_detection_gets_a_simulated_reply() -> None:
    """The tool's error tells the agent to ask which metric; the run must answer that question."""
    replies = [
        _chat([_create("viz_1"), _detect("viz_1", success=False)], text="Which metric, Net Sales or Total Sales?"),
        _chat([_create("viz_2"), _detect("viz_2")]),
    ]
    summary, client, simulated, _ = _run(replies, {"metric": "metric/total_sales"})
    assert summary.pass_at_k is True
    assert client.send_message.call_count == 2
    simulated.assert_called_once()


@pytest.mark.parametrize(
    ("dimension", "periods", "answer", "grounded"),
    [
        ("label/date.week", ("2022-08",), "August 2022 looks unusual.", False),
        ("label/date.week", ("2022-08",), "Week 8 of 2022 looks unusual.", True),
        ("label/date.week", ("2022-08",), "2022-W08 looks unusual.", True),
        ("label/date.quarter", ("2022-3",), "Q3 2022 looks unusual.", True),
        ("label/date.year", ("2022",), "Sales in 2022 were normal; nothing stands out.", False),
    ],
)
def test_a_period_is_read_in_the_wording_of_its_granularity(
    dimension: str, periods: tuple[str, ...], answer: str, grounded: bool
) -> None:
    detect = _detect(periods=periods, values=[7.0])
    checks = _checks([_chat([_create(dimension=dimension), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


def test_a_last_turn_that_hides_the_anomalies_needs_a_chart_without_them() -> None:
    expected = {
        "first_turn": {"metric": "metric/total_sales"},
        "turns": ["Hide the anomaly markers."],
        "expect_detection": False,
        "rubric": "Shows the chart without anomaly markers.",
    }
    words_only = [_chat([_create(), _detect()]), _chat([], text="Done, the markers are hidden.")]
    assert _checks(words_only, expected)["anomaly_not_run"] is False
    redrawn = [_chat([_create(), _detect()]), _chat([_create("viz_2", config={})], text="Here it is without them.")]
    assert _checks(redrawn, expected)["anomaly_not_run"] is True


def test_a_turn_answered_with_a_chart_alone_is_complete() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text=""),
        _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")]),
    ]
    summary, client, *_ = _run(replies, _TURNS)
    assert client.send_message.call_count == 2
    assert summary.pass_at_k is True


def test_a_reply_cut_off_in_a_conversation_is_not_labelled_success() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is Net Sales by month."),
        _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")], ended=False),
    ]
    summary, *_ = _run(replies, _TURNS)
    assert summary.pass_at_k is False
    assert summary.best.exit_reason.value == "turn_incomplete"


def test_a_run_that_expects_no_detection_reports_no_disambiguation() -> None:
    """Every boolean in the detail counts in the quality score, so an unused one would lower it."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([], text="There is no such metric.")
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}._judge", return_value=JudgeVerdict(passed=True, reasoning="ok")),
    ):
        outcome = evaluate_agentic_anomaly_detection(
            host="h",
            token="t",
            workspace_id="w",
            question="q",
            expected_output={"expect_detection": False, "rubric": "Says the metric does not exist."},
        )
    booleans = {key for key, value in outcome.detail.items() if isinstance(value, bool)}
    assert booleans == {"turn_completed", "not_run", "rubric"}


def test_a_turn_that_asks_for_a_chart_answers_the_agents_question_first() -> None:
    """The agent may ask which date to chart by; the scripted next message must not answer that question."""
    replies = [
        _chat([], text="I found two month fields. Which date should the chart use?"),
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is Net Sales by month."),
        _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")]),
    ]
    summary, client, simulated, _ = _run(replies, _TURNS, sim="Use Date - Month/Year.")
    assert summary.pass_at_k is True, summary.best.evaluation.checks
    assert [call.args[1] for call in client.send_message.call_args_list][1:] == [
        "Use Date - Month/Year.",
        "Any anomalies in this?",
    ]
    simulated.assert_called_once()


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("The days are October 7, October 23 and November 1.", True),
        ("Unusual: Oct 7th.", True),
        ("Unusual: 7 October 2024.", True),
        ("October 2024 was unusual.", False),
        ("October 17 was unusual.", False),
        ("October 7, 2023 was unusual.", False),
    ],
)
def test_a_flagged_day_may_be_named_without_its_year(answer: str, grounded: bool) -> None:
    """Observed live for Q4 2024: the agent lists flagged days as "October 7, October 23, ..." with no year."""
    detect = _detect(periods=("2024-10-07",), values=[87157.77])
    checks = _checks([_chat([_create(dimension="label/date.day"), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


# ── second review round ──


def test_a_timed_out_last_turn_is_not_completed() -> None:
    timeout = TurnTimeoutError("agent exceeded the turn budget")
    timeout.partial_result = _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")])
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is Net Sales by month."),
        _chat([], text="Which sensitivity would you like?"),
        timeout,
    ]
    summary, *_ = _run(replies, _TURNS)
    assert summary.best.evaluation.checks["anomaly_turn_completed"] is False
    assert summary.pass_at_k is False


def test_a_refused_detection_on_a_newer_anomaly_chart_still_replaces_the_detected_one() -> None:
    replies = [
        _chat(
            [
                _create("viz_1"),
                _detect("viz_1"),
                _create("viz_2", metric="metric/net_sales"),
                _detect("viz_2", success=False),
            ]
        )
    ]
    summary, *_ = _run(replies + [_chat([], text="Which metric?")] * 3, {"metric": "metric/total_sales"})
    assert summary.best.evaluation.checks["anomaly_metric_correct"] is False


def test_the_simulated_user_of_a_chart_turn_is_told_to_want_the_chart_only() -> None:
    plan = _conversation_plan("Show Net Sales by month.", {**_TURNS, "period": "2024", "user_hint": "one series"})
    first = plan[0].hints
    assert first["period"] == "2024"
    assert "one series" in first["user_hint"]
    assert "without anomaly detection" in first["user_hint"]
    assert "without anomaly detection" not in _build_clarification_prompt("q", plan[-1].hints)


def test_a_chart_without_prose_does_not_complete_a_turn_that_waits_for_a_detection() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is Net Sales by month."),
        _chat([_create("viz_2", metric="metric/net_sales"), _detect("viz_2")], text=""),
    ]
    assert _checks(replies, _TURNS)["anomaly_turn_completed"] is False


def test_the_first_turn_that_missed_its_goal_labels_the_run() -> None:
    expected = {"first_turn": {"metric": "metric/net_sales"}, "turns": ["Now by week."], "metric": "metric/net_sales"}
    replies = [
        *[_chat([], text="Which date field?")] * 4,
        _chat([_create("viz_1", metric="metric/net_sales"), _detect("viz_1")]),
    ]
    summary, *_ = _run(replies, expected)
    assert summary.best.exit_reason.value == "budget_exhausted"


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("I analysed Total Sales from February 2023 to September 2025; no month stands out.", False),
        ("Between February 2023 and March 2023 nothing stood out.", False),
        ("From February 2023 – September 2025 the trend was steady.", False),
        ("February 2023 stands out, from a steady base.", True),
    ],
)
def test_a_period_named_only_as_a_bound_of_the_range_does_not_ground_the_answer(answer: str, grounded: bool) -> None:
    detect = _detect(periods=("2023-02",), values=[7.0])
    checks = _checks([_chat([_create(), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


# ── anomaly keys, clarification and range bounds ──


@pytest.mark.parametrize(
    ("config", "draws"),
    [
        ({"anomaly_detection_sensitivity": "high"}, True),
        ({"anomaly_detection_enabled": None, "anomaly_detection_color": "#ff0000"}, True),
        ({"anomaly_detection_enabled": False, "anomaly_detection_sensitivity": "high"}, False),
        ({"anomaly_detection_enabled": None, "anomaly_detection_sensitivity": None}, False),
    ],
)
def test_any_anomaly_key_turns_anomalies_on_unless_the_switch_is_false(config: dict, draws: bool) -> None:
    """The same rule as gen-ai's create_adhoc_visualization, whose chart the chat draws."""
    assert _checks([_chat([_create(config=config), _detect()])], {})["anomaly_enabled"] is draws
    expected = {"expect_detection": False, "rubric": "Shows the chart only."}
    assert _checks([_chat([_create(config=config)], text="Here it is.")], expected)["anomaly_not_run"] is not draws


def test_a_question_beside_a_chart_that_already_shows_anomalies_did_not_wait() -> None:
    replies = [_chat([_create()], text="Which metric do you mean, Total Sales or Net Sales?"), _chat([_detect()])]
    assert _checks(replies, {"expect_clarification": True})["anomaly_clarified"] is False


def test_a_question_asked_after_a_detection_is_not_a_clarification() -> None:
    replies = [_chat([_create(), _detect()], text="Should I also check Net Sales?")]
    assert _checks(replies, {"expect_clarification": True})["anomaly_clarified"] is False


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"flagged_periods": ["2023-Q1"], "granularity": "QUARTER"}, "as the tool writes them"),
        ({"flagged_periods": [" 2023-03"], "granularity": "MONTH"}, "as the tool writes them"),
        ({"flagged_periods": ["Mar 2023"], "granularity": "MONTH"}, "as the tool writes them"),
        ({"flagged_periods": ["2022-08"]}, "needs granularity"),
    ],
)
def test_flagged_periods_are_written_as_the_tool_writes_them(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        run_agentic_anomaly_detection(host="h", token="t", workspace_id="w", question="q", expected_output=expected)


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("I analysed revenue from January 2021 to March 2023; one spike stands out in July 2022.", False),
        ("Revenue was steady between January 2021 and March 2023.", False),
        ("From January 2021 – March 2023 the trend was steady.", False),
        ("February 2023 and March 2023 both stand out.", True),
        ("March 2023 — sales nearly doubled.", True),
        ("March 2023 - a sharp spike.", True),
        ("The spike came in March, 2023.", True),
        ("The spike came in March of 2023.", True),
    ],
)
def test_a_closing_bound_does_not_ground_and_a_dash_alone_is_no_range(answer: str, grounded: bool) -> None:
    detect = _detect(periods=("2023-03",), values=[7.0])
    checks = _checks([_chat([_create(), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


# ── validation of conversations ──


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"first_turn": {"metric": "metric/net_sales"}}, "turns must be set too"),
        ({"turns": "Any anomalies?", "first_turn": {"metric": "metric/net_sales"}}, "non-empty list"),
        ({"turns": ["x"], "first_turn": {"metric": "metric/net_sales"}, "expect_clarification": True}, "first_turn"),
        ({"turns": [" "], "first_turn": {"metric": "metric/net_sales"}}, "empty message"),
        ({"turns": [5], "first_turn": {"metric": "metric/net_sales"}}, "a message or an object"),
        ({"turns": [{"message": "x", "reply": "y"}], "first_turn": {"metric": "metric/net_sales"}}, "unknown keys"),
        ({"turns": [{"message": ""}], "first_turn": {"metric": "metric/net_sales"}}, "message must be"),
        (
            {"turns": [{"message": "x", "expected": {"metric": "metric/a"}}], "first_turn": {"metric": "metric/a"}},
            "last turn",
        ),
        ({"turns": ["x"], "first_turn": {"sensitivity": "high"}}, "a turn may state only"),
        ({"turns": ["x"], "first_turn": {"expect_detection": "no"}}, "expect_detection must be"),
        ({"turns": ["x"], "first_turn": {"expect_detection": False, "metric": "metric/a"}}, "cannot pin"),
        ({"turns": ["x"], "first_turn": {}}, "non-empty object"),
        ({"turns": ["x", "y"], "first_turn": {"metric": "metric/a"}}, "turns\\[0\\] needs expected"),
    ],
)
def test_a_conversation_the_run_cannot_check_is_refused(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        run_agentic_anomaly_detection(host="h", token="t", workspace_id="w", question="q", expected_output=expected)


# ── simulated user and judge plumbing ──


def test_the_simulated_user_is_told_the_sensitivity() -> None:
    assert "the sensitivity is low" in _build_clarification_prompt("Which sensitivity?", {"sensitivity": "low"})


def test_the_simulated_reply_comes_from_gpt_4o_mini(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    client = MagicMock()
    client.chat.completions.create.return_value.choices = [MagicMock(message=MagicMock(content="Net Sales"))]
    with patch("openai.OpenAI", return_value=client):
        assert generate_simulated_anomaly_response("Which metric?", {"metric": "metric/net_sales"}) == "Net Sales"
    assert client.chat.completions.create.call_args.kwargs["model"] == "gpt-4o-mini"


def test_the_simulated_reply_needs_an_openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(OSError, match="OPENAI_API_KEY"):
        generate_simulated_anomaly_response("Which metric?", {})


def test_a_rubric_without_a_judge_is_unscored() -> None:
    ev = _evaluate_run(_chart(), {"success": True, "data": {}}, {"rubric": "Names a month."}, True, judge=None)
    assert ev.unscored == ("anomaly_rubric",)
    assert ev.judge_error == "no judge to grade the rubric"


def test_an_answer_cannot_be_grounded_on_a_refused_detection() -> None:
    replies = [_chat([_create(), _detect(success=False)], text="February 2023 stands out.")] * 4
    checks = _checks(replies, {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is False


@pytest.mark.parametrize(
    ("dimension", "period", "answer", "grounded"),
    [
        ("label/date.quarter", "Q3-2022", "Q3-2022 looks unusual.", True),
        ("label/date.hour", "2024-10-07 14", "2024-10-07 14 looks unusual.", True),
    ],
)
def test_a_period_the_tool_writes_in_another_format_is_matched_as_written(
    dimension: str, period: str, answer: str, grounded: bool
) -> None:
    detect = _detect(periods=(period,), values=[7.0])
    checks = _checks([_chat([_create(dimension=dimension), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


# ── conversation loop ──


def test_a_turn_expectation_checks_its_granularity() -> None:
    expected = {
        "first_turn": {"metric": "metric/net_sales", "granularity": "MONTH"},
        "turns": ["Now by week."],
        "metric": "metric/net_sales",
    }
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", dimension="label/date.day"), _detect("viz_1")]),
        _chat([_create("viz_2", metric="metric/net_sales", dimension="label/date.week"), _detect("viz_2")]),
    ]
    summary, *_ = _run(replies, expected)
    turns = summary.best.evaluation.behaviour_detail["anomaly_turns_correct"]["turns"]
    assert turns[0]["failed"] == ["granularity_correct"]


def test_a_silent_reply_in_a_conversation_ends_it() -> None:
    replies = [
        _chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here is the chart."),
        _chat([], text=""),
    ]
    summary, client, *_ = _run(replies, _TURNS)
    assert summary.best.exit_reason.value == "agent_silent"
    assert client.send_message.call_count == 2


def test_a_conversation_whose_simulated_user_fails_stops_without_raising() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_chat([], text="Which date field?")]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_anomaly_response", side_effect=RuntimeError("openai down")),
    ):
        summary = run_agentic_anomaly_detection(
            host="h", token="t", workspace_id="w", question="Show Net Sales by month.", expected_output=_TURNS
        )
    assert summary.best.exit_reason.value == "simulated_user_failed"
    assert summary.pass_at_k is False


def test_a_conversation_that_never_reaches_its_last_turn_fails_every_later_turn() -> None:
    replies = [_chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here.", ended=False)]
    summary, client, *_ = _run(replies, _TURNS)
    ev = summary.best.evaluation
    assert client.send_message.call_count == 1
    assert ev.checks["anomaly_turns_correct"] is False
    assert ev.checks["anomaly_executed"] is False


def test_a_middle_turn_expectation_is_validated() -> None:
    expected = {
        "first_turn": {"metric": "metric/a"},
        "turns": [{"message": "x", "expected": {"sensitivity": "high"}}, "y"],
    }
    with pytest.raises(ValueError, match="turns\\[0\\].expected has unknown keys"):
        run_agentic_anomaly_detection(host="h", token="t", workspace_id="w", question="q", expected_output=expected)


def test_a_turn_the_conversation_never_reached_is_failed() -> None:
    expected = {
        "first_turn": {"expect_detection": False},
        "turns": [{"message": "Any anomalies in this?", "expected": {"metric": "metric/net_sales"}}, "Now by week."],
        "metric": "metric/net_sales",
    }
    replies = [_chat([_create("viz_1", metric="metric/net_sales", config={})], text="Here.", ended=False)]
    summary, *_ = _run(replies, expected)
    turns = summary.best.evaluation.behaviour_detail["anomaly_turns_correct"]["turns"]
    assert turns[1] == {"turn": 2, "message": "Any anomalies in this?", "ok": False, "reached": False}


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("Sales were flat until March 2023, when they spiked.", True),
        ("The spike points to March 2023.", True),
        ("Sales decreased — March 2023 was the low point.", True),
        ("In summary — March 2023 stands out.", True),
        ("March 2023 — 4500 orders above normal.", True),
        ("Between 2021 and 2023 there were spikes in May 2022 and March 2023.", True),
        ("Revenue was steady between Jan. 2021 and Mar. 2023.", False),
        ("I looked from Q1 2022 to March 2023; nothing stood out.", False),
    ],
)
def test_range_words_need_another_period_to_make_a_range(answer: str, grounded: bool) -> None:
    detect = _detect(periods=("2023-03",), values=[7.0])
    checks = _checks([_chat([_create(), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


@pytest.mark.parametrize(
    ("dimension", "period", "answer"),
    [
        ("label/date.quarter", "2021-1", "I analysed from Q1 2021 – Q4 2023; revenue was steady."),
        ("label/date.week", "2022-08", "I analysed from week 8 of 2022 to week 20 of 2022; nothing stood out."),
        ("label/date.day", "2024-10-07", "I looked from October 1 – October 7, 2024; nothing stood out."),
    ],
)
def test_a_quarter_week_or_day_range_bound_does_not_ground(dimension: str, period: str, answer: str) -> None:
    detect = _detect(periods=(period,), values=[7.0])
    checks = _checks([_chat([_create(dimension=dimension), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is False


@pytest.mark.parametrize(
    ("period", "granularity"),
    [("2023", "YEAR"), ("2023-3", "QUARTER"), ("2022-53", "WEEK"), ("2024-10-07", "DAY"), ("2024-10-07 14", "HOUR")],
)
def test_every_period_the_tool_writes_is_accepted(period: str, granularity: str) -> None:
    _validate_expectation({"flagged_periods": [period], "granularity": granularity})


@pytest.mark.parametrize(
    ("period", "granularity"),
    [
        ("2023-13", "MONTH"),
        ("2023-00", "MONTH"),
        ("2023-2", "MONTH"),
        ("2023", "MONTH"),
        ("2023-5", "QUARTER"),
        ("2023-03", "QUARTER"),
        ("2022-54", "WEEK"),
        ("2023-2-07", "DAY"),
        ("2024-10", "DAY"),
        ("2024-02-31", "DAY"),
        ("2024-10-07 24", "HOUR"),
        ("2024-10-07", "HOUR"),
    ],
)
def test_a_period_the_tool_never_writes_is_refused(period: str, granularity: str) -> None:
    with pytest.raises(ValueError, match="as the tool writes them"):
        _validate_expectation({"flagged_periods": [period], "granularity": granularity})


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("The spike was on 7 Oct. 2023.", False),
        ("The spike was on Oct 7. 2023.", False),
        ("The spike was on 7 Oct. 2024.", True),
        ("The spike was on Oct 7, 2024.", True),
        ("The spike was on 7 Oct.", True),
    ],
)
def test_a_day_written_with_another_year_after_an_abbreviation_does_not_ground(answer: str, grounded: bool) -> None:
    detect = _detect(periods=("2024-10-07",), values=[7.0])
    checks = _checks([_chat([_create(dimension="label/date.day"), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


@pytest.mark.parametrize(
    ("answer", "grounded"),
    [
        ("The detection flagged two months:\n- February 2023\n- March 2023", True),
        ("Here is what stands out in 2023\n- March 2023", True),
        ("Q4 2022 – March 2023 stands out.", False),
        ("March 2023 — 2000 orders above normal.", True),
        ("March 2023 – may reflect a promotion.", True),
        ("I analysed Q4 2022 – March 2023, without a word that opens the range.", False),
    ],
)
def test_a_dash_between_dated_periods_is_a_range_and_a_list_item_is_not(answer: str, grounded: bool) -> None:
    detect = _detect(periods=("2023-03",), values=[7.0])
    checks = _checks([_chat([_create(), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is grounded


def test_a_bulleted_list_grounds_every_flagged_month() -> None:
    detect = _detect(periods=("2023-02", "2023-03"), values=[7.0, 8.0])
    answer = "The detection flagged two months:\n- February 2023\n- March 2023"
    detail = _run([_chat([_create(), detect], text=answer)], {"check_answer": True})[0].best.evaluation.behaviour_detail
    assert detail["anomaly_answer_grounded"]["named_periods"] == ["2023-02", "2023-03"]


@pytest.mark.parametrize(
    "answer",
    [
        "I analysed January 2021 to March 2023; nothing unusual.",
        "Analysed: Jan 2021 – Mar 2023. One spike in July 2022.",
        "Total Sales, January 2021 – March 2023: nothing unusual.",
        "I analysed Q1 2022 to March 2023; nothing stood out.",
        "February 2023 – March 2023 shows a steady trend.",
    ],
)
def test_a_range_without_an_opening_word_still_has_bounds(answer: str) -> None:
    detect = _detect(periods=("2023-03", "2022-01", "2021-01", "2023-02"), values=[7.0, 8.0, 9.0, 6.0])
    checks = _checks([_chat([_create(), detect], text=answer)], {"check_answer": True})
    assert checks["anomaly_answer_grounded"] is False
