# (C) 2026 GoodData Corporation
"""The failing-runs head of an agentic failure message, and the per-run records it reads."""

import importlib
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic import metric_skill as metric_skill_mod
from gooddata_eval.core.agentic import visualization as agentic_visualization
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import (
    FailedCheck,
    failed_check_records,
    failing_runs_note,
    failure_head,
)
from gooddata_eval.core.agentic._outcome import RunLabels
from gooddata_eval.core.agentic.alert_skill import AlertEvaluation
from gooddata_eval.core.agentic.alert_skill import _failed_checks as alert_failed_checks
from gooddata_eval.core.agentic.anomaly_detection import AnomalyEvaluation
from gooddata_eval.core.agentic.anomaly_detection import _failed_checks as anomaly_failed_checks
from gooddata_eval.core.agentic.general_question import _failed_checks as general_question_failed_checks
from gooddata_eval.core.agentic.guardrail import _failed_checks as guardrail_failed_checks
from gooddata_eval.core.agentic.kda_skill import KdaEvaluation
from gooddata_eval.core.agentic.kda_skill import _failed_checks as kda_failed_checks
from gooddata_eval.core.agentic.metric_skill import MetricSkillAssertionError, evaluate_agentic_metric_skill
from gooddata_eval.core.agentic.visualization import VisualizationAssertionError, evaluate_agentic_visualization
from gooddata_eval.core.agentic.what_if import WhatIfEvaluation
from gooddata_eval.core.agentic.what_if import _failed_checks as what_if_failed_checks
from gooddata_eval.core.models import ChatResult, CreatedVisualization, LoopExit
from gooddata_eval.core.outcome import Outcome, classify_run

# ── the renderer ─────────────────────────────────────────────────────────────


def test_a_failed_check_records_only_what_the_kind_knows() -> None:
    assert FailedCheck("metric_correct").as_record() == {"name": "metric_correct"}
    assert FailedCheck("filters_correct", part="date", expected=[], actual=["MONTH -11..0"]).as_record() == {
        "name": "filters_correct",
        "part": "date",
        "expected": [],
        "actual": ["MONTH -11..0"],
    }
    # None is a real expected value, not "unknown".
    assert FailedCheck("x", expected=None).as_record() == {"name": "x", "expected": None}


def test_the_note_lists_each_failing_run_with_its_exit_and_failing_checks_only() -> None:
    failed_runs = [
        {
            "run_index": 2,
            "exit_reason": "success",
            "failed_checks": failed_check_records(
                [FailedCheck("filters_correct", part="date", expected=[], actual="MONTH -11..0")]
            ),
        },
        {"run_index": 3, "exit_reason": "budget_exhausted", "failed_checks": [{"name": "metric_correct"}]},
    ]

    note = failing_runs_note(failed_runs, 3)

    assert note == (
        "run 2/3 FAIL (loop exit: success): filters_correct[date: expected none, actual MONTH -11..0]; "
        "run 3/3 FAIL (loop exit: budget_exhausted): metric_correct"
    )


def test_the_head_starts_with_the_gate_note() -> None:
    gate_note = "Gate pass^3 failed: 2/3 runs passed — unstable, not a clean failure."
    failed_runs = [{"run_index": 2, "exit_reason": "success", "failed_checks": [{"name": "metric_correct"}]}]

    head = failure_head(gate_note, failed_runs, 3)

    assert head.startswith(gate_note)
    assert head.endswith("Failing runs: run 2/3 FAIL (loop exit: success): metric_correct.")


def test_the_head_is_the_gate_note_alone_without_failing_runs() -> None:
    assert failure_head("Gate pass@2 failed: 0/2 runs passed.", [], 2) == "Gate pass@2 failed: 0/2 runs passed."


def test_a_run_without_recorded_checks_says_so_and_a_kind_without_the_key_says_nothing() -> None:
    assert failing_runs_note([{"run_index": 1, "exit_reason": None, "failed_checks": []}], 1) == (
        "run 1/1 FAIL: no failing check recorded"
    )
    assert failing_runs_note([{"run_index": 1, "exit_reason": "agent_silent"}], 1) == (
        "run 1/1 FAIL (loop exit: agent_silent)"
    )


def test_an_errored_run_is_labelled_with_its_reason_and_still_lists_its_checks() -> None:
    record = {
        "run_index": 1,
        "exit_reason": "simulated_user_failed",
        "outcome": {"status": "error", "reason": "simulated_user_failed"},
        "failed_checks": [{"name": "metric_created"}],
    }
    assert failing_runs_note([record], 3) == "run 1/3 ERROR (simulated_user_failed): metric_created"


def test_an_errored_run_without_failed_checks_is_its_label_alone() -> None:
    record = {"run_index": 2, "outcome": {"status": "error", "reason": "judge_failed"}, "failed_checks": []}
    assert failing_runs_note([record], 3) == "run 2/3 ERROR (judge_failed)"


def _long_run(run_index: int) -> dict:
    checks = [{"name": f"check_{i}", "expected": "e" * 150, "actual": "a" * 150} for i in range(4)]
    return {"run_index": run_index, "exit_reason": "budget_exhausted", "failed_checks": checks}


def test_failing_runs_past_the_cap_are_counted_not_rendered() -> None:
    note = failing_runs_note([_long_run(i) for i in range(1, 6)], 5)
    assert len(note) < 2100
    assert note.startswith("run 1/5 FAIL (loop exit: budget_exhausted): check_0[")
    assert note.endswith("; 4 more failing run(s) in failed_runs")


def test_the_first_failing_run_is_shown_even_past_the_cap() -> None:
    record = {"run_index": 1, "failed_checks": [{"name": f"check_{i}", "actual": "a" * 150} for i in range(30)]}
    note = failing_runs_note([record], 1)
    assert note.startswith("run 1/1 FAIL: check_0[")
    assert note.endswith("...")
    assert len(note) == 2000


def test_a_long_value_is_cut_to_one_short_line() -> None:
    record = {"run_index": 1, "failed_checks": [{"name": "maql_correct", "actual": "SELECT\n" + "x" * 500}]}
    note = failing_runs_note([record], 1)
    assert "\n" not in note
    assert note.endswith("...]")
    assert len(note) < 250


# ── the records ──────────────────────────────────────────────────────────────


@dataclass
class _Run:
    ok: bool
    exit_reason: LoopExit = LoopExit.SUCCESS
    conversation_id: str = "c"
    tool_call_events: list = field(default_factory=list)


def test_every_failing_record_carries_its_exit_reason_and_failed_checks() -> None:
    runs = [_Run(True), _Run(False, LoopExit.BUDGET_EXHAUSTED)]

    records = build_failed_runs(
        runs,
        passed=lambda r: r.ok,
        detail=lambda r: {},
        failed_checks=lambda r: [{"name": "metric_correct"}],
    )

    assert len(records) == 1
    assert records[0]["run_index"] == 2
    assert records[0]["exit_reason"] == "budget_exhausted"
    assert records[0]["failed_checks"] == [{"name": "metric_correct"}]


def test_a_kind_that_names_no_checks_writes_no_failed_checks_key() -> None:
    records = build_failed_runs([object()], passed=lambda r: False, detail=lambda r: {})
    assert records[0]["exit_reason"] is None
    assert "failed_checks" not in records[0]


@dataclass
class _StrRun:
    exit_reason: str = "chat_error"


def test_a_string_exit_reason_gets_the_same_outcome_as_its_enum() -> None:
    # exit_reason and outcome must agree whether a kind records the member or its value.
    for exit_reason in (LoopExit.SIMULATED_USER_FAILED, "simulated_user_failed"):
        record = build_failed_runs([_StrRun(exit_reason)], passed=lambda r: False, detail=lambda r: {})[0]
        assert record["exit_reason"] == "simulated_user_failed"
        assert record["outcome"] == {"status": "error", "reason": "simulated_user_failed"}


@pytest.mark.parametrize(
    "exit_reason", [LoopExit.CHAT_ERROR, "chat_error", "budget_exhausted"], ids=["member", "value", "agent_exit"]
)
def test_a_chat_error_or_agent_exit_is_recorded_and_rendered_as_a_failure(exit_reason: LoopExit | str) -> None:
    records = build_failed_runs(
        [_StrRun(exit_reason)], passed=lambda r: False, detail=lambda r: {}, failed_checks=lambda r: []
    )

    value = LoopExit(exit_reason).value
    assert records[0]["exit_reason"] == value
    assert records[0]["outcome"] == {"status": "fail", "reason": value}
    assert failing_runs_note(records, 3) == f"run 1/3 FAIL (loop exit: {value}): no failing check recorded"


def test_a_simulated_user_failure_is_recorded_and_rendered_as_an_error() -> None:
    records = build_failed_runs(
        [_StrRun("simulated_user_failed")], passed=lambda r: False, detail=lambda r: {}, failed_checks=lambda r: []
    )

    assert records[0]["outcome"]["status"] == "error"
    assert failing_runs_note(records, 3) == "run 1/3 ERROR (simulated_user_failed)"


@dataclass
class _JudgedRun:
    judge_error: str | None
    exit_reason: str = "success"


def test_a_run_the_judge_could_not_grade_is_recorded_as_an_error() -> None:
    (record,) = build_failed_runs([_JudgedRun("empty body twice")], passed=lambda r: False, detail=lambda r: {})
    assert record["outcome"] == {"status": "error", "reason": "judge_failed"}


def test_a_labelled_kind_records_the_outcome_its_labels_give() -> None:
    """The labels decide both which runs are recorded and their outcome: a run whose judge broke
    after it failed a fixed check is labelled FAIL, and its record says so, judge_error or not."""
    runs = [_JudgedRun(None), _JudgedRun("empty body twice"), _JudgedRun(None, exit_reason="simulated_user_failed")]
    labels = RunLabels((Outcome.passed(), Outcome.failed("success"), Outcome.error("simulated_user_failed")))

    records = build_failed_runs(runs, labels=labels, detail=lambda r: {})

    assert [r["run_index"] for r in records] == [2, 3]
    assert records[0]["error"] == "empty body twice"
    assert records[0]["outcome"] == {"status": "fail", "reason": "success"}
    assert records[1]["outcome"] == {"status": "error", "reason": "simulated_user_failed"}


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"passed": lambda r: False, "labels": RunLabels((Outcome.failed(),))}],
    ids=["neither", "both"],
)
def test_failed_runs_take_exactly_one_of_labels_and_passed(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="exactly one"):
        build_failed_runs([_JudgedRun(None)], detail=lambda r: {}, **kwargs)


def test_failed_runs_refuse_labels_for_a_different_number_of_runs() -> None:
    with pytest.raises(ValueError, match="1 labels for 2 runs"):
        build_failed_runs([_JudgedRun(None)] * 2, labels=RunLabels((Outcome.failed(),)), detail=lambda r: {})


def test_a_failed_check_record_keeps_short_values_and_caps_long_ones() -> None:
    long_actual = {"filters": ["x" * 400]}
    records = build_failed_runs(
        [_StrRun("budget_exhausted")],
        passed=lambda r: False,
        detail=lambda r: {"actual": long_actual},
        failed_checks=lambda r: [
            {"name": "metrics_correct", "expected": ["metric/a"], "actual": ["metric/b"]},
            {"name": "filters_correct", "part": "attribute", "expected": [], "actual": long_actual},
        ],
    )

    short, long_check = records[0]["failed_checks"]
    assert short == {"name": "metrics_correct", "expected": ["metric/a"], "actual": ["metric/b"]}
    assert long_check["expected"] == []
    assert isinstance(long_check["actual"], str)
    assert len(long_check["actual"]) == 160
    assert long_check["actual"].endswith("...")
    # The run's detail keeps the whole value.
    assert records[0]["detail"]["actual"] == long_actual


def test_a_fail_run_names_its_loop_exit_as_its_reason() -> None:
    assert classify_run(LoopExit.SUCCESS, passed=False).reason == "success"


def test_a_metric_layout_failure_names_the_layout_problem_not_two_equal_sets() -> None:
    ev = MagicMock(
        scored_without_chart=False,
        visualization_created=True,
        cross_ref_valid=True,
        metrics_correct=False,
        expected_metric_uris={"metric/revenue"},
        actual_metric_uris={"metric/revenue"},
        metric_layout_problems=["metric/revenue is on the secondary axis"],
        dimensions_correct=True,
        filters_correct=True,
        sorts_correct=True,
        viz_type_hard=True,
        requires_execution=False,
        buckets_correct=None,
        answer_correct=None,
        format_correct=None,
        part_present=None,
    )
    run = MagicMock(eval_result=ev)

    assert agentic_visualization._failed_checks(run) == [
        {"name": "metrics_correct", "part": "layout", "actual": ["metric/revenue is on the secondary axis"]}
    ]


# ── visualization: a partial gate failure names the run that failed ──────────


def _viz(filter_by: dict | None = None) -> dict:
    return {
        "id": "v1",
        "type": "column_chart",
        "query": {
            "fields": {"m": {"using": "metric/revenue"}, "d": {"using": "label/date.quarter"}},
            "filter_by": filter_by or {},
        },
        "metrics": ["m"],
        "view_by": ["d"],
    }


def _viz_turn(filter_by: dict | None = None) -> ChatResult:
    return ChatResult.model_validate(
        {"createdVisualizations": {"objects": [_viz(filter_by)], "reasoning": ""}, "toolCallEvents": []}
    )


_LAST_YEAR = {"date": {"type": "date_filter", "using": "dataset/date", "granularity": "MONTH", "from": -11, "to": 0}}


def test_a_partial_visualization_failure_lists_the_failing_run_and_keeps_the_best_run_summary() -> None:
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2", "conv-3"]
    client.send_message.side_effect = [_viz_turn(), _viz_turn(_LAST_YEAR), _viz_turn()]

    with (
        patch.object(agentic_visualization, "ChatClient", return_value=client),
        pytest.raises(VisualizationAssertionError) as exc_info,
    ):
        evaluate_agentic_visualization(
            host="https://example.com",
            token="tok",
            workspace_id="ws",
            question="Show revenue by quarter",
            expected_outputs=[CreatedVisualization.model_validate(_viz())],
            k=3,
            gate="power",
        )

    message = str(exc_info.value)
    lines = message.splitlines()
    gate_line = next(line for line in lines if line.startswith("Gate pass^3 failed"))
    assert gate_line.startswith("Gate pass^3 failed: 2/3 runs passed — unstable, not a clean failure. Failing runs: ")
    assert "run 2/3 FAIL (loop exit: success): filters_correct[date: expected none, actual " in gate_line
    # Only the failing checks of the failing run, and no passing run.
    assert "metrics_correct" not in gate_line
    assert "run 1/3" not in gate_line
    assert "run 3/3" not in gate_line
    # The best-run summary that followed the gate note is still there, unchanged.
    assert lines[1] == "Agentic Visualization Assertion Failed! (Critical Mode)"
    assert "Strict Check Summary:" in message
    assert "  Filters Correct       : True\n" in message

    (record,) = exc_info.value.failed_runs
    assert record["run_index"] == 2
    assert record["exit_reason"] == "success"
    assert record["detail"]["exit_reason"] == "success"
    assert [c["name"] for c in record["failed_checks"]] == ["filters_correct"]
    assert record["failed_checks"][0]["part"] == "date"
    assert record["failed_checks"][0]["expected"] == []


# ── metric skill: same head, expected/actual MAQL of the failing run ─────────


def _metric_turn(maql: str) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": "done",
            "toolCallEvents": [
                {
                    "functionName": "create_metric",
                    "functionArguments": "{}",
                    "result": f'{{"data": {{"maql": "{maql}"}}}}',
                }
            ],
        }
    )


def test_a_partial_metric_failure_lists_the_failing_run_with_its_maql() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_metric_turn("SELECT {metric/foo}"), _metric_turn("SELECT {metric/bar}")]

    with (
        patch.object(metric_skill_mod, "ChatClient", return_value=client),
        pytest.raises(MetricSkillAssertionError) as exc_info,
    ):
        evaluate_agentic_metric_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create metric foo",
            expected_output={"maql": "SELECT {metric/foo}"},
            k=2,
            max_iterations=1,
            gate="power",
        )

    message = str(exc_info.value)
    assert message.startswith(
        "Metric skill assertion failed. Gate pass^2 failed: 1/2 runs passed — unstable, not a clean failure. "
        "Failing runs: run 2/2 FAIL (loop exit: success): "
        'maql_correct[expected ["SELECT {metric/foo}"], actual SELECT {metric/bar}].'
    )
    # The best run's summary follows the failing runs.
    assert "metric_created=True, maql_correct=True. Expected MAQL (candidates): 'SELECT {metric/foo}'." in message
    (record,) = exc_info.value.failed_runs
    assert record["exit_reason"] == "success"
    assert record["failed_checks"] == [
        {"name": "maql_correct", "expected": ["SELECT {metric/foo}"], "actual": "SELECT {metric/bar}"}
    ]


def test_a_run_that_created_no_metric_names_only_the_missing_metric() -> None:
    """Without a metric, maql_correct reads False only because there is no MAQL to compare."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = ChatResult.model_validate({"textResponse": "I cannot do that."})

    with (
        patch.object(metric_skill_mod, "ChatClient", return_value=client),
        pytest.raises(MetricSkillAssertionError) as exc_info,
    ):
        evaluate_agentic_metric_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create metric foo",
            expected_output={"maql": "SELECT {metric/foo}"},
            k=1,
            max_iterations=1,
            gate="power",
        )

    (record,) = exc_info.value.failed_runs
    assert record["failed_checks"] == [{"name": "metric_created", "expected": True, "actual": False}]
    assert "maql_correct[" not in str(exc_info.value)


@pytest.mark.parametrize("module_name", ["visualization", "alert_skill", "metric_skill", "dashboard_skill"])
def test_each_checked_kind_heads_its_message_through_the_shared_renderer(module_name: str) -> None:
    source = inspect.getsource(importlib.import_module(f"gooddata_eval.core.agentic.{module_name}"))
    assert "failure_message_head(gate, run_labels, runs_passed, failed_runs" in source
    assert "failed_checks=_failed_checks" in source


# ── the kinds that name their failing checks by name only ─────────────────────


def test_the_completion_kinds_name_exactly_the_checks_strict_pass_failed() -> None:
    kda = KdaEvaluation(triggered=True, executed=False, success=False, turn_completed=True)
    assert kda_failed_checks(SimpleNamespace(evaluation=kda)) == [{"name": "executed"}, {"name": "success"}]

    anomaly = AnomalyEvaluation(
        triggered=True,
        executed=True,
        success=True,
        turn_completed=True,
        metric_correct=False,
        granularity_correct=True,
    )
    assert anomaly_failed_checks(SimpleNamespace(evaluation=anomaly)) == [{"name": "metric_correct"}]
    assert not anomaly.strict_pass

    what_if = WhatIfEvaluation(
        triggered=True,
        executed=True,
        success=True,
        turn_completed=True,
        metric_correct=True,
        maql_correct=True,
        scenario_count_correct=True,
        baseline_correct=True,
    )
    assert what_if.strict_pass
    assert what_if_failed_checks(SimpleNamespace(evaluation=what_if)) == []


def _alert_evaluation(created: bool, **checks: bool) -> AlertEvaluation:
    fields = dict.fromkeys(
        (
            "operator_correct",
            "threshold_correct",
            "trigger_correct",
            "filters_correct",
            "metric_correct",
            "recipients_correct",
        ),
        created,
    )
    return AlertEvaluation(alert_created=created, **{**fields, **checks})


def test_an_alert_run_that_created_no_alert_names_only_the_missing_alert() -> None:
    """Every other alert check reads False when nothing was created; naming them all would
    report argument errors for an alert that does not exist."""
    run = SimpleNamespace(eval=_alert_evaluation(False, title_correct=False), harness_error=None)
    assert alert_failed_checks(run) == [{"name": "alert_created"}]


def test_an_alert_run_that_created_an_alert_names_each_check_it_failed() -> None:
    run = SimpleNamespace(
        eval=_alert_evaluation(True, threshold_correct=False, title_correct=False), harness_error=None
    )
    assert alert_failed_checks(run) == [{"name": "threshold_correct"}, {"name": "title_correct"}]


@pytest.mark.parametrize(
    ("failed_checks", "name"),
    [(general_question_failed_checks, "general_question_pass"), (guardrail_failed_checks, "guardrail_pass")],
)
def test_a_judged_kind_names_the_judges_reasoning_and_nothing_for_an_ungraded_run(
    failed_checks: Callable[[Any], list[dict]], name: str
) -> None:
    failed = SimpleNamespace(judge_error=None, passed=False, reasoning="answered a different question")
    assert failed_checks(failed) == [{"name": name, "part": "judge", "actual": "answered a different question"}]
    ungraded = SimpleNamespace(judge_error="empty body", passed=False, reasoning="")
    assert failed_checks(ungraded) == []
