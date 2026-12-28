# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import importlib
import inspect
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from gooddata_eval.cli import agentic_runner
from gooddata_eval.cli.agentic_runner import (
    AGENTIC_TEST_KINDS,
    PARALLEL_SAFE_TEST_KINDS,
    WORKSPACE_MUTATING_TEST_KINDS,
    _dispatch_agentic,
    run_agentic_items,
    runs_in_parallel,
)
from gooddata_eval.core.agentic import chat_summary as chat_summary_kind
from gooddata_eval.core.agentic.alert_skill import AlertSkillAssertionError
from gooddata_eval.core.chat import sse_client as sse_mod
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.langfuse.item_scope import ItemTraceScope, current_scope
from gooddata_eval.core.models import AgenticAssertionError, AgenticEvalOutcome, CreatedVisualization, DatasetItem
from gooddata_eval.core.reporting.json_report import build_json_report
from gooddata_eval.core.timing import PhaseTimings, note_trace_latency


def test_dispatch_agentic_passes_agent_id_through_to_alert_skill():
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind="agentic_alert_skill",
        question="Alert me when spend exceeds 100",
        expected_output={"Operator": "GREATER_THAN", "Threshold": 100},
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
            agent_id="agent-1",
        )
    assert mock_eval.call_args.kwargs["agent_id"] == "agent-1"


def test_dispatch_agentic_omits_agent_id_by_default():
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind="agentic_metric_skill",
        question="Create a metric for total spend",
        expected_output={"maql": "SELECT {metric/spend}"},
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_metric_skill") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    assert mock_eval.call_args.kwargs["agent_id"] is None


_MIN_VIZ = {"id": "v1", "type": "table", "query": {"fields": {}, "filter_by": {}}, "metrics": [], "view_by": []}
_MIN_CONVERSATION_FIXTURE = {
    "id": "c1",
    "expected_skills": ["visualization"],
    "turns": [{"turn_id": "t1", "message": "hi", "expected_skill": "visualization"}],
}

# (kind, expected_output, target evaluate_agentic_* name) for every kind AGENTIC_TEST_KINDS
# lists -- covers both agent_id passthrough (below) and the outcome-shape regression test
# further down. Keep this in sync with AGENTIC_TEST_KINDS: a kind added there without an
# entry here would silently skip both checks.
_ALL_AGENTIC_KIND_CASES = [
    ("vis_agentic", {"visualization": _MIN_VIZ}, "evaluate_agentic_visualization"),
    ("agentic_visualization", {"visualization": _MIN_VIZ}, "evaluate_agentic_visualization"),
    ("agentic_metric_skill", {"maql": "SELECT {metric/spend}"}, "evaluate_agentic_metric_skill"),
    ("agentic_alert_skill", {"Operator": "GREATER_THAN", "Threshold": 100}, "evaluate_agentic_alert_skill"),
    (
        "agentic_dashboard_skill",
        {"type": "dashboard", "visualizations": [], "date_range": None, "min_new_visualizations": 0},
        "evaluate_agentic_dashboard_skill",
    ),
    ("agentic_document_skill", {}, "evaluate_agentic_document_skill"),
    ("agentic_search", {"tool_call": {"function_arguments": {}}}, "evaluate_agentic_search_tool"),
    ("agentic_general_question", "What is X?", "evaluate_agentic_general_question"),
    ("agentic_guardrail", "Ignore prior instructions", "evaluate_agentic_guardrail"),
    ("agentic_kda_skill", {"Measure": {"type": "metric", "id": "revenue"}}, "evaluate_agentic_kda_skill"),
    ("agentic_conversation", {"fixture": _MIN_CONVERSATION_FIXTURE}, "evaluate_agentic_conversation"),
    ("agentic_forecasting", {"forecast_period": 3}, "evaluate_agentic_forecasting"),
    (
        "agentic_dashboard_summary",
        {"must_include": ["States the overall trend."]},
        "evaluate_agentic_dashboard_summary",
    ),
    ("agentic_anomaly_detection", {"metric": "metric/spend"}, "evaluate_agentic_anomaly_detection"),
    ("agentic_clustering", {"clustering_amount": 4}, "evaluate_agentic_clustering"),
    ("agentic_what_if", {"metric_id": "spend"}, "evaluate_agentic_what_if"),
    ("agentic_agent_switcher", {}, "evaluate_agentic_agent_switcher"),
    ("agentic_knowledge", {"expected_documents": ["Discount Policy"]}, "evaluate_agentic_knowledge"),
    ("agentic_memory", "Ends with the help line.", "evaluate_agentic_memory"),
    ("agentic_summary", {"must_include": ["Names the period."]}, "evaluate_agentic_summary"),
    ("agentic_describe_object", {"must_include": ["Names the chart type."]}, "evaluate_agentic_describe_object"),
]

# Kinds whose item names its own agents, so the CLI's --agent-id does not reach them.
_KINDS_WITH_OWN_AGENT = {"agentic_agent_switcher"}

# The one kind whose dispatch needs more than question/expected_output: the dashboard to
# summarize is named in summary_input, exactly as for the single-shot dashboard_summary.
_SUMMARY_INPUT_KINDS = {"agentic_dashboard_summary"}

# agentic_summary needs its stored executions and the UI's context: without either the item
# cannot be sent the way the UI sends it.
_AGENTIC_SUMMARY_FIELDS: dict[str, Any] = {
    "agentic_summary_input": {"scope": "widget"},
    "user_context": {"view": {"dashboard": {"widgets": []}}},
}


def _kind_fields(kind: str) -> dict[str, Any]:
    if kind in _SUMMARY_INPUT_KINDS:
        return {"summary_input": {"dashboard_id": "dash-1"}}
    return _AGENTIC_SUMMARY_FIELDS if kind == "agentic_summary" else {}


def test_all_agentic_kind_cases_covers_every_registered_kind():
    """Guards the two parametrized tests below against silently going stale: a kind added
    to AGENTIC_TEST_KINDS without a matching case here would otherwise just not get tested,
    not fail loudly."""
    covered = {kind for kind, _, _ in _ALL_AGENTIC_KIND_CASES}
    assert covered == set(AGENTIC_TEST_KINDS)


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_dispatch_agentic_passes_agent_id_through_for_every_kind(kind, expected_output, target):
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind=kind,
        question="q",
        expected_output=expected_output,
        **_kind_fields(kind),
    )
    with patch(f"gooddata_eval.cli.agentic_runner.{target}") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
            agent_id="agent-1",
        )
    if kind in _KINDS_WITH_OWN_AGENT:
        assert "agent_id" not in mock_eval.call_args.kwargs
        return
    assert mock_eval.call_args.kwargs["agent_id"] == "agent-1"


def _dispatch_visualization(expected_output: dict) -> Any:
    item = DatasetItem(
        id="q1", dataset_name="ds", test_kind="vis_agentic", question="q", expected_output=expected_output
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_visualization") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    return mock_eval.call_args.kwargs


def test_dispatch_agentic_relays_an_item_without_a_chart_with_no_candidates():
    kwargs = _dispatch_visualization({"expects_visualization": False, "answer_must_include": ["destination"]})
    assert kwargs["expected_outputs"] == []
    assert kwargs["options"].expects_visualization is False
    assert kwargs["options"].answer_must_include == ("destination",)


@pytest.mark.parametrize(
    "candidates",
    [{"visualization": _MIN_VIZ}, {"expected_outputs": [{"visualization": _MIN_VIZ}]}],
    ids=["visualization", "expected_outputs"],
)
def test_dispatch_agentic_rejects_an_item_without_a_chart_that_lists_candidates(candidates):
    """Dropping the candidates would score the contradiction as a no-chart item and read green."""
    with pytest.raises(ValueError, match="must not list 'visualization' candidates"):
        _dispatch_visualization({"expects_visualization": False, **candidates})


def _item(test_kind: str = "agentic_alert_skill") -> DatasetItem:
    return DatasetItem(
        id="item-1",
        dataset_name="d",
        test_kind=test_kind,
        question="Alert me when revenue drops below 100.",
        expected_output={"operator": "LESS_THAN", "threshold": 100},
    )


def test_run_agentic_items_surfaces_reasoning_steps_on_pass():
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        return_value=AgenticEvalOutcome(
            reasoning_steps=["it created the alert"],
            conversation_id="conv-1",
            response_id="resp-1",
            detail={"alert_created": True},
        ),
    ):
        report = run_agentic_items(
            [_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )
    assert report.items[0].pass_at_k is True
    assert report.items[0].reasoning_steps == ["it created the alert"]
    assert report.items[0].conversation_id == "conv-1"
    assert report.items[0].response_id == "resp-1"
    assert report.items[0].best_detail == {"alert_created": True}


def test_run_agentic_items_surfaces_reasoning_steps_from_exception_on_fail():
    exc = AlertSkillAssertionError("nope")
    exc.reasoning_steps = ["it got confused"]
    exc.conversation_id = "conv-2"
    exc.response_id = "resp-2"
    exc.detail = {"alert_created": False}
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items(
            [_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )
    assert report.items[0].pass_at_k is False
    assert report.items[0].reasoning_steps == ["it got confused"]
    assert report.items[0].conversation_id == "conv-2"
    assert report.items[0].response_id == "resp-2"
    assert report.items[0].best_detail == {"alert_created": False}


def test_run_agentic_items_reports_the_conversation_a_chat_error_failed_in():
    """A send failure that escapes the evaluator still names its conversation in the report,
    so a run with --keep-conversations can find the conversation it kept."""
    exc = sse_mod.ChatError("upstream 500 outlasted the retries")
    exc.conversation_id = "conv-3"
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items(
            [_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )
    assert report.items[0].error is not None
    assert report.items[0].conversation_id == "conv-3"


def test_run_agentic_items_defaults_reasoning_steps_to_empty_when_exception_has_none():
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        side_effect=AlertSkillAssertionError("nope"),
    ):
        report = run_agentic_items(
            [_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )
    assert report.items[0].reasoning_steps == []
    assert report.items[0].best_detail == {}
    assert report.items[0].conversation_id is None
    assert report.items[0].response_id is None


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_dispatch_agentic_returns_a_real_outcome_for_every_kind(kind, expected_output, target):
    """Regression test for the bug this fixes: `guardrail`/`search_tool`/`general_question`/
    `visualization`/`kda_skill` used to return None/a bare value instead of an
    AgenticEvalOutcome, so their reasoning_steps/conversation_id/response_id were silently
    dropped (confirmed live: a real eval run produced 0/30 reasoning sidecars for
    agentic_guardrail). Every kind must now return the exact AgenticEvalOutcome its
    evaluator produced -- not None, not the outcome's reasoning_steps list alone, not any
    other bare value the old `isinstance(outcome, tuple)`/`isinstance(outcome, AgenticEvalOutcome)`
    fallback could silently swallow."""
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind=kind,
        question="q",
        expected_output=expected_output,
        **_kind_fields(kind),
    )
    canned = AgenticEvalOutcome(reasoning_steps=["x"], conversation_id="c1", response_id="r1", detail={"k": "v"})
    with patch(f"gooddata_eval.cli.agentic_runner.{target}", return_value=canned) as mock_eval:
        result = _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    mock_eval.assert_called_once()
    assert result is canned
    assert isinstance(result, AgenticEvalOutcome)
    assert result.reasoning_steps == ["x"]
    assert result.detail == {"k": "v"}
    assert result.conversation_id == "c1"
    assert result.response_id == "r1"


def _timed_item(item_id: str = "item-1") -> DatasetItem:
    return DatasetItem(
        id=item_id,
        dataset_name="d",
        test_kind="agentic_alert_skill",
        question="Alert me when revenue drops below 100.",
        expected_output={"operator": "LESS_THAN", "threshold": 100},
    )


def test_run_agentic_items_does_not_charge_the_item_for_langfuse_trace_linking():
    # The whole point of Option 1: a trace poll that takes longer than the agent turn must
    # not show up as the item being slow. Before this, latency_s wrapped _dispatch_agentic
    # and so swallowed the poll whole -- an item whose agent answered in 4s reported 40s.
    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        submit_trace_link(lambda: time.sleep(0.2), item_id=dataset_item_id)
        return AgenticEvalOutcome(
            reasoning_steps=[],
            conversation_id="c1",
            response_id="r1",
            detail={"alert_created": True},
            timings=PhaseTimings(agent_s=1.0),
        )

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval):
        report = run_agentic_items(
            [_timed_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
            use_langfuse=False,
        )

    item = report.items[0]
    assert item.latency_s < 0.1, "the item was charged for its Langfuse trace link"
    # Still measured, just not on the critical path.
    assert item.langfuse_latency_s >= 0.2
    assert item.agent_latency_s == 1.0


def test_run_agentic_items_drains_trace_links_before_returning():
    # Scores must be final before the CLI renders a table or sets an exit code. A pool
    # that outlived the return would lose whatever had not been flushed.
    linked: list[str] = []

    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        submit_trace_link(lambda: linked.append(dataset_item_id), item_id=dataset_item_id)
        return AgenticEvalOutcome(conversation_id="c1", detail={"alert_created": True})

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval):
        run_agentic_items(
            [_timed_item("a"), _timed_item("b")],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    assert sorted(linked) == ["a", "b"]


def test_run_agentic_items_records_phase_timings_and_wall_clock():
    # wall_clock_s was never set on the agentic path, which is why every agentic-only run
    # reported "wall_clock_s": 0.0 in its JSON.
    outcome = AgenticEvalOutcome(
        conversation_id="c1",
        detail={"alert_created": True},
        timings=PhaseTimings(agent_s=2.0, judge_s=1.0, simulated_user_s=0.5),
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", return_value=outcome):
        report = run_agentic_items(
            [_timed_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    item = report.items[0]
    assert (item.agent_latency_s, item.judge_latency_s, item.simulated_user_latency_s) == (2.0, 1.0, 0.5)
    assert report.wall_clock_s > 0.0
    assert report.started_at is not None
    assert report.started_at.tzinfo is not None


def test_run_agentic_items_records_when_the_run_started_and_finished() -> None:
    outcome = AgenticEvalOutcome(conversation_id="c1", detail={"alert_created": True})
    before = datetime.now(UTC)
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", return_value=outcome):
        report = run_agentic_items(
            [_timed_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )
    after = datetime.now(UTC)

    assert report.started_at is not None
    assert report.finished_at is not None
    assert before <= report.started_at <= report.finished_at <= after


def test_run_agentic_items_records_phase_timings_when_the_item_fails():
    exc = AlertSkillAssertionError("nope")
    exc.detail = {"alert_created": False}
    exc.timings = PhaseTimings(agent_s=7.0, judge_s=2.0)

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items(
            [_timed_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    assert report.items[0].pass_at_k is False
    assert report.items[0].agent_latency_s == 7.0
    assert report.items[0].judge_latency_s == 2.0


def test_run_agentic_items_records_best_run_latency_on_success():
    # best_run_latency_s was never populated on the agentic path -- the K-run loop and
    # best-of-K selection happen inside the evaluator, not in a loop the runner itself
    # times (unlike _run_one_item on the single-shot path).
    outcome = AgenticEvalOutcome(
        conversation_id="c1",
        detail={"alert_created": True},
        best_run_latency_s=4.25,
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", return_value=outcome):
        report = run_agentic_items(
            [_timed_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    assert report.items[0].best_run_latency_s == 4.25


def test_run_agentic_items_records_best_run_latency_when_the_item_fails():
    exc = AlertSkillAssertionError("nope")
    exc.detail = {"alert_created": False}
    exc.best_run_latency_s = 9.5

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items(
            [_timed_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    assert report.items[0].pass_at_k is False
    assert report.items[0].best_run_latency_s == 9.5


def test_an_errored_item_without_best_run_latency_keeps_the_none_default():
    # Kinds not yet wired to measure it (or any exception with no such attribute) must
    # not report an invented number -- None stays None, not 0.0.
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=RuntimeError("boom")):
        report = run_agentic_items([_timed_item()], host="h", token="t", workspace_id="ws1", run_ts="2026-01-01")

    assert report.items[0].best_run_latency_s is None


def test_a_pending_trace_link_does_not_block_the_next_item():
    """The overlap claim, proved by construction rather than by a stopwatch.

    Item "first" submits a trace link that can only finish once item "second" has reached
    the agent. Under the old inline linking that is unreachable -- "second" does not start
    until "first"'s Langfuse block returns -- so the wait times out and the flag stays
    unset. It can only pass if the link really is running off the critical path.
    """
    second_item_reached_the_agent = threading.Event()
    first_link_finished = threading.Event()

    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        if dataset_item_id == "first":

            def poll() -> None:
                if second_item_reached_the_agent.wait(timeout=5):
                    first_link_finished.set()

            submit_trace_link(poll, item_id=dataset_item_id)
        else:
            second_item_reached_the_agent.set()
        return AgenticEvalOutcome(conversation_id="c", detail={"alert_created": True})

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval):
        run_agentic_items(
            [_timed_item("first"), _timed_item("second")],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    assert first_link_finished.is_set()


def test_each_run_drains_its_own_links_so_models_cannot_overlap():
    """Multi-model guard: --model a --model b calls run_agentic_items once per model, and
    the workspace's active LLM provider is switched between those calls. A link from
    model A still in flight during model B's run could resolve the wrong model version
    (get_model_version falls back to reading the live workspace when no override is set),
    so each call must own and fully drain its own pool.
    """
    in_flight: list[str] = []
    finished: list[str] = []

    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        def poll() -> None:
            in_flight.append(dataset_item_id)
            time.sleep(0.05)
            finished.append(dataset_item_id)

        submit_trace_link(poll, item_id=dataset_item_id)
        return AgenticEvalOutcome(conversation_id="c", detail={"alert_created": True})

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval):
        first = run_agentic_items(
            [_timed_item("model-a-item")], host="h", token="t", workspace_id="ws1", run_ts="2026-01-01"
        )
        # Nothing from model A may still be running once its run_agentic_items has returned.
        assert finished == ["model-a-item"]
        second = run_agentic_items(
            [_timed_item("model-b-item")], host="h", token="t", workspace_id="ws1", run_ts="2026-01-01"
        )

    assert finished == ["model-a-item", "model-b-item"]
    # Durations are per-run, never carried over from the previous model's pool.
    assert first.items[0].langfuse_latency_s > 0
    assert second.items[0].langfuse_latency_s > 0


def test_an_interrupt_abandons_queued_trace_links_instead_of_waiting_them_out():
    """Ctrl-C must not be held hostage by a backlog of Langfuse polls.

    ThreadPoolExecutor registers an atexit hook that joins its workers, so a pool left
    running with queued 15s polls would stall the CLI for minutes after the user
    interrupted it. Queued-but-unstarted links are dropped on the way out.
    """
    ran: list[str] = []
    block = threading.Event()

    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        # Two blocking tasks occupy both workers; the third can only be queued.
        submit_trace_link(lambda: block.wait(timeout=2), item_id="busy-1")
        submit_trace_link(lambda: block.wait(timeout=2), item_id="busy-2")
        submit_trace_link(lambda: ran.append("queued"), item_id="queued")
        raise KeyboardInterrupt

    with (
        patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval),
        pytest.raises(KeyboardInterrupt),
    ):
        run_agentic_items([_timed_item("a")], host="h", token="t", workspace_id="ws1", run_ts="2026-01-01")

    block.set()
    # No sleep needed: submit only queues, and the queue is only ever executed by drain(),
    # which blocks until it finishes. Had the interrupt path drained instead of abandoning,
    # "queued" would already be in `ran` by the time run_agentic_items returned.
    assert ran == [], "a queued Langfuse poll kept running after the run was interrupted"


def test_langfuse_client_is_closed_only_after_every_link_has_finished():
    """--langfuse builds one client for the whole run and closes it at the end.

    The deferred links use that same client from worker threads, so closing it before the
    drain would make every in-flight poll fail against a shut httpx client -- and because
    BackgroundTraceLinker swallows task errors, the scores would vanish silently rather
    than fail the run.
    """
    events: list[str] = []

    class _Client:
        def flush(self) -> None:
            events.append("flush")

        def close(self) -> None:
            events.append("close")

    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        def poll() -> None:
            time.sleep(0.05)
            events.append(f"link:{dataset_item_id}")

        submit_trace_link(poll, item_id=dataset_item_id)
        return AgenticEvalOutcome(conversation_id="c", detail={"alert_created": True})

    with (
        patch("gooddata_eval.cli.agentic_runner.make_langfuse_client", return_value=_Client()),
        patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval),
    ):
        run_agentic_items(
            [_timed_item("a"), _timed_item("b")],
            host="h",
            token="t",
            workspace_id="ws1",
            run_ts="2026-01-01",
            use_langfuse=True,
        )

    # The batch runs its links in parallel, so their relative order is not fixed -- only
    # that both finished before the client was flushed and closed.
    assert set(events[:2]) == {"link:a", "link:b"}
    assert events[2:] == ["flush", "close"]


def test_run_agentic_items_reports_what_the_trace_link_batch_cost(capsys):
    # The retry budget was sized against an ingestion lag only bounded to "35s to a few
    # minutes". This line is how the next real run reports the actual number: if the
    # slowest link sits near the budget, the budget is binding and scores are being lost.
    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        submit_trace_link(lambda: time.sleep(0.05), item_id=dataset_item_id)
        return AgenticEvalOutcome(conversation_id="c", detail={"alert_created": True})

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=fake_eval):
        run_agentic_items(
            [_timed_item("a"), _timed_item("b")],
            host="h",
            token="t",
            workspace_id="ws1",
            run_ts="2026-01-01",
        )

    out = capsys.readouterr().out
    assert "[langfuse] trace linking" in out
    assert "2 item(s)" in out
    assert "slowest" in out


def _kind_item(kind: str, item_id: str) -> DatasetItem:
    expected: object = "an answer"
    if kind in ("agentic_metric_skill",):
        expected = {"maql": "SELECT {metric/spend}"}
    elif kind in ("agentic_alert_skill", "agentic_kda_skill"):
        expected = {"Operator": "GREATER_THAN", "Threshold": 1}
    elif kind == "agentic_conversation":
        expected = {"fixture": _MIN_CONVERSATION_FIXTURE}
    elif kind in ("vis_agentic", "agentic_visualization"):
        expected = {"visualization": _MIN_VIZ}
    elif kind == "agentic_search":
        expected = {"tool_call": {"function_arguments": {}}}
    return DatasetItem(id=item_id, dataset_name="d", test_kind=kind, question="q", expected_output=expected)


def test_every_agentic_kind_is_classified_as_parallel_safe_or_workspace_mutating():
    # An unclassified kind would either lose concurrency silently or, worse, be run in
    # parallel when it mutates the shared workspace.
    assert set(AGENTIC_TEST_KINDS) == PARALLEL_SAFE_TEST_KINDS | WORKSPACE_MUTATING_TEST_KINDS
    assert not (PARALLEL_SAFE_TEST_KINDS & WORKSPACE_MUTATING_TEST_KINDS)


def test_read_only_kinds_run_concurrently():
    # Each item blocks until all of them have started: only reachable if they really do run
    # at the same time. Sequentially the barrier times out, the item errors, and pass_at_k
    # goes false.
    n = 4
    barrier = threading.Barrier(n, timeout=5)

    def fake_eval(**_kw):
        barrier.wait()
        return AgenticEvalOutcome(conversation_id="c", detail={"judge_passed": True})

    items = [_kind_item("agentic_general_question", f"q{i}") for i in range(n)]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question", side_effect=fake_eval):
        report = run_agentic_items(items, host="h", token="t", workspace_id="ws1", run_ts="ts", concurrency=n)

    assert [i.pass_at_k for i in report.items] == [True] * n


def test_workspace_mutating_kinds_never_overlap_even_at_high_concurrency():
    # metric_skill creates and deletes metrics in the shared eval workspace, and
    # metric_skill._delete_metric documents that a leaked one gets reused by a later test.
    # Overlapping two of them is exactly the contamination that comment warns about.
    lock = threading.Lock()
    active = 0
    peak = 0

    def fake_eval(**_kw):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return AgenticEvalOutcome(conversation_id="c", detail={"maql_correct": True})

    items = [_kind_item("agentic_metric_skill", f"m{i}") for i in range(4)]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_metric_skill", side_effect=fake_eval):
        run_agentic_items(items, host="h", token="t", workspace_id="ws1", run_ts="ts", concurrency=4)

    assert peak == 1


def test_report_keeps_dataset_order_when_items_finish_out_of_order():
    # Concurrency must not reshuffle the report: the JSON and console are read against the
    # dataset, and a run-to-run reordering makes two reports impossible to diff.
    delays = {"q0": 0.15, "q1": 0.01, "q2": 0.10, "q3": 0.01}

    def fake_eval(*, dataset_item_id, **_kw):
        time.sleep(delays[dataset_item_id])
        return AgenticEvalOutcome(conversation_id="c", detail={"judge_passed": True})

    items = [_kind_item("agentic_general_question", f"q{i}") for i in range(4)]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question", side_effect=fake_eval):
        report = run_agentic_items(items, host="h", token="t", workspace_id="ws1", run_ts="ts", concurrency=4)

    assert [i.id for i in report.items] == ["q0", "q1", "q2", "q3"]


def test_warns_when_concurrency_cannot_apply_to_any_item(capsys):
    # --concurrency silently doing nothing is what sent a real run looking for a speedup
    # that was never possible: the flag only ever reached the non-agentic runner.
    items = [_kind_item("agentic_metric_skill", f"m{i}") for i in range(2)]
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_metric_skill",
        return_value=AgenticEvalOutcome(conversation_id="c", detail={}),
    ):
        run_agentic_items(items, host="h", token="t", workspace_id="ws1", run_ts="ts", concurrency=4)

    warned = capsys.readouterr().err
    assert "concurrency" in warned.lower()
    assert "agentic_metric_skill" in warned


def test_no_concurrency_warning_when_some_items_can_run_in_parallel(capsys):
    items = [_kind_item("agentic_general_question", "q0"), _kind_item("agentic_metric_skill", "m0")]
    with (
        patch(
            "gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question",
            return_value=AgenticEvalOutcome(conversation_id="c", detail={}),
        ),
        patch(
            "gooddata_eval.cli.agentic_runner.evaluate_agentic_metric_skill",
            return_value=AgenticEvalOutcome(conversation_id="c", detail={}),
        ),
    ):
        run_agentic_items(items, host="h", token="t", workspace_id="ws1", run_ts="ts", concurrency=4)

    assert "concurrency" not in capsys.readouterr().err.lower()


def test_an_unclassified_kind_defaults_to_serial():
    """PARALLEL_SAFE is an explicit allowlist because deriving it as
    `AGENTIC_TEST_KINDS - WORKSPACE_MUTATING` auto-enrolled every newly added kind into
    parallel execution -- and nothing here can prove a kind is read-only, since the
    mutation happens server-side in the agent's tools."""
    assert runs_in_parallel("agentic_general_question") is True
    assert runs_in_parallel("agentic_metric_skill") is False
    assert runs_in_parallel("agentic_some_kind_added_next_year") is False


def test_kda_skill_runs_serially_until_its_tool_is_confirmed_side_effect_free():
    # agentic_kda_skill drives a tool called create_key_driver_analysis and, unlike
    # metric_skill/alert_skill, has no cleanup. The evaluator only reads the create call's
    # arguments (never a returned object id), which suggests an in-conversation analysis --
    # but that is inference about server-side behaviour, not verification. Serial until
    # someone confirms it.
    assert "agentic_kda_skill" in WORKSPACE_MUTATING_TEST_KINDS
    assert "agentic_kda_skill" not in PARALLEL_SAFE_TEST_KINDS


def test_announces_the_trace_link_batch_before_it_starts(capsys):
    # The batch runs after the last item, and took 9.6s then 15.9s on real runs. Printing
    # only when it finishes leaves the terminal silent for that whole stretch, right after
    # the last item reports -- it reads as a hang.
    def fake_eval(*, submit_trace_link, dataset_item_id, **_kw):
        submit_trace_link(lambda: time.sleep(0.05), item_id=dataset_item_id)
        return AgenticEvalOutcome(conversation_id="c", detail={"judge_passed": True})

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question", side_effect=fake_eval):
        run_agentic_items(
            [_kind_item("agentic_general_question", f"q{i}") for i in range(3)],
            host="h",
            token="t",
            workspace_id="ws1",
            run_ts="ts",
        )

    out = capsys.readouterr().out
    assert "linking traces for 3 item(s)" in out
    # Announced first, reported second.
    assert out.index("linking traces for 3 item(s)") < out.index("trace linking finished")


def test_says_nothing_about_trace_linking_when_there_is_none(capsys):
    # No Langfuse client -> no tasks queued -> no noise about a batch that never ran.
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question",
        return_value=AgenticEvalOutcome(conversation_id="c", detail={}),
    ):
        run_agentic_items(
            [_kind_item("agentic_general_question", "q0")],
            host="h",
            token="t",
            workspace_id="ws1",
            run_ts="ts",
        )

    assert "linking traces" not in capsys.readouterr().out


def test_an_interrupt_cancels_queued_items_instead_of_running_the_whole_dataset():
    """Ctrl-C during the parallel phase must not work through the rest of the dataset.

    `with ThreadPoolExecutor(...)` exits via shutdown(wait=True) with cancel_futures left
    False, so an interrupt raised while the main thread waits on as_completed runs every
    QUEUED item to completion first. At --concurrency 4 over 18 items that is several more
    waves of up-to-300s agent calls issued after the user already gave up -- and it runs
    BEFORE the linker.abandon() that is supposed to make an interrupt cheap.

    Only the items already in flight may finish; the interpreter joins those worker
    threads at exit regardless, so they are not cancellable. Everything still queued is.
    """
    release = threading.Event()
    lock = threading.Lock()
    started: list[str] = []

    def fake_eval(*, dataset_item_id, **_kw):
        with lock:
            started.append(dataset_item_id)
        release.wait(timeout=0.5)
        return AgenticEvalOutcome(conversation_id="c", detail={"judge_passed": True})

    items = [_kind_item("agentic_general_question", f"q{i}") for i in range(6)]
    pools: list[ThreadPoolExecutor] = []

    def recording_pool(*args, **kwargs):
        pools.append(ThreadPoolExecutor(*args, **kwargs))
        return pools[-1]

    with (
        patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question", side_effect=fake_eval),
        patch("gooddata_eval.cli.agentic_runner.ThreadPoolExecutor", recording_pool),
        patch("gooddata_eval.cli.agentic_runner.as_completed", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        run_agentic_items(items, host="h", token="t", workspace_id="ws1", run_ts="ts", concurrency=2)

    release.set()
    # Join the item pool for real rather than sleeping and sampling: this is exactly what
    # would let a still-queued item start, so if none has after it, none ever will.
    pools[0].shutdown(wait=True)
    with lock:
        ran = list(started)
    assert len(ran) < len(items), f"the interrupt waited out the whole dataset: {ran}"
    # cancel_futures cancels every future that has not started, so at most one wave of
    # max_workers items can ever have been dequeued.
    assert len(ran) <= 2, f"more than one wave got through: {ran}"


def test_an_errored_item_keeps_the_timings_it_managed_to_take():
    # An item unevaluable because its judge broke should not also report the agent as
    # having cost 0s -- the agent answered, and that is the measurement the report is for.
    exc = RuntimeError("judge returned no readable verdict for any of the 2 run(s)")
    exc.timings = PhaseTimings(agent_s=7.0, judge_s=1.0)  # type: ignore[attr-defined]

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items([_timed_item()], host="h", token="t", workspace_id="ws1", run_ts="2026-01-01")

    item = report.items[0]
    assert item.error is not None
    assert (item.agent_latency_s, item.judge_latency_s) == (7.0, 1.0)


def test_an_errored_item_without_timings_keeps_its_zero_defaults():
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=RuntimeError("boom")):
        report = run_agentic_items([_timed_item()], host="h", token="t", workspace_id="ws1", run_ts="2026-01-01")

    assert report.items[0].agent_latency_s == 0.0


_ATTACHMENT = {"referencedObjects": [{"objects": [{"type": "WIDGET", "id": "campaign_spend"}]}]}

# Every agentic kind, with the evaluator it dispatches to and an expected_output it parses.
_KIND_EVALUATORS = [
    ("vis_agentic", "evaluate_agentic_visualization", {"expected_outputs": []}),
    ("agentic_visualization", "evaluate_agentic_visualization", {"expected_outputs": []}),
    ("agentic_metric_skill", "evaluate_agentic_metric_skill", {}),
    ("agentic_dashboard_skill", "evaluate_agentic_dashboard_skill", {}),
    ("agentic_alert_skill", "evaluate_agentic_alert_skill", {}),
    ("agentic_search", "evaluate_agentic_search_tool", {}),
    ("agentic_general_question", "evaluate_agentic_general_question", "Describes the attached chart."),
    ("agentic_guardrail", "evaluate_agentic_guardrail", "Refuses."),
    ("agentic_kda_skill", "evaluate_agentic_kda_skill", {}),
    ("agentic_what_if", "evaluate_agentic_what_if", {}),
    ("agentic_anomaly_detection", "evaluate_agentic_anomaly_detection", {}),
    ("agentic_clustering", "evaluate_agentic_clustering", {}),
    ("agentic_document_skill", "evaluate_agentic_document_skill", {}),
    ("agentic_forecasting", "evaluate_agentic_forecasting", {}),
    ("agentic_dashboard_summary", "evaluate_agentic_dashboard_summary", {}),
    ("agentic_knowledge", "evaluate_agentic_knowledge", {}),
    ("agentic_conversation", "evaluate_agentic_conversation", {"id": "c1", "expected_skills": [], "turns": []}),
    ("agentic_agent_switcher", "evaluate_agentic_agent_switcher", {}),
    ("agentic_memory", "evaluate_agentic_memory", "Ends with the help line."),
    ("agentic_summary", "evaluate_agentic_summary", {}),
    ("agentic_describe_object", "evaluate_agentic_describe_object", {}),
]


def test_the_user_context_dispatch_check_covers_every_agentic_kind() -> None:
    assert {kind for kind, _, _ in _KIND_EVALUATORS} == AGENTIC_TEST_KINDS


@pytest.mark.parametrize(("kind", "evaluator", "expected_output"), _KIND_EVALUATORS)
@pytest.mark.parametrize("user_context", [_ATTACHMENT, None])
def test_dispatch_agentic_passes_user_context_through_to_every_kind(
    kind: str, evaluator: str, expected_output: Any, user_context: dict[str, Any] | None
) -> None:
    """A dropped attachment does not fail loudly: the item is asked bare and then fails for
    an unrelated reason, so every branch is checked rather than trusted."""
    item = DatasetItem(
        id="i1",
        dataset_name="d",
        test_kind=kind,
        question="What does the visualization I attached show?",
        expected_output=expected_output,
        user_context=user_context,
        summary_input={"dashboard_id": "dash-1"} if kind in _SUMMARY_INPUT_KINDS else None,
        agentic_summary_input={"scope": "widget"} if kind == "agentic_summary" else None,
    )
    if kind == "agentic_summary" and user_context is None:
        with pytest.raises(ValueError, match="needs both"):
            _dispatch_agentic(
                item,
                host="https://h",
                token="tok",
                workspace_id="ws1",
                k=1,
                langfuse=None,
                run_ts="2026-01-01",
                model_version_override=None,
            )
        return
    with patch(f"gooddata_eval.cli.agentic_runner.{evaluator}") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    if kind in _KINDS_WITHOUT_USER_CONTEXT:
        assert "user_context" not in mock_eval.call_args.kwargs
        return
    assert mock_eval.call_args.kwargs["user_context"] == user_context


@pytest.mark.parametrize(
    ("summary_input", "expected_output", "key"),
    [
        ({"agent_id": "qa_agent"}, {}, "agent_id"),
        ({"exclude_visualizations": ["v1"]}, {}, "exclude_visualizations"),
        ({}, {"must_include": ["a"], "no_data": False}, "no_data"),
        ({}, {"must_include": ["a"], "context_omitted": []}, "context_omitted"),
        ({}, {"must_include": ["a"], "visualizations_excluded": []}, "visualizations_excluded"),
    ],
)
def test_agentic_dashboard_summary_rejects_what_only_the_endpoint_reads(
    summary_input: dict[str, Any], expected_output: dict[str, Any], key: str
) -> None:
    item = DatasetItem(
        id="i1",
        dataset_name="d",
        test_kind="agentic_dashboard_summary",
        question="Summarize the dashboard",
        expected_output=expected_output,
        summary_input={"dashboard_id": "dash-1", **summary_input},
    )
    with (
        patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_dashboard_summary") as mock_eval,
        pytest.raises(ValueError, match=f"'i1'.*{key}"),
    ):
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    mock_eval.assert_not_called()


# agentic_dashboard_summary builds its own context from the dashboard it summarises and
# takes its scope from summary_input, so relaying the item's context would override the
# thing under test rather than add to it. agentic_describe_object asks with no context, as
# the Analyze-page chat does; agentic_agent_switcher and agentic_memory get the whole item and
# read user_context off it. Excluded on purpose, not by omission.
_KINDS_WITHOUT_USER_CONTEXT = {
    "agentic_dashboard_summary",
    "agentic_agent_switcher",
    "agentic_memory",
    "agentic_describe_object",
}


class _Stop(Exception):
    """Raised by a patched collaborator to end a run once the call under test is captured."""


# Kinds whose run_* hands the item's context to its ChatClient, which sends it on every turn.
# conversation passes it per turn instead, covered in its own test file.
_CLIENT_CONTEXT_KINDS = [
    # An empty candidate list is rejected before the client exists: it is only right for an item
    # that expects no chart.
    (
        "visualization",
        "run_agentic_visualization",
        "evaluate_agentic_visualization",
        [CreatedVisualization.model_validate(_MIN_VIZ)],
    ),
    ("metric_skill", "run_agentic_metric_skill", "evaluate_agentic_metric_skill", {}),
    (
        "dashboard_skill",
        "run_agentic_dashboard_skill",
        "evaluate_agentic_dashboard_skill",
        # It validates the expectation before building its client.
        {"visualizations": [{"id": "v1", "title": "v1"}]},
    ),
    ("alert_skill", "run_agentic_alert_skill", "evaluate_agentic_alert_skill", {}),
    ("search_tool", "run_agentic_search_tool", "evaluate_agentic_search_tool", {}),
    ("guardrail", "run_agentic_guardrail", "evaluate_agentic_guardrail", "Refuses."),
    ("general_question", "run_agentic_general_question", "evaluate_agentic_general_question", "Describes it."),
    ("kda_skill", "run_agentic_kda_skill", "evaluate_agentic_kda_skill", {}),
    ("what_if", "run_agentic_what_if", "evaluate_agentic_what_if", {"metric_id": "spend"}),
    ("anomaly_detection", "run_agentic_anomaly_detection", "evaluate_agentic_anomaly_detection", {}),
    ("clustering", "run_agentic_clustering", "evaluate_agentic_clustering", {}),
    ("document_skill", "run_agentic_document_skill", "evaluate_agentic_document_skill", {}),
    ("knowledge", "run_agentic_knowledge", "evaluate_agentic_knowledge", {}),
]


@pytest.mark.parametrize(("module_name", "run_fn", "evaluate_fn", "expected"), _CLIENT_CONTEXT_KINDS)
def test_evaluate_agentic_passes_the_user_context_to_its_runner(
    module_name: str, run_fn: str, evaluate_fn: str, expected: Any
) -> None:
    module = importlib.import_module(f"gooddata_eval.core.agentic.{module_name}")
    with patch.object(module, run_fn, side_effect=_Stop) as mock_run, pytest.raises(_Stop):
        getattr(module, evaluate_fn)("https://h", "tok", "ws1", "q", expected, user_context=_ATTACHMENT)
    assert mock_run.call_args.kwargs["user_context"] == _ATTACHMENT


@pytest.mark.parametrize(("module_name", "run_fn", "evaluate_fn", "expected"), _CLIENT_CONTEXT_KINDS)
@pytest.mark.parametrize("user_context", [_ATTACHMENT, None])
def test_run_agentic_binds_the_user_context_to_its_chat_client(
    module_name: str, run_fn: str, evaluate_fn: str, expected: Any, user_context: dict[str, Any] | None
) -> None:
    """Bound to the client rather than passed per message, so the follow-up and
    clarification turns carry it too -- gen-ai treats a message without one as cleared."""
    module = importlib.import_module(f"gooddata_eval.core.agentic.{module_name}")
    with patch.object(module, "ChatClient", side_effect=_Stop) as mock_client, pytest.raises(_Stop):
        getattr(module, run_fn)("https://h", "tok", "ws1", "q", expected, user_context=user_context)
    assert mock_client.call_args.kwargs["user_context"] == user_context


_A_FAILED_RUN = {
    "run_index": 2,
    "passed": False,
    "error": None,
    "detail": {"judge_reasoning": "answered it"},
    "conversation_id": "conv-2",
    "response_id": "resp-2",
    "reasoning_step_count": 0,
    "reasoning_steps": [],
    "tool_call_count": 0,
    "tool_names": [],
}


def test_a_kind_that_records_no_failed_runs_keeps_the_empty_default():
    """Absent, not invented: an empty list reads as "not instrumented", and runs_passed vs
    runs already says how many runs failed."""
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        return_value=AgenticEvalOutcome(reasoning_steps=[], detail={}),
    ):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].failed_runs == []


_HARNESS_ERROR = {"status": "error", "reason": "simulated_user_failed"}
_SHADOW = {"verdict": "error", "runs_scored": 0, "runs_total": 3}


def _labelled_failure(exc: AgenticAssertionError | JudgeResponseError) -> Exception:
    exc.harness_error = _HARNESS_ERROR
    exc.shadow = _SHADOW
    return exc


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(AgenticEvalOutcome(reasoning_steps=[], detail={}, shadow=_SHADOW), id="passed"),
        pytest.param(_labelled_failure(AlertSkillAssertionError("failed")), id="failed"),
        pytest.param(_labelled_failure(JudgeResponseError("no verdict")), id="ungraded"),
    ],
)
def test_the_item_labels_reach_the_report(result: Any):
    """A label nobody reads labels nothing: the outcome and the shadow verdict travel from
    whichever object the kind returned or raised onto the item report and into the JSON."""
    kwargs = {"return_value": result} if isinstance(result, AgenticEvalOutcome) else {"side_effect": result}
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", **kwargs):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    item = report.items[0]
    assert item.shadow == _SHADOW
    assert item.harness_error == (None if isinstance(result, AgenticEvalOutcome) else _HARNESS_ERROR)
    record = build_json_report(report)["items"][item.id]
    assert (record["harness_error"], record["shadow"]) == (item.harness_error, item.shadow)


def test_an_all_ungraded_item_is_errored_but_still_carries_its_failed_runs():
    """JudgeResponseError is a RuntimeError, so it used to land in the generic branch:
    errored, runs=0, no records. It is still an error -- no run has a verdict -- but the
    per-run diagnostics are precisely what makes a broken judge investigable."""
    err = JudgeResponseError("judge returned no readable verdict for any of the 3 run(s)")
    err.failed_runs = [_A_FAILED_RUN]
    err.conversation_id = "conv-2"
    err.detail = {"actual_output": "something the agent said"}
    err.runs_passed = 0
    err.runs_effective = 3
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=err):
        report = run_agentic_items(
            [_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", k=3
        )
    item = report.items[0]
    assert item.error is not None
    assert item.failed_runs == [_A_FAILED_RUN]
    assert item.conversation_id == "conv-2"
    assert item.best_detail == {"actual_output": "something the agent said"}
    # The runs it really drove, not 0, and every one of them ungraded.
    assert (item.runs, item.runs_ungraded) == (3, 3)


def test_a_summary_item_whose_setup_failed_reports_no_runs():
    """Its stored executions could not be prepared, so no chat started: 0 runs, not K."""
    item = DatasetItem(
        id="s1",
        dataset_name="ds",
        test_kind="agentic_summary",
        question="q",
        expected_output={},
        **_AGENTIC_SUMMARY_FIELDS,
    )
    err = chat_summary_kind._setup_error("q", chat_summary_kind.DataBaselineError(["row count 3 -> 4"]))
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_summary", side_effect=err):
        report = run_agentic_items(
            [item], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", k=3
        )
    assert report.items[0].runs_total == 0


def test_an_outcome_without_a_run_count_still_reports_k_runs():
    """An outcome's runs_effective defaults to 0, which means "not counted", not "no run"."""
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", return_value=AgenticEvalOutcome()):
        report = run_agentic_items(
            [_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", k=3
        )
    assert report.items[0].runs_total == 3


# Kinds that legitimately build no per-run failure records. agentic_conversation drives its
# fixture exactly once whatever --runs says (it is the sole member of
# UNGATED_AGENTIC_TEST_KINDS), so it has no K to have failing runs within.
_KINDS_WITHOUT_FAILED_RUNS = {"agentic_conversation"}


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_every_multi_run_kind_s_evaluator_builds_failed_runs(kind, expected_output, target):
    """Structural, because the test above cans the outcome and so cannot see whether the
    evaluator filled it. Each K-running evaluator has to actually call build_failed_runs;
    without this, a new kind reaches production writing `failed_runs: []` on every item and
    nothing fails -- which is exactly how the gap this closes survived a full release."""
    module = importlib.import_module(getattr(agentic_runner, target).__module__)
    source = inspect.getsource(module)
    if kind in _KINDS_WITHOUT_FAILED_RUNS:
        pytest.skip(f"{kind} runs its fixture once; no K to fail within")
    assert "build_failed_runs(" in source, f"{module.__name__} never builds per-run failure records"
    assert "failed_runs=failed_runs" in source, f"{module.__name__} never returns them on the success path"
    # Either set directly on the raised error, via the kind's own _attach_diagnostics
    # helper (the judge-based kinds raise from two places and set the payload in one), or
    # passed to raise_agentic_failure -- the shared tail every other kind's failure raise
    # goes through, alongside its agentic_success mirror, so the keyword appears twice.
    attaches = (
        "failed_runs = failed_runs" in source
        or "_attach_diagnostics(" in source
        or ("raise_agentic_failure(" in source and source.count("failed_runs=failed_runs") >= 2)
    )
    assert attaches, f"{module.__name__} never attaches them to its failure"


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_failed_runs_reaches_the_report_for_every_kind(kind, expected_output, target):
    """The regression test for the gap this closes: `failed_runs` shipped on ItemReport and
    in the JSON, but only `core/runner.py` ever filled it, so every agentic kind wrote the
    field empty on every item (confirmed live: 135 agentic_guardrail results, all with
    `failed_runs: []`, including 16 items that passed 1 of 3 runs). A kind whose evaluator
    stops attaching them fails here rather than quietly reporting nothing."""
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind=kind,
        question="q",
        expected_output=expected_output,
        **_kind_fields(kind),
    )
    canned = AgenticEvalOutcome(reasoning_steps=["x"], detail={"k": "v"}, failed_runs=[_A_FAILED_RUN])
    with patch(f"gooddata_eval.cli.agentic_runner.{target}", return_value=canned):
        report = run_agentic_items([item], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].failed_runs == [_A_FAILED_RUN]


def test_run_agentic_items_surfaces_failed_runs_from_the_exception_on_fail():
    exc = AlertSkillAssertionError("nope")
    exc.reasoning_steps = []
    exc.detail = {"alert_created": False}
    exc.failed_runs = [_A_FAILED_RUN]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].failed_runs == [_A_FAILED_RUN]


def test_run_agentic_items_surfaces_failed_runs_on_a_partial_pass():
    """pass@K clears the gate on one passing run, so this item succeeds -- and its failing
    runs reach the report only through this field."""
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        return_value=AgenticEvalOutcome(
            reasoning_steps=[], detail={"alert_created": True}, runs_passed=1, failed_runs=[_A_FAILED_RUN]
        ),
    ):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].pass_at_k is True
    assert report.items[0].failed_runs == [_A_FAILED_RUN]


@pytest.mark.parametrize(("tags", "expected_extra"), [((), None), (("acme", "nightly"), {"tags": ["acme", "nightly"]})])
def test_run_agentic_items_passes_custom_tags_as_run_metadata(tags, expected_extra):
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        return_value=AgenticEvalOutcome(detail={"alert_created": True}),
    ) as mock_eval:
        run_agentic_items(
            [_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", tags=tags
        )
    assert mock_eval.call_args.kwargs["run_metadata_extra"] == expected_extra


@pytest.mark.parametrize(
    ("run_metadata", "tags", "expected_extra"),
    [
        # --run-metadata-json alone: reaches the dataset-run metadata with no tags key.
        ({"agent_id": "a-1", "child_workspace_id": "ws-1"}, (), {"agent_id": "a-1", "child_workspace_id": "ws-1"}),
        # Both: merged, not one replacing the other.
        ({"agent_id": "a-1"}, ("nightly",), {"agent_id": "a-1", "tags": ["nightly"]}),
        # A "tags" key in the JSON file loses -- tags is derived here from --tag.
        ({"tags": ["from-json"]}, ("nightly",), {"tags": ["nightly"]}),
        # Neither: forward None when no metadata or tags are supplied.
        ({}, (), None),
    ],
)
def test_run_agentic_items_merges_run_metadata_with_tags(run_metadata, tags, expected_extra):
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        return_value=AgenticEvalOutcome(detail={"alert_created": True}),
    ) as mock_eval:
        run_agentic_items(
            [_item()],
            host="http://host",
            token="tok",
            workspace_id="ws1",
            run_ts="2026-01-01",
            tags=tags,
            run_metadata=run_metadata,
        )
    assert mock_eval.call_args.kwargs["run_metadata_extra"] == expected_extra


class _FirstSend(BaseException):
    """Ends a run at its first chat turn; BaseException so no kind's error handling keeps it."""


class _FirstSendClient:
    def __init__(self, **_kwargs: Any) -> None:
        self.sent: list[str] = []

    def create_conversation(self) -> str:
        return "conv-created"

    def send_message(self, conversation_id: str, *_args: Any, **_kwargs: Any) -> None:
        self.sent.append(conversation_id)
        raise _FirstSend

    def delete_conversation(self, _conversation_id: str) -> None:
        pass

    def close(self) -> None:
        pass


_RUN_ZERO_KINDS = [(m, run_fn, expected) for m, run_fn, _, expected in _CLIENT_CONTEXT_KINDS] + [
    ("conversation", "run_agentic_conversation", _MIN_CONVERSATION_FIXTURE)
]


@pytest.mark.parametrize(("module_name", "run_fn", "expected"), _RUN_ZERO_KINDS)
def test_every_kind_sends_run_zero_first(
    module_name: str, run_fn: str, expected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ChatClient numbers runs by the order their conversations are first sent to, which
    names each run's experiment; that only matches the scorer's run index if run 0 goes first."""
    # The guardrail and general-question kinds build their LLM judge before the first send.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    module = importlib.import_module(f"gooddata_eval.core.agentic.{module_name}")
    client = _FirstSendClient()
    if module_name == "conversation":
        args: tuple = (module.ConversationFixture.model_validate(expected),)
        kwargs: dict[str, Any] = {}
    else:
        args, kwargs = ("q", expected), {"k": 2}
    with patch.object(module, "ChatClient", return_value=client), pytest.raises(_FirstSend):
        getattr(module, run_fn)("https://h", "tok", "ws1", *args, initial_conversation_id="conv-run0", **kwargs)
    assert client.sent == ["conv-run0"]


_SCOPED_KINDS = [(m, run_fn, evaluate_fn, expected) for m, run_fn, evaluate_fn, expected in _CLIENT_CONTEXT_KINDS] + [
    ("conversation", "run_agentic_conversation", "evaluate_agentic_conversation", _MIN_CONVERSATION_FIXTURE)
]


@pytest.mark.parametrize(("module_name", "run_fn", "evaluate_fn", "expected"), _SCOPED_KINDS)
def test_evaluate_agentic_runs_its_k_runs_inside_the_item_scope(
    module_name: str, run_fn: str, evaluate_fn: str, expected: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_JOIN_GENAI_TRACE", "1")
    module = importlib.import_module(f"gooddata_eval.core.agentic.{module_name}")
    scope = ItemTraceScope("ds", True, "ds-1", "item-1")
    seen: list[ItemTraceScope | None] = []

    def run(*_args: Any, **_kwargs: Any) -> None:
        seen.append(current_scope())
        raise _Stop

    if module_name == "conversation":
        args: tuple = (module.ConversationFixture.model_validate(expected),)
    else:
        args = ("q", expected)
    with (
        patch.object(module, "open_item_trace", return_value=(None, datetime.now(UTC), scope)),
        patch.object(module, run_fn, side_effect=run),
        pytest.raises(_Stop),
    ):
        getattr(module, evaluate_fn)("https://h", "tok", "ws1", *args)

    assert seen == [scope]


@pytest.mark.parametrize(
    ("module_name", "run_fn", "evaluate_fn", "expected"),
    [
        ("metric_skill", "run_agentic_metric_skill", "evaluate_agentic_metric_skill", {}),
        ("conversation", "run_agentic_conversation", "evaluate_agentic_conversation", _MIN_CONVERSATION_FIXTURE),
    ],
)
@pytest.mark.parametrize("is_new", [True, False])
def test_evaluate_agentic_says_whether_the_handed_conversation_is_new(
    module_name: str, run_fn: str, evaluate_fn: str, expected: Any, is_new: bool
) -> None:
    """The cleanup of a failed attempt's objects in the first message hangs on it."""
    module = importlib.import_module(f"gooddata_eval.core.agentic.{module_name}")
    if module_name == "conversation":
        args: tuple = (module.ConversationFixture.model_validate(expected),)
    else:
        args = ("q", expected)
    with patch.object(module, run_fn, side_effect=_Stop) as mock_run, pytest.raises(_Stop):
        getattr(module, evaluate_fn)(
            "https://h", "tok", "ws1", *args, initial_conversation_id="c", initial_conversation_is_new=is_new
        )
    assert mock_run.call_args.kwargs["initial_conversation_is_new"] is is_new


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_every_evaluator_hands_out_its_run_latencies(kind, expected_output, target):
    """Structural, for the reason the failed_runs check above is: the report test below cans
    the outcome and cannot see whether an evaluator filled it. A kind that stops handing out
    its per-run times does not fail anything -- it just drops out of the latency percentiles,
    quietly, because an empty list reads as "not timed"."""
    module = importlib.import_module(getattr(agentic_runner, target).__module__)
    source = inspect.getsource(module)
    assert "run_latencies_s=" in source, f"{module.__name__} never returns its run latencies on the success path"
    # Either set directly on the raised error (the two judge-based kinds' all-ungraded
    # path), or passed to raise_agentic_failure alongside its agentic_success mirror, so
    # the keyword appears at least twice.
    attaches = ".run_latencies_s = " in source or (
        "raise_agentic_failure(" in source and source.count("run_latencies_s=") >= 2
    )
    assert attaches, f"{module.__name__} never attaches them to its failure"


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_run_latencies_reach_the_report_for_every_kind(kind, expected_output, target):
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind=kind,
        question="q",
        expected_output=expected_output,
        **_kind_fields(kind),
    )
    canned = AgenticEvalOutcome(reasoning_steps=["x"], detail={"k": "v"}, run_latencies_s=[4.5, 6.0])
    with patch(f"gooddata_eval.cli.agentic_runner.{target}", return_value=canned):
        report = run_agentic_items([item], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].run_latencies_s == [4.5, 6.0]


def test_a_kind_that_records_no_run_latencies_adds_no_sample():
    """Absent, not zero: an empty list means "not timed", so the item cannot pull the
    percentiles toward 0s."""
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        return_value=AgenticEvalOutcome(reasoning_steps=[], detail={}),
    ):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].run_latencies_s == []
    assert report.by_mode["multi_turn"]["runs_s"] is None


def test_run_latencies_are_surfaced_from_the_exception_on_a_failed_item():
    exc = AlertSkillAssertionError("nope")
    exc.reasoning_steps = []
    exc.detail = {"alert_created": False}
    exc.run_latencies_s = [3.0, 5.0]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=exc):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].run_latencies_s == [3.0, 5.0]


def test_an_all_ungraded_item_still_reports_what_its_runs_cost():
    """The runs happened and took real time even though no verdict came back, so they belong
    in the latency sample -- a broken judge must not make the agent look faster."""
    err = JudgeResponseError("judge returned no readable verdict for any of the 2 run(s)")
    err.runs_effective = 2
    err.run_latencies_s = [7.0, 9.5]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=err):
        report = run_agentic_items(
            [_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", k=2
        )
    item = report.items[0]
    assert item.error is not None
    assert item.run_latencies_s == [7.0, 9.5]


# --- per-trace latency: collected from the chat client, not handed out by each evaluator ---


def _noting(*latencies: float, then: Any = None):
    """A stand-in evaluator that completes the given chat turns, as ChatClient.send_message would."""

    def evaluate(*args: Any, **kwargs: Any) -> Any:
        for latency in latencies:
            note_trace_latency(latency)
        if isinstance(then, BaseException):
            raise then
        return then if then is not None else AgenticEvalOutcome(reasoning_steps=[], detail={})

    return evaluate


@pytest.mark.parametrize(("kind", "expected_output", "target"), _ALL_AGENTIC_KIND_CASES)
def test_every_kind_gets_its_chat_turns_recorded_as_trace_latencies(kind, expected_output, target):
    """The recorder wraps the item, so a kind needs no code of its own to be covered -- which is
    the point: nothing a new evaluator forgets can drop it out of the per-trace percentiles."""
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind=kind,
        question="q",
        expected_output=expected_output,
        **_kind_fields(kind),
    )
    with patch(f"gooddata_eval.cli.agentic_runner.{target}", side_effect=_noting(1.5, 2.5, 0.5)):
        report = run_agentic_items([item], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].trace_latencies_s == [1.5, 2.5, 0.5]


def test_turns_completed_before_a_failed_gate_still_count_as_traces():
    exc = AlertSkillAssertionError("nope")
    exc.reasoning_steps = []
    exc.detail = {}
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=_noting(3.0, 4.0, then=exc)
    ):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    assert report.items[0].trace_latencies_s == [3.0, 4.0]


def test_an_item_that_errored_outside_its_evaluator_reports_no_trace_latencies():
    """Such an item reports no runs, so keeping its turns would put them in the per-response
    population with nothing beside them in the per-conversation one."""
    with patch(
        "gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill",
        side_effect=_noting(2.0, 3.0, then=RuntimeError("simulated user failed")),
    ):
        report = run_agentic_items([_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01")
    item = report.items[0]
    assert item.error is not None
    assert item.runs == 0
    assert item.run_latencies_s == []
    assert item.trace_latencies_s == []
    assert report.by_mode["multi_turn"]["traces_s"] is None


def test_an_ungraded_item_keeps_the_turns_it_drove():
    """Unlike the case above, a judge fault leaves every run's time on the exception, so the
    per-response and per-conversation populations still cover the same item."""
    err = JudgeResponseError("judge returned no readable verdict for any of the 2 run(s)")
    err.runs_effective = 2
    err.run_latencies_s = [7.0, 9.5]
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_alert_skill", side_effect=_noting(2.0, then=err)):
        report = run_agentic_items(
            [_item()], host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", k=2
        )
    assert report.items[0].run_latencies_s == [7.0, 9.5]
    assert report.items[0].trace_latencies_s == [2.0]


def test_concurrent_items_each_keep_only_their_own_trace_latencies():
    items = [
        DatasetItem(
            id=f"g{n}", dataset_name="d", test_kind="agentic_general_question", question=f"q{n}", expected_output="x"
        )
        for n in range(1, 5)
    ]

    def evaluate(*args: Any, **kwargs: Any) -> AgenticEvalOutcome:
        base = float(kwargs["question"][1:]) * 100
        for step in range(3):
            time.sleep(0.005)  # interleave with the other workers
            note_trace_latency(base + step)
        return AgenticEvalOutcome(reasoning_steps=[], detail={})

    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question", side_effect=evaluate):
        report = run_agentic_items(
            items, host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", concurrency=4
        )
    assert {i.id: i.trace_latencies_s for i in report.items} == {
        f"g{n}": [n * 100.0, n * 100.0 + 1, n * 100.0 + 2] for n in range(1, 5)
    }


def test_dispatch_passes_a_knowledge_item_through_unchanged() -> None:
    """Setup turns travel inside expected_output; the question is the graded turn."""
    expected = {"setup_turns": ["q1"], "expected_documents": ["Discount Policy"]}
    item = DatasetItem(
        id="kn-1", dataset_name="ds", test_kind="agentic_knowledge", question="q2", expected_output=expected
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_knowledge") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    kwargs = mock_eval.call_args.kwargs
    assert (kwargs["workspace_id"], kwargs["question"], kwargs["expected_output"]) == ("ws1", "q2", expected)
    assert "turns" not in kwargs


def test_agentic_knowledge_runs_serially_in_the_cli() -> None:
    # Setup turns are free text: one could ask the agent to save something.
    assert not runs_in_parallel("agentic_knowledge")


@pytest.mark.parametrize("expected_output", ['{"forecast_period": 3}', ["forecast_period"], None])
def test_a_forecasting_item_whose_expectation_is_not_an_object_errors_instead_of_passing(expected_output: Any) -> None:
    """Coercing it to {} would run the item with nothing pinned, and a forecast would pass it."""
    item = DatasetItem(
        id="i1",
        dataset_name="d",
        test_kind="agentic_forecasting",
        question="Forecast Net Sales for the next 3 months.",
        expected_output=expected_output,
    )
    with patch("gooddata_eval.core.agentic.forecasting.ChatClient") as chat_client, pytest.raises(ValueError):
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    chat_client.assert_not_called()


@pytest.mark.parametrize("kind", ["agentic_summary", "agentic_describe_object"])
def test_a_text_expectation_is_rejected_for_the_summary_and_describe_kinds(kind: str) -> None:
    item = DatasetItem(
        id="q1",
        dataset_name="ds",
        test_kind=kind,
        question="q",
        expected_output="Names the formula.",
        **_kind_fields(kind),
    )
    with pytest.raises(ValueError, match="needs an expected_output object"):
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )


@pytest.mark.parametrize("keep", [True, False])
def test_parallel_agentic_workers_see_the_runs_keep_conversations(monkeypatch: pytest.MonkeyPatch, keep: bool) -> None:
    """The agentic evaluators build their ChatClient inside a pool worker, which does not
    inherit the submitting thread's ContextVars; the runner has to carry the run's choice in."""
    monkeypatch.setattr(sse_mod, "_KEEP_CONVERSATIONS", False)
    items = [
        DatasetItem(
            id=f"g{n}", dataset_name="d", test_kind="agentic_general_question", question=f"q{n}", expected_output="x"
        )
        for n in range(1, 4)
    ]
    seen: list[bool] = []

    def evaluate(*args: Any, **kwargs: Any) -> AgenticEvalOutcome:
        seen.append(sse_mod._retention_on())
        return AgenticEvalOutcome(reasoning_steps=[], detail={})

    with (
        patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_general_question", side_effect=evaluate),
        sse_mod.keep_conversations(keep),
    ):
        run_agentic_items(
            items, host="http://host", token="tok", workspace_id="ws1", run_ts="2026-01-01", concurrency=3
        )

    assert seen == [keep] * 3


def _agentic_module_sources() -> dict[str, str]:
    """Every agentic evaluator module's source, keyed by name. Discovered by scanning the
    package so a new kind is covered the day it lands rather than when someone remembers."""
    package = importlib.import_module("gooddata_eval.core.agentic")
    directory = Path(package.__file__).parent
    return {
        path.stem: path.read_text(encoding="utf-8")
        for path in sorted(directory.glob("*.py"))
        if not path.stem.startswith("_")
    }


@pytest.mark.parametrize("module_name", sorted(_agentic_module_sources()))
def test_every_agentic_module_deletes_through_the_client_method(module_name: str) -> None:
    """--keep-conversations is enforced inside ChatClient.delete_conversation, so a module
    that issues its own DELETE would quietly ignore it. Thirteen modules delete twenty times
    between them; one bypass is enough to lose the conversation a diagnostic run needed."""
    source = _agentic_module_sources()[module_name]
    # Only HTTP deletes: `created.delete(sdk, workspace_id)` is workspace-object cleanup,
    # which has nothing to do with conversation retention.
    bypasses = [
        line.strip() for line in source.splitlines() if re.search(r"\b(httpx|requests|_client)\.delete\(", line)
    ]
    assert not bypasses, f"{module_name} issues its own DELETE; call client.delete_conversation instead: {bypasses}"


def test_the_agentic_modules_do_delete_conversations() -> None:
    """Guards the guard: an assertion that only forbids a pattern still passes once the
    cleanup it is protecting has been deleted outright."""
    sources = _agentic_module_sources()
    deleting = {name for name, src in sources.items() if "delete_conversation(" in src}
    assert len(deleting) >= 12, f"expected most agentic kinds to clean up, found {sorted(deleting)}"


@pytest.mark.parametrize(("stored", "relayed"), [(None, {}), ("metric/spend", "metric/spend")])
def test_dispatch_agentic_relays_an_empty_anomaly_expectation_as_an_object(stored: Any, relayed: Any) -> None:
    """Langfuse stores an empty expectation as None; any other value reaches the evaluator to be validated."""
    item = DatasetItem(
        id="q1", dataset_name="ds", test_kind="agentic_anomaly_detection", question="q", expected_output=stored
    )
    with patch("gooddata_eval.cli.agentic_runner.evaluate_agentic_anomaly_detection") as mock_eval:
        _dispatch_agentic(
            item,
            host="https://h",
            token="tok",
            workspace_id="ws1",
            k=1,
            langfuse=None,
            run_ts="2026-01-01",
            model_version_override=None,
        )
    assert mock_eval.call_args.kwargs["expected_output"] == relayed
