# (C) 2026 GoodData Corporation
import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from gooddata_eval.core.evaluators import supported_test_kinds
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.models import ChatResult, DatasetItem
from gooddata_eval.core.runner import EvalReport, ItemReport, run_items


def _viz_obj():
    return {
        "id": "x",
        "type": "column_chart",
        "query": {
            "fields": {"m_rev": {"using": "metric/revenue"}, "d_q": {"using": "label/date.quarter"}},
            "filter_by": {},
        },
        "metrics": ["m_rev"],
        "view_by": ["d_q"],
    }


def _item():
    return DatasetItem(
        id="i1",
        dataset_name="d",
        test_kind="visualization",
        question="Show revenue by quarter",
        expected_output={"visualization": _viz_obj()},
    )


class _FakeBackend:
    def __init__(self, results):
        self._results = results
        self.calls = 0

    def ask(self, item: DatasetItem) -> ChatResult:
        r = self._results[min(self.calls, len(self._results) - 1)]
        self.calls += 1
        return r


def _chat_with(viz_obj) -> ChatResult:
    return ChatResult.model_validate({"createdVisualizations": {"objects": [viz_obj], "reasoning": ""}})


def _empty_chat() -> ChatResult:
    return ChatResult.model_validate({"textResponse": "which metric?"})


def test_run_items_pass_at_k_true_if_any_run_passes():
    backend = _FakeBackend([_empty_chat(), _chat_with(_viz_obj())])  # run0 fails, run1 passes
    report = run_items([_item()], backend, runs=2)
    assert report.total == 1
    assert report.passed == 1
    assert report.items[0].pass_at_k is True
    assert backend.calls == 2


def test_run_items_stamps_when_the_run_started() -> None:
    before = datetime.now(UTC)
    report = run_items([_item()], _FakeBackend([_chat_with(_viz_obj())]), runs=1)
    after = datetime.now(UTC)
    assert report.started_at is not None
    assert report.started_at.tzinfo is not None
    assert before <= report.started_at <= after


def test_run_items_marks_unsupported_test_kind_skipped():
    item = DatasetItem(id="s1", dataset_name="d", test_kind="unknown_kind", question="q", expected_output={})
    backend = _FakeBackend([_empty_chat()])
    report = run_items([item], backend, runs=1)
    assert report.skipped == 1
    assert report.items[0].skipped is True
    assert backend.calls == 0


def test_run_items_records_agent_error_without_passing():
    class _BoomBackend:
        def ask(self, item: DatasetItem) -> ChatResult:
            raise RuntimeError("network down")

    report = run_items([_item()], _BoomBackend(), runs=1)
    assert report.errored == 1
    assert report.items[0].pass_at_k is False
    assert "network down" in report.items[0].error


def test_run_items_invokes_progress_callbacks():
    backend = _FakeBackend([_chat_with(_viz_obj())])
    starts: list[tuple] = []
    dones: list[tuple] = []
    report = run_items(
        [_item()],
        backend,
        runs=1,
        on_item_start=lambda i, n, item: starts.append((i, n, item.id)),
        on_item_done=lambda i, n, r: dones.append((i, n, r.id, r.pass_at_k)),
    )
    assert report.total == 1
    assert starts == [(1, 1, "i1")]
    assert dones == [(1, 1, "i1", True)]


def test_run_items_reports_latency_and_per_run_callback():
    backend = _FakeBackend([_empty_chat(), _chat_with(_viz_obj())])  # run0 fail, run1 pass
    runs_seen: list[tuple] = []
    report = run_items(
        [_item()],
        backend,
        runs=2,
        on_run_done=lambda i, n, r, rt, passed, lat: runs_seen.append((i, n, r, rt, passed)),
    )
    item = report.items[0]
    assert item.runs == 2
    assert item.latency_s >= 0.0
    assert report.latency_s == item.latency_s
    assert [s[:4] for s in runs_seen] == [(1, 1, 1, 2), (1, 1, 2, 2)]
    assert [s[4] for s in runs_seen] == [False, True]


def test_run_items_takes_reading_a_retried_conversation_out_of_the_run_s_latency():
    chat = _chat_with(_viz_obj())
    # The run itself takes well under a second, so a 1000 s read taken out once leaves about -1000 s.
    chat.failed_attempts_read_s = 1000.0
    report = run_items([_item()], _FakeBackend([chat]), runs=1)
    assert report.items[0].run_latencies_s[0] == pytest.approx(-1000.0, abs=1.0)


def test_run_items_routes_all_supported_kinds():
    expected_kinds = {
        "visualization",
        "metric_skill",
        "alert_skill",
        "search_tool",
        "general_question",
        "guardrail",
        "dashboard_summary",
        "knowledge_question",
        "document_takeaway",
        "catalog_metadata",
        "semantic_search",
    }
    assert expected_kinds == supported_test_kinds()


def test_run_items_invokes_langfuse_callback_for_non_skipped_items():
    backend = _FakeBackend([_chat_with(_viz_obj())])
    langfuse_calls: list[tuple] = []
    run_items(
        [_item()],
        backend,
        runs=1,
        on_langfuse_item_done=lambda idx, total, r: langfuse_calls.append((idx, total, r.id)),
    )
    assert langfuse_calls == [(1, 1, "i1")]


def test_run_items_does_not_invoke_langfuse_callback_for_skipped_items():
    item = DatasetItem(id="s1", dataset_name="d", test_kind="unknown_kind", question="q", expected_output={})
    langfuse_calls: list = []
    run_items(
        [item],
        _FakeBackend([_empty_chat()]),
        runs=1,
        on_langfuse_item_done=lambda idx, total, r: langfuse_calls.append(r.id),
    )
    assert langfuse_calls == []


def test_run_items_concurrency_produces_all_results_in_order():
    """With concurrency > 1 all items still appear in input order."""
    items = [
        DatasetItem(
            id=f"item-{i}",
            dataset_name="d",
            test_kind="visualization",
            question=f"q{i}",
            expected_output={"visualization": _viz_obj()},
        )
        for i in range(6)
    ]
    backend = _FakeBackend([_chat_with(_viz_obj())] * 6)
    report = run_items(items, backend, runs=1, concurrency=3)
    assert report.total == 6
    assert [r.id for r in report.items] == [f"item-{i}" for i in range(6)]
    assert all(r.pass_at_k for r in report.items)


def test_run_items_concurrency_1_and_sequential_produce_same_results():
    """concurrency=1 and the default sequential path give identical reports."""
    items = [
        DatasetItem(
            id=f"i{i}",
            dataset_name="d",
            test_kind="visualization",
            question="q",
            expected_output={"visualization": _viz_obj()},
        )
        for i in range(4)
    ]
    backend_a = _FakeBackend([_chat_with(_viz_obj())] * 4)
    backend_b = _FakeBackend([_chat_with(_viz_obj())] * 4)
    report_seq = run_items(items, backend_a, runs=1)
    report_par = run_items(items, backend_b, runs=1, concurrency=1)
    assert [r.id for r in report_seq.items] == [r.id for r in report_par.items]
    assert [r.pass_at_k for r in report_seq.items] == [r.pass_at_k for r in report_par.items]


def test_run_items_concurrency_errored_item_does_not_crash_pool():
    """An errored item is recorded but does not abort a concurrent run."""

    class _BoomBackend:
        def ask(self, question: str) -> ChatResult:
            raise RuntimeError("agent down")

    items = [
        DatasetItem(
            id=f"e{i}",
            dataset_name="d",
            test_kind="visualization",
            question="q",
            expected_output={"visualization": _viz_obj()},
        )
        for i in range(4)
    ]
    report = run_items(items, _BoomBackend(), runs=1, concurrency=3)
    assert report.total == 4
    assert report.errored == 4
    assert [r.id for r in report.items] == [f"e{i}" for i in range(4)]


def test_run_items_concurrency_callbacks_fire_for_all_items():
    """on_item_done is called exactly once per item under concurrency > 1."""
    backend = _FakeBackend([_chat_with(_viz_obj())] * 5)
    lock = threading.Lock()
    done_ids: list = []

    def on_done(index: int, total: int, report: ItemReport) -> None:
        with lock:
            done_ids.append(report.id)

    items = [
        DatasetItem(
            id=f"c{i}",
            dataset_name="d",
            test_kind="visualization",
            question="q",
            expected_output={"visualization": _viz_obj()},
        )
        for i in range(5)
    ]
    run_items(items, backend, runs=1, concurrency=3, on_item_done=on_done)
    assert sorted(done_ids) == [f"c{i}" for i in range(5)]


def test_run_items_error_report_includes_conversation_id():
    """When an exception has a conversation_id, it appears in the error report."""

    class _ConvIdBackend:
        def ask(self, item: DatasetItem) -> ChatResult:
            exc = RuntimeError("agent error")
            exc.conversation_id = "conv-xyz"  # type: ignore[attr-defined]
            raise exc

    report = run_items([_item()], _ConvIdBackend(), runs=1)
    assert report.errored == 1
    assert "conversation_id=conv-xyz" in report.items[0].error


def test_run_items_error_report_omits_conversation_id_when_absent():
    """When no conversation_id is set, the error string has no bracket suffix."""

    class _PlainBackend:
        def ask(self, item: DatasetItem) -> ChatResult:
            raise RuntimeError("plain error")

    report = run_items([_item()], _PlainBackend(), runs=1)
    assert "conversation_id" not in report.items[0].error


def test_run_items_carries_reasoning_steps_from_chat_result():
    """reasoning_steps from the ChatResult surfaces on the item report, same as conversation_id."""

    class _ReasoningBackend:
        def ask(self, item: DatasetItem) -> ChatResult:
            return ChatResult.model_validate(
                {"textResponse": "which metric?", "reasoningSteps": ["step one", "step two"]}
            )

    report = run_items([_item()], _ReasoningBackend(), runs=1)
    assert report.items[0].reasoning_steps == ["step one", "step two"]


def test_run_items_reasoning_steps_empty_when_chat_result_has_none():
    backend = _FakeBackend([_empty_chat()])
    report = run_items([_item()], backend, runs=1)
    assert report.items[0].reasoning_steps == []


def test_run_items_reasoning_steps_come_from_the_best_run_not_the_last_one():
    """reasoning_steps (and any latency_breakdown inside best_detail) must describe the
    SAME run -- otherwise the .reasoning.json sidecar and detail.latency_breakdown can
    each be narrating a different attempt whenever the best-ranked run isn't the last one.
    """

    class _BestIsFirstBackend:
        def __init__(self):
            self.calls = 0

        def ask(self, item: DatasetItem) -> ChatResult:
            self.calls += 1
            if self.calls == 1:  # passes -- this becomes `best`
                return ChatResult.model_validate(
                    {
                        "createdVisualizations": {"objects": [_viz_obj()], "reasoning": ""},
                        "reasoningSteps": ["run 1: correct approach"],
                    }
                )
            # run 2 fails, runs last -- must NOT overwrite reasoning_steps from run 1
            return ChatResult.model_validate({"textResponse": "which metric?", "reasoningSteps": ["run 2: gave up"]})

    report = run_items([_item()], _BestIsFirstBackend(), runs=2)
    assert report.items[0].pass_at_k is True
    assert report.items[0].reasoning_steps == ["run 1: correct approach"]


def test_run_items_best_run_latency_s_is_not_the_cross_run_average():
    """best_run_latency_s is the SPECIFIC latency of the run behind best_detail --
    avg_latency_s (a mean across all K runs) is not a fair number to check a
    detail.latency_breakdown against once runs > 1, since it may describe a run other
    than the mean.
    """

    class _SlowBackend:
        def __init__(self):
            self.calls = 0

        def ask(self, item: DatasetItem) -> ChatResult:
            self.calls += 1
            if self.calls == 1:
                time.sleep(0.02)  # the slower run -- passes, becomes `best`
                return ChatResult.model_validate({"createdVisualizations": {"objects": [_viz_obj()], "reasoning": ""}})
            return _empty_chat()  # fast, fails

    report = run_items([_item()], _SlowBackend(), runs=2)
    item = report.items[0]
    assert item.best_run_latency_s is not None
    assert item.best_run_latency_s < item.latency_s  # it's one run's share, not the total
    assert item.best_run_latency_s != item.avg_latency_s  # and not the cross-run mean either


def test_run_items_reasoning_steps_keeps_earlier_run_when_later_run_is_empty():
    """A later run with no reasoning events must not clobber an earlier run's steps (runner.py:120's `or`)."""

    class _MixedReasoningBackend:
        def __init__(self):
            self.calls = 0

        def ask(self, item: DatasetItem) -> ChatResult:
            self.calls += 1
            steps = ["step one", "step two"] if self.calls == 1 else []
            return ChatResult.model_validate({"textResponse": "answer", "reasoningSteps": steps})

    report = run_items([_item()], _MixedReasoningBackend(), runs=2)
    assert report.items[0].reasoning_steps == ["step one", "step two"]


def test_run_items_callback_exception_is_logged_not_swallowed(capsys):
    """A raising callback prints a traceback to stderr but the run continues."""
    backend = _FakeBackend([_chat_with(_viz_obj())] * 2)
    items = [
        DatasetItem(
            id=f"x{i}",
            dataset_name="d",
            test_kind="visualization",
            question="q",
            expected_output={"visualization": _viz_obj()},
        )
        for i in range(2)
    ]

    def bad_callback(index, total, report):
        raise RuntimeError("callback bug")

    result = run_items(items, backend, runs=1, on_item_done=bad_callback)
    assert result.total == 2  # run did not abort
    err = capsys.readouterr().err
    assert "RuntimeError" in err or "callback bug" in err  # traceback was printed


# --- an ungraded run is excluded from pass@K, and only an item with no graded run errors ---


class _ScriptedEvaluator:
    test_kind = "visualization"

    def __init__(self, evaluations):
        self._evaluations = iter(evaluations)

    def evaluate(self, item, chat_result) -> ItemEvaluation:
        return next(self._evaluations)


def _graded(passed: bool) -> ItemEvaluation:
    return ItemEvaluation(passed=passed, rank_key=(int(passed),), detail={"judge_passed": passed})


def _ungraded() -> ItemEvaluation:
    return ItemEvaluation(passed=False, rank_key=(-1,), detail={"judge_error": "empty body"}, error="empty body")


def _run_scripted(evaluations, runs: int):
    backend = _FakeBackend([_empty_chat()])
    with patch("gooddata_eval.core.runner.get_evaluator", return_value=_ScriptedEvaluator(evaluations)):
        report = run_items([_item()], backend, runs=runs)
    return report, backend


def test_one_ungraded_run_does_not_error_an_item_whose_other_run_passed():
    report, backend = _run_scripted([_graded(True), _ungraded()], runs=2)

    item = report.items[0]
    assert backend.calls == 2, "the run after the judge fault was abandoned"
    assert item.error is None
    assert item.pass_at_k is True
    assert (item.runs, item.runs_passed, item.runs_ungraded) == (2, 1, 1)
    assert item.pass_power_k is False, "a run nobody graded leaves 'all K passed' unverified"
    assert (report.passed, report.errored) == (1, 0)


def test_an_item_with_no_graded_run_errors_only_after_all_its_runs():
    report, backend = _run_scripted([_ungraded(), _ungraded()], runs=2)

    item = report.items[0]
    assert backend.calls == 2
    assert item.error is not None and item.error.startswith("JudgeResponseError")
    assert item.pass_at_k is False
    assert (item.runs, item.runs_ungraded) == (2, 2)
    assert (report.passed, report.errored) == (0, 1)


def test_best_detail_describes_a_graded_run_when_there_is_one():
    report, _ = _run_scripted([_ungraded(), _graded(False)], runs=2)

    assert report.items[0].best_detail == {"judge_passed": False}


def _chat_with_ids(conversation_id: str, response_id: str, *, stream_ended: bool = True) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": "which metric?",
            "conversationId": conversation_id,
            "responseId": response_id,
            "streamEnded": stream_ended,
            "reasoningSteps": [f"thinking in {conversation_id}"],
            "reasoningStepCount": 1,
        }
    )


def test_a_partial_pass_keeps_the_detail_of_the_run_that_failed():
    """The gap this closes: best_detail describes the winning run, so a 1-of-2 item used to
    expose only the attempt that worked and the failure left no trace to diagnose."""
    report, _ = _run_scripted([_graded(False), _graded(True)], runs=2)

    item = report.items[0]
    assert item.pass_at_k is True and item.runs_passed == 1
    assert item.best_detail == {"judge_passed": True}, "unchanged: still the winning run"
    assert [r["detail"] for r in item.failed_runs] == [{"judge_passed": False}]
    assert item.failed_runs[0]["run_index"] == 1


def test_a_fully_passing_item_records_no_failed_runs():
    """Failing runs only -- the cost tracks how broken the corpus is, not how large it is."""
    report, _ = _run_scripted([_graded(True), _graded(True)], runs=2)

    assert report.items[0].pass_power_k is True
    assert report.items[0].failed_runs == []


def test_every_failing_run_is_recorded_in_run_order():
    report, _ = _run_scripted([_graded(False), _graded(True), _graded(False)], runs=3)

    assert [r["run_index"] for r in report.items[0].failed_runs] == [1, 3]


def test_a_failed_run_carries_the_ids_of_its_own_conversation():
    """The report's top-level pair is overwritten every run and ends up describing the LAST
    one, which need not be the run best_detail is about. Pulling the trace for a specific
    failure needs that failure's own ids."""
    backend = _FakeBackend([_chat_with_ids("conv-1", "resp-1"), _chat_with_ids("conv-2", "resp-2")])
    with patch(
        "gooddata_eval.core.runner.get_evaluator",
        return_value=_ScriptedEvaluator([_graded(False), _graded(True)]),
    ):
        report = run_items([_item()], backend, runs=2)

    item = report.items[0]
    assert item.conversation_id == "conv-2", "top-level still describes the last run"
    assert item.failed_runs[0]["conversation_id"] == "conv-1"
    assert item.failed_runs[0]["response_id"] == "resp-1"
    assert item.failed_runs[0]["reasoning_steps"] == ["thinking in conv-1"]


def test_a_failed_run_records_whether_the_turn_actually_finished():
    """A stall leaves the evaluator's gated checks False even though none of them ran, which
    reads as a content failure downstream. stream_ended records the difference at source."""
    backend = _FakeBackend([_chat_with_ids("conv-1", "resp-1", stream_ended=False)])
    with patch(
        "gooddata_eval.core.runner.get_evaluator",
        return_value=_ScriptedEvaluator([_graded(False)]),
    ):
        report = run_items([_item()], backend, runs=1)

    failed = report.items[0].failed_runs[0]
    assert failed["stream_ended"] is False
    assert failed["reasoning_step_count"] == 1
    assert failed["latency_s"] >= 0


def test_an_ungraded_run_is_recorded_as_a_failure_with_its_judge_error():
    """Never a pass, so it belongs here -- and its judge error is the only thing that
    explains why pass_power_k is False on an item whose graded runs all passed."""
    report, _ = _run_scripted([_graded(True), _ungraded()], runs=2)

    item = report.items[0]
    assert item.pass_at_k is True and item.pass_power_k is False
    assert [r["error"] for r in item.failed_runs] == ["empty body"]


def test_run_items_records_when_the_run_started_and_finished() -> None:
    # wall_clock_s is a duration with no anchor, so a finished run could not say when it
    # ended. The bounds are timezone-aware UTC, taken around the same span wall_clock_s times.
    before = datetime.now(UTC)
    report = run_items([_item()], _FakeBackend([_chat_with(_viz_obj())]), runs=1)
    after = datetime.now(UTC)

    assert report.started_at is not None
    assert report.finished_at is not None
    assert report.started_at.utcoffset() == timedelta(0)
    assert report.finished_at.utcoffset() == timedelta(0)
    assert before <= report.started_at <= report.finished_at <= after


# --- every completed run is timed, passing or not: the latency percentiles are over these ---


def test_every_run_is_timed_whether_it_passed_or_not():
    report, _ = _run_scripted([_graded(True), _graded(False), _ungraded()], runs=3)

    item = report.items[0]
    assert len(item.run_latencies_s) == item.runs == 3
    assert all(latency >= 0 for latency in item.run_latencies_s)
    # latency_s is the sum of the same measurements, so the list cannot disagree with it.
    assert sum(item.run_latencies_s) == pytest.approx(item.latency_s)


def test_a_run_that_raised_is_not_timed_and_is_not_counted():
    class _SecondRunBoomsBackend:
        def __init__(self):
            self.calls = 0

        def ask(self, item: DatasetItem) -> ChatResult:
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("network down")
            return _empty_chat()

    report = run_items([_item()], _SecondRunBoomsBackend(), runs=2)

    item = report.items[0]
    assert item.error is not None
    # `runs` and the sample agree about what completed: a run with no verdict has no latency.
    assert len(item.run_latencies_s) == item.runs == 1


def _timed_chat(seconds: float | None) -> ChatResult:
    result = _chat_with(_viz_obj())
    result.turn_wall_clock_sec = seconds
    return result


def test_a_single_shot_run_records_its_chat_turn_as_the_trace_latency():
    """One trace per run: the turn's own response time, not the run's wall clock, which also
    holds scoring and conversation set-up."""
    backend = _FakeBackend([_timed_chat(2.5), _timed_chat(4.0)])

    report = run_items([_item()], backend, runs=2)

    item = report.items[0]
    assert item.trace_latencies_s == [2.5, 4.0]
    assert len(item.run_latencies_s) == 2
    assert item.run_latencies_s != item.trace_latencies_s


def test_a_turn_with_no_timing_adds_no_trace_latency():
    # A backend that reports no turn time leaves the sample empty rather than inventing a zero.
    report = run_items([_item()], _FakeBackend([_timed_chat(None)]), runs=2)

    assert report.items[0].trace_latencies_s == []


def test_a_turn_whose_scoring_raised_still_counts_as_a_trace():
    """The agent answered; only our scoring failed afterwards. That response time is real."""

    class _ScoringBooms:
        test_kind = "visualization"

        def evaluate(self, item, chat_result):
            raise RuntimeError("scorer broke")

    with patch("gooddata_eval.core.runner.get_evaluator", return_value=_ScoringBooms()):
        report = run_items([_item()], _FakeBackend([_timed_chat(3.0)]), runs=1)

    item = report.items[0]
    assert item.error is not None
    assert item.trace_latencies_s == [3.0]
    assert item.run_latencies_s == []  # the run never completed, so it has no whole-run time


def test_skipped_items_time_nothing():
    skipped = DatasetItem(id="s1", dataset_name="d", test_kind="unknown_kind", question="q", expected_output={})

    report = run_items([skipped], _FakeBackend([_timed_chat(1.0)]), runs=2)

    assert report.items[0].trace_latencies_s == []
    assert report.items[0].run_latencies_s == []


# --- the report splits single-shot from multi-turn ---


def _item_report(kind: str, *, traces: list[float], runs: list[float], passed: bool = True, **extra) -> ItemReport:
    return ItemReport(
        id=f"{kind}-{len(traces)}",
        dataset_name="d",
        test_kind=kind,
        question="q",
        pass_at_k=passed,
        runs=max(len(runs), 1),
        trace_latencies_s=traces,
        run_latencies_s=runs,
        **extra,
    )


def test_an_item_is_single_shot_or_multi_turn_by_its_kind():
    assert _item_report("visualization", traces=[], runs=[]).interaction_mode == "single_shot"
    assert _item_report("agentic_guardrail", traces=[], runs=[]).interaction_mode == "single_shot"
    assert _item_report("agentic_visualization", traces=[], runs=[]).interaction_mode == "multi_turn"


def test_by_mode_keeps_single_shot_and_multi_turn_apart():
    report = EvalReport(model="m")
    report.items = [
        _item_report("visualization", traces=[1.0], runs=[1.5]),
        _item_report("agentic_search", traces=[3.0], runs=[3.5], passed=False),
        # A multi-turn conversation: three traces, one whole run.
        _item_report("agentic_metric_skill", traces=[2.0, 4.0, 6.0], runs=[20.0]),
    ]

    by_mode = report.by_mode

    assert (by_mode["single_shot"]["total"], by_mode["single_shot"]["passed"]) == (2, 1)
    assert by_mode["single_shot"]["traces_s"]["n"] == 2
    assert by_mode["single_shot"]["traces_s"]["p50"] == 2.0
    # Per-run is a multi-turn figure only: a single-shot run is its one trace.
    assert "runs_s" not in by_mode["single_shot"]
    assert (by_mode["multi_turn"]["total"], by_mode["multi_turn"]["passed"]) == (1, 1)
    assert by_mode["multi_turn"]["traces_s"]["n"] == 3
    assert by_mode["multi_turn"]["runs_s"]["n"] == 1
    assert by_mode["multi_turn"]["runs_s"]["max"] == 20.0


def test_by_mode_is_computed_once_per_report():
    """The console, the comparison and both JSON builders all read it; each read used to sort
    every latency sample again."""
    report = EvalReport(model="m")
    report.items = [_item_report("visualization", traces=[1.0, 2.0], runs=[1.5])]

    assert report.by_mode is report.by_mode


def test_by_mode_never_mixes_the_populations():
    """Single-shot traces must not be pulled up by a conversation's turns, or the main per-trace
    figure would describe nothing in particular."""
    report = EvalReport(model="m")
    report.items = [
        _item_report("visualization", traces=[1.0, 1.0], runs=[1.0, 1.0]),
        _item_report("agentic_conversation", traces=[50.0, 60.0], runs=[110.0]),
    ]

    by_mode = report.by_mode

    assert by_mode["single_shot"]["traces_s"]["max"] == 1.0
    assert by_mode["multi_turn"]["traces_s"]["min"] == 50.0


def test_by_mode_counts_evaluated_items_only_and_states_no_latency_for_an_empty_mode():
    report = EvalReport(model="m")
    report.items = [
        _item_report("visualization", traces=[1.0], runs=[1.0]),
        _item_report("some_new_kind", traces=[], runs=[], skipped=True),
    ]

    by_mode = report.by_mode

    assert by_mode["single_shot"]["total"] == 1  # the skipped item belongs to neither section
    assert by_mode["multi_turn"] == {"total": 0, "passed": 0, "traces_s": None, "runs_s": None}


def test_a_report_with_nothing_timed_has_no_latency_distributions():
    report = EvalReport(model="m")
    report.items = [_item_report("visualization", traces=[], runs=[])]

    assert report.by_mode["single_shot"]["traces_s"] is None
