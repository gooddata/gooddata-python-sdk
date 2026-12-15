# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import httpx
import pytest
from gooddata_eval.core.agentic.what_if import (
    WhatIfAssertionError,
    WhatIfEvaluation,
    _adjustments,
    _build_clarification_prompt,
    _evaluate_run,
    _extract_what_if_calls,
    _validate_expectation,
    evaluate_agentic_what_if,
    run_agentic_what_if,
)
from gooddata_eval.core.chat.sse_client import ChatError, TurnIncompleteError, TurnTimeoutError
from gooddata_eval.core.models import ChatResult, LoopExit

_MODULE = "gooddata_eval.core.agentic.what_if"

_BASE_MAQL = "SELECT SUM({fact/price} * 1.10 * {fact/quantity})"
_EXPECTED = {"metric_id": "revenue", "scenario_maql": _BASE_MAQL}


def _create_args(*, metric="revenue", maql=_BASE_MAQL, scenarios=1, baseline=True, label="Scenario A") -> dict:
    return {
        "visualization_ref": "viz_1",
        "include_baseline": baseline,
        "scenarios": [
            {
                "label": f"{label} {i}" if scenarios > 1 else label,
                "adjustments": [{"metric_id": metric, "metric_type": "metric", "scenario_maql": maql}],
            }
            for i in range(scenarios)
        ],
    }


def _data(rows: list[dict]) -> dict:
    """execute_what_if_scenario's per-run data: gen-ai's format_result_as_json shape."""
    return {"columns": list(rows[0]) if rows else [], "rows": rows, "row_count": len(rows), "truncated": False}


def _execute(*runs: tuple[str, list[dict] | None, str | None], success: bool = True) -> dict:
    """An execute_what_if_scenario result from (label, rows, error) per run, baseline first."""
    return {
        "success": success,
        "scenario_results": [
            {"label": label, "data": None if rows is None else _data(rows), "error": error}
            for label, rows, error in runs
        ],
        "error": None,
    }


_OK = _execute(("Baseline", [{"revenue": 100.0}], None), ("Scenario A", [{"revenue": 110.0}], None))
_OK_EXECUTE = json.dumps(_OK)


def _tc(name: str, args: dict | None = None, result: str | None = None):
    tc = MagicMock()
    tc.function_name = name
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.parsed_arguments = lambda a=args: a or {}
    tc.result = result
    tc.parsed_result = lambda r=result: json.loads(r) if r else None
    return tc


def _part(create_args: dict) -> dict:
    """The whatIf part gen-ai puts in the answer for a created scenario (camelCase, no ref)."""
    return {
        "type": "whatIf",
        "whatIf": {
            "visualizationRef": create_args["visualization_ref"],
            "scenarios": [
                {
                    "label": s["label"],
                    "adjustments": [
                        {"metricId": a["metric_id"], "metricType": a["metric_type"], "scenarioMaql": a["scenario_maql"]}
                        for a in s["adjustments"]
                    ],
                }
                for s in create_args["scenarios"]
            ],
            "includeBaseline": create_args.get("include_baseline", True),
        },
    }


def _chat(tool_calls, text="Here is the scenario.", ended=True, parts=None) -> ChatResult:
    """A real ChatResult, so render_answer_text sees every field it reads.

    Without ``parts`` the answer carries the whatIf part of each scenario created in this turn.
    """
    if parts is None:
        parts = [_part(tc.parsed_arguments()) for tc in tool_calls if tc.function_name == "create_what_if_scenario"]
    result = ChatResult.model_validate({"textResponse": text, "responseId": "resp-1", "unhandledParts": parts})
    result.stream_ended = ended
    result.turn_wall_clock_sec = 5.1
    result.tool_call_events = tool_calls
    return result


def _pair(**kw):
    return [
        _tc("create_what_if_scenario", _create_args(**kw)),
        _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE),
    ]


# ── extraction ──────────────────────────────────────────────────────────────


def test_extract_pairs_the_execute_with_the_spec_it_followed():
    """A new spec clears the previous execution: scoring a fresh scenario against a stale
    result would credit work the agent redid."""
    calls = [
        _tc("create_what_if_scenario", _create_args(metric="orders")),
        _tc("execute_what_if_scenario", {}, _OK_EXECUTE),
        _tc(
            "create_what_if_scenario",
            _create_args(metric="revenue"),
            json.dumps({"success": True, "scenario_ref": "wia_2"}),
        ),
    ]
    create, result = _extract_what_if_calls(calls)

    assert create["scenarios"][0]["adjustments"][0]["metric_id"] == "revenue"
    assert result is None


def test_adjustments_flatten_across_scenarios():
    """Scenario grouping is not asserted -- a fixture cares that the right measure was
    adjusted the right way, not which label it landed under."""
    args = _create_args(scenarios=3)
    assert len(_adjustments(args)) == 3


def test_adjustments_tolerate_a_malformed_scenario_list():
    assert _adjustments({"scenarios": "not a list"}) == []
    assert _adjustments({"scenarios": [None, {"adjustments": None}]}) == []
    assert _adjustments(None) == []


# ── scoring ─────────────────────────────────────────────────────────────────


def _evaluate(create=None, result=None, expected=None, turn_completed=True, parts=None, calls=None):
    """Score one run; the answer carries the part of ``create`` unless ``parts`` says otherwise."""
    if parts is None:
        parts = [_part(create)] if create and create.get("scenarios") else []
    return _evaluate_run(
        create,
        result,
        expected if expected is not None else _EXPECTED,
        turn_completed,
        final_parts=parts,
        tool_call_events=calls or [],
    )


def test_a_correct_scenario_passes_every_check():
    ev = _evaluate(_create_args(), _OK)
    assert ev.strict_pass is True
    assert ev.asserted == ["metric_id", "scenario_maql"]


def test_adjusting_the_wrong_measure_fails_both_metric_and_maql():
    """The MAQL check is scoped to adjustments on the expected measure, so adjusting the
    wrong one leaves it nothing valid to match. Both checks failing is the honest reading:
    the expected measure was not adjusted at all, correctly or otherwise."""
    ev = _evaluate(_create_args(metric="orders"), _OK)
    assert ev.metric_correct is False
    assert ev.maql_correct is False


def test_the_wrong_adjustment_fails_on_maql():
    ev = _evaluate(_create_args(maql="SELECT SUM({fact/price} * 2.0 * {fact/quantity})"), _OK)
    assert ev.maql_correct is False
    assert ev.metric_correct is True


def test_maql_is_compared_normalized_not_literally():
    """metric_skill's normalizer decides this, so whitespace and casing do not."""
    noisy = "select   SUM( {fact/price}  * 1.10 * {fact/quantity} )"
    assert _evaluate(_create_args(maql=noisy), _OK).maql_correct is True


def test_several_expressions_can_be_equally_correct():
    """`* 1.1` and `* 1.10` are the same uplift, so a fixture may accept either."""
    expected = {
        "scenario_maql": [
            "SELECT SUM({fact/price} * 1.1 * {fact/quantity})",
            "SELECT SUM({fact/price} * 1.10 * {fact/quantity})",
        ]
    }
    assert _evaluate(_create_args(), _OK, expected=expected).maql_correct is True


def test_scenario_count_is_checked_when_pinned():
    expected = {**_EXPECTED, "scenarios": 2}
    assert _evaluate(_create_args(scenarios=2), _OK, expected=expected).scenario_count_correct is True
    assert _evaluate(_create_args(scenarios=1), _OK, expected=expected).scenario_count_correct is False


def test_an_absent_include_baseline_counts_as_the_tools_default():
    """The tool defaults include_baseline to true, so an agent that omits it has still
    asked for a baseline -- failing that would penalise correct behaviour."""
    expected = {"include_baseline": True}
    args = _create_args()
    del args["include_baseline"]
    assert _evaluate(args, _OK, expected=expected).baseline_correct is True


def test_explicitly_dropping_the_baseline_is_caught_when_pinned():
    expected = {"include_baseline": True}
    assert _evaluate(_create_args(baseline=False), _OK, expected=expected).baseline_correct is False


def test_an_unstated_expectation_neither_fails_nor_silently_passes():
    ev = _evaluate(_create_args(metric="anything", maql="SELECT 1"), _OK, expected={})
    assert ev.strict_pass is True
    assert ev.asserted == []


def test_a_failed_execution_is_not_a_success():
    ev = _evaluate(_create_args(), {"success": False, "error": "boom"})
    assert ev.executed is True
    assert ev.success is False
    assert ev.strict_pass is False


def test_a_spec_that_never_executed_is_triggered_but_not_executed():
    ev = _evaluate(_create_args(), None)
    assert ev.triggered is True
    assert ev.executed is False


# ── run loop ────────────────────────────────────────────────────────────────


def _run(side_effect, *, k=1, expected=None, max_iterations=4):
    client = MagicMock()
    client.create_conversation.side_effect = [f"conv-{i}" for i in range(1, k + 2)]
    client.send_message.side_effect = side_effect
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response", return_value="use revenue, +10%"),
    ):
        return run_agentic_what_if(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="What if revenue rose 10%?",
            expected_output=expected if expected is not None else _EXPECTED,
            k=k,
            max_iterations=max_iterations,
        )


def test_a_single_turn_scenario_passes():
    summary = _run([_chat(_pair())])
    assert summary.pass_at_k is True
    assert summary.best.evaluation.disambiguated is False
    assert summary.best.exit_reason is LoopExit.SUCCESS


def test_a_clarifying_question_is_answered_and_the_run_continues():
    """Observed live: 'I need to confirm which Spend calculation you want to adjust'."""
    summary = _run([_chat([], text="Which Spend metric did you mean?"), _chat(_pair())])
    assert summary.pass_at_k is True
    assert summary.best.evaluation.disambiguated is True
    assert summary.best.exit_reason is LoopExit.SUCCESS


def test_the_loop_stops_at_max_iterations_without_a_scenario():
    # triggered=False alone cannot tell this apart from a refusal -- exit_reason can.
    summary = _run([_chat([], text="Still thinking")] * 4, max_iterations=4)
    assert summary.pass_at_k is False
    assert summary.best.evaluation.triggered is False
    assert summary.best.exit_reason is LoopExit.BUDGET_EXHAUSTED


def test_an_empty_response_ends_the_run_immediately():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([], text="")
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response") as sim,
    ):
        summary = run_agentic_what_if(
            host="http://h", token="tok", workspace_id="ws1", question="q", expected_output=_EXPECTED
        )
    assert client.send_message.call_count == 1
    sim.assert_not_called()
    assert summary.best.exit_reason is LoopExit.AGENT_SILENT


def test_a_chat_error_on_a_later_run_does_not_discard_the_earlier_one():
    summary = _run([_chat(_pair()), ChatError("boom")], k=2)
    assert len(summary.run_results) == 2
    assert summary.pass_at_k is True
    assert summary.run_results[1].exit_reason is LoopExit.CHAT_ERROR


def test_a_transport_fault_mid_stream_ends_the_run_as_a_chat_error():
    """ChatClient re-raises httpx transport faults untouched mid-stream; they are GoodData's to answer for."""
    summary = _run([_chat(_pair()), httpx.RemoteProtocolError("peer closed connection")], k=2)
    assert len(summary.run_results) == 2
    assert summary.run_results[1].exit_reason is LoopExit.CHAT_ERROR


def test_a_bug_in_the_harness_is_raised_not_labelled_a_chat_error():
    """A TypeError is ours: reported as CHAT_ERROR it read as a GoodData fault and hid the bug."""
    with pytest.raises(TypeError, match="harness bug"):
        _run([TypeError("harness bug")])


def test_k_must_be_at_least_one():
    with pytest.raises(ValueError, match="k must be >= 1"):
        run_agentic_what_if(host="h", token="t", workspace_id="w", question="q", expected_output={}, k=0)


# ── evaluate_* wrapper ──────────────────────────────────────────────────────


def _evaluate_item(calls):
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(calls)
    with patch(f"{_MODULE}.ChatClient", return_value=client):
        return evaluate_agentic_what_if(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="What if revenue rose 10%?",
            expected_output=_EXPECTED,
        )


def test_detail_reports_the_adjustments_the_agent_asked_for():
    outcome = _evaluate_item(_pair())
    assert outcome.detail["actual_adjustments"][0]["metric_id"] == "revenue"
    assert outcome.detail["actual_scenario_labels"] == ["Scenario A"]
    assert outcome.detail["asserted"] == ["metric_id", "scenario_maql"]
    assert "latency_breakdown" in outcome.detail
    assert "tool_calls" in outcome.detail
    assert outcome.detail["exit_reason"] == "success"
    assert outcome.runs_passed == 1
    assert len(outcome.run_latencies_s) == outcome.runs_effective == 1
    assert all(latency >= 0 for latency in outcome.run_latencies_s)


def test_a_wrong_adjustment_raises_naming_what_the_agent_actually_did():
    with pytest.raises(WhatIfAssertionError) as exc_info:
        _evaluate_item(_pair(maql="SELECT SUM({fact/price} * 3 * {fact/quantity})"))

    error = exc_info.value
    assert "maql_correct=False" in str(error)
    assert "* 3 *" in str(error)
    assert error.runs_passed == 0
    assert error.conversation_id == "conv-1"
    assert len(error.run_latencies_s) == error.runs_effective == 1


def test_a_spec_built_on_an_earlier_turn_is_still_the_one_scored():
    """The agent may build the spec on one turn and execute it on the next -- reading only
    the current turn's calls would drop the scenario the execution actually ran and fail a
    correct run for having no adjustments."""
    summary = _run(
        [
            _chat([_tc("create_what_if_scenario", _create_args())], text="Preparing the scenario."),
            _chat(
                [_tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE)],
                parts=[_part(_create_args())],
            ),
        ]
    )

    assert summary.best.evaluation.executed is True
    assert summary.best.evaluation.metric_correct is True
    assert summary.best.evaluation.maql_correct is True
    assert summary.pass_at_k is True


def test_the_maql_must_match_on_the_adjustment_that_matched_the_metric():
    """Checking the two independently lets two failures score as a pass: a wrong adjustment
    on the right measure and a right adjustment on the wrong measure would satisfy one
    check each."""
    create = {
        "visualization_ref": "viz_1",
        "include_baseline": True,
        "scenarios": [
            {
                "label": "Scenario A",
                "adjustments": [
                    # Right metric, wrong adjustment.
                    {"metric_id": "revenue", "metric_type": "metric", "scenario_maql": "SELECT 0"},
                    # Right adjustment, wrong metric.
                    {"metric_id": "orders", "metric_type": "metric", "scenario_maql": _BASE_MAQL},
                ],
            }
        ],
    }
    ev = _evaluate(create, _OK)

    assert ev.metric_correct is True  # revenue was adjusted
    assert ev.maql_correct is False  # but not with the expected expression
    assert ev.strict_pass is False


def test_the_maql_still_matches_when_the_right_adjustment_is_on_the_right_metric():
    """The pairing must not reject a correct spec that also adjusts something else."""
    create = {
        "visualization_ref": "viz_1",
        "include_baseline": True,
        "scenarios": [
            {
                "label": "Scenario A",
                "adjustments": [
                    {"metric_id": "orders", "metric_type": "metric", "scenario_maql": "SELECT 0"},
                    {"metric_id": "revenue", "metric_type": "metric", "scenario_maql": _BASE_MAQL},
                ],
            }
        ],
    }
    assert _evaluate(create, _OK).strict_pass is True


# ── Langfuse scoring ────────────────────────────────────────────────────────


class _FakeCtx:
    """Records what the deferred Langfuse block writes, without a Langfuse."""

    def __init__(self):
        self.scores: dict[str, float] = {}
        # Not named `quality`: the method below would overwrite itself on first call.
        self.quality_call: dict = {}
        # stamp_gate_metadata writes the gate and K here, the way every other kind does.
        self.run_metadata: dict = {}

    def trace(self, _conversation_id):
        return None

    @contextmanager
    def observe(self, _trace, _run_idx, *, conversation_id=None):
        yield "trace-id"

    def score(self, _tid, *, name, value, data_type, comment=None):
        self.scores[name] = value

    def quality(self, _tid, *, strict_checks, latency_sec, cost_usd):
        self.quality_call = {"strict_checks": strict_checks, "latency_sec": latency_sec, "cost_usd": cost_usd}


def _scored(expected_output, calls=None):
    """Run one item with Langfuse on, then execute the deferred block against a fake ctx."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(calls if calls is not None else _pair())
    captured = {}

    def _capture(_link, _identity, **kwargs):
        captured.update(kwargs)

    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=_capture),
    ):
        try:
            evaluate_agentic_what_if(
                host="http://h",
                token="tok",
                workspace_id="ws1",
                question="What if revenue rose 10%?",
                expected_output=expected_output,
                langfuse=MagicMock(),
                dataset_item_id="ds-1",
            )
        except WhatIfAssertionError:
            pass  # scores are written before the pass@K raise, which is the point

    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    return ctx


def test_only_the_checks_the_fixture_pinned_are_scored():
    """An unasserted check is True internally so it cannot fail a run. Publishing that as a
    BOOLEAN 1 would claim the evaluator verified something it never looked at."""
    ctx = _scored({"metric_id": "revenue"})  # maql, scenario count, baseline unpinned

    assert ctx.scores["what_if_metric_correct"] == 1.0
    for absent in ("what_if_maql_correct", "what_if_scenario_count_correct", "what_if_baseline_correct"):
        assert absent not in ctx.scores
    # The process checks are unconditional -- they are always actually evaluated.
    assert set(ctx.scores) >= {"what_if_triggered", "what_if_executed", "what_if_success", "what_if_part_present"}
    assert "what_if_effect_correct" not in ctx.scores


def test_every_pinned_check_is_scored():
    ctx = _scored({**_EXPECTED, "scenarios": 1, "include_baseline": True})
    for name in (
        "what_if_metric_correct",
        "what_if_maql_correct",
        "what_if_scenario_count_correct",
        "what_if_baseline_correct",
    ):
        assert ctx.scores[name] == 1.0


def test_cost_is_reported_even_when_the_tool_was_never_reached():
    """A run that answered without building a scenario still spent tokens; gating cost on
    ev.triggered hid that and understated what the item cost."""
    ctx = _scored(_EXPECTED, calls=[])
    assert "cost_usd" in ctx.quality_call


# ── the gate decides the verdict, not pass@K alone ──────────────────────────
#
# run_agentic_what_if computed pass^K and the evaluator never read it, so `--gate power`
# on a flaky item passed on the strength of one good run out of K -- the precise case the
# gate exists to catch.


def _two_runs(gate=None):
    """One passing run then one failing one, which pass@K clears and pass^K must not."""
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = [_chat(_pair()), *[_chat([])] * 8]
    kwargs = {"gate": gate} if gate is not None else {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response", return_value="adjust revenue by 10%"),
    ):
        return evaluate_agentic_what_if(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="What if revenue rose 10%?",
            expected_output=_EXPECTED,
            k=2,
            **kwargs,
        )


def test_power_gate_fails_an_item_where_only_some_runs_passed():
    with pytest.raises(WhatIfAssertionError) as excinfo:
        _two_runs(gate="power")
    assert "pass^2" in str(excinfo.value)
    assert excinfo.value.runs_passed == 1
    assert excinfo.value.runs_effective == 2


def test_any_gate_still_passes_the_same_item():
    """The default is unchanged: one passing run out of K clears pass@K."""
    outcome = _two_runs(gate="any")
    assert outcome.runs_passed == 1
    assert outcome.runs_effective == 2


def test_the_default_gate_is_pass_at_k():
    assert _two_runs().runs_passed == 1


@pytest.mark.parametrize(
    ("exc", "loop_exit"),
    [
        (TurnTimeoutError("agent exceeded the 60s turn budget"), LoopExit.AGENT_TIMEOUT),
        (TurnIncompleteError("no final answer", reason="max iterations"), LoopExit.TURN_INCOMPLETE),
    ],
)
def test_the_agents_own_chat_failure_is_recorded_as_its_own_exit(exc, loop_exit):
    summary = _run([_chat(_pair()), exc], k=2)
    assert summary.run_results[1].exit_reason is loop_exit


# ── expectation validation ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ("revenue", "must be an object"),
        ({"metric_id": "revenue", "scenario_mql": "SELECT 1"}, "unknown keys"),
        ({}, "metric_id must be"),
        ({"metric_id": "metric/revenue"}, "metric_id must be"),
        ({"metric_id": []}, "metric_id must be"),
        ({"metric_id": ["revenue", ""]}, "metric_id must be"),
        ({"metric_id": "revenue", "change": 10}, "change must be"),
        ({"metric_id": "revenue", "scenario_maql": []}, "scenario_maql must be"),
        ({"metric_id": "revenue", "scenarios": True}, "scenarios must be"),
        ({"metric_id": "revenue", "scenarios": 0}, "scenarios must be"),
        ({"metric_id": "revenue", "include_baseline": "yes"}, "include_baseline must be"),
        ({"metric_id": "revenue", "expected_effect": {"metric": "revenue", "ratio": 1.1}}, "non-empty list"),
        ({"metric_id": "revenue", "expected_effect": [[]]}, r"expected_effect\[0\] must be"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "revenue"}]}, "take exactly"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": 1.1, "x": 1}]}, "take exactly"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "metric/revenue", "ratio": 1.1}]}, "metric must be"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": "1.1"}]}, "ratio must be"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": float("inf")}]}, "ratio must be"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": 10**309}]}, "ratio must be"),
        ({"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": {}}]}, "ratio must be"),
        (
            {
                "metric_id": "revenue",
                "include_baseline": False,
                "expected_effect": [{"metric": "revenue", "ratio": 1.1}],
            },
            "include_baseline cannot be false",
        ),
        (
            {"metric_id": "revenue", "scenarios": 2, "expected_effect": [{"metric": "revenue", "ratio": 1.1}]},
            "scenarios is 2",
        ),
    ],
)
def test_an_unusable_expectation_is_rejected(expected, message):
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


def test_a_full_expectation_is_accepted():
    _validate_expectation(
        {
            "test_kind": "agentic_what_if",
            "metric_id": ["total_sales", "order_amount"],
            "change": "+10% on Total Sales",
            "period": "all time",
            "scenario_maql": ["SELECT 1"],
            "scenarios": 2,
            "include_baseline": True,
            "expected_effect": [
                [{"metric": "total_sales", "ratio": 1.05}, {"metric": "net_sales", "ratio": 1.053016}],
                {"metric": "total_sales", "ratio": {"Clothing": 1.2, "Furniture": 1.0}},
            ],
        }
    )


def test_an_unusable_expectation_fails_before_any_chat():
    with patch(f"{_MODULE}.ChatClient") as client_cls, pytest.raises(ValueError, match="unknown keys"):
        evaluate_agentic_what_if(
            host="h", token="t", workspace_id="w", question="q", expected_output={"metric_id": "x", "baseline": True}
        )
    client_cls.assert_not_called()


def test_the_simulated_user_names_each_accepted_measure():
    prompt = _build_clarification_prompt("Which measure?", {"metric_id": ["total_sales", "order_amount"]})
    assert "'total_sales' or 'order_amount'" in prompt
    assert "[" not in prompt


# ── success needs every scenario ────────────────────────────────────────────


def test_a_scenario_that_failed_next_to_a_baseline_is_not_a_success():
    """The tool reports success when any run returned data, the baseline included; a
    self-referencing override fails its own run only."""
    result = _execute(
        ("Baseline", [{"revenue": 100.0}], None),
        ("Scenario A", None, "Circular dependency: metric revenue references itself"),
    )
    ev = _evaluate(_create_args(), result)
    assert ev.executed is True
    assert ev.success is False


def test_an_empty_scenario_next_to_a_baseline_with_rows_is_not_a_success():
    """An override built from two sub-selects nulls every row of a chart by category: the
    scenario comes back with no rows and no error."""
    rows = [{"product_category": "Clothing", "total_sales": 24589066.22}]
    result = _execute(("Baseline", rows, None), ("Clothing sales +20%", [], None))
    assert _evaluate(_create_args(), result, expected={}).success is False


def test_scenarios_without_a_baseline_succeed_on_their_own_data():
    result = _execute(
        ("5% Sales Growth", [{"net_sales": 266.8}], None), ("10% Sales Growth", [{"net_sales": 279.5}], None)
    )
    assert _evaluate(_create_args(scenarios=2, baseline=False), result, expected={}).success is True


def test_tool_payloads_that_are_not_objects_fail_without_crashing():
    calls = [
        _tc("create_what_if_scenario", None),
        _tc("execute_what_if_scenario", {}, json.dumps(["not", "an", "object"])),
    ]
    calls[0].parsed_arguments = lambda: ["not", "an", "object"]
    create, result = _extract_what_if_calls(calls)
    ev = _evaluate(create, result)
    assert (ev.triggered, ev.executed, ev.success, ev.metric_correct) == (True, True, False, False)


def test_an_adjustment_naming_a_list_of_metrics_fails_without_crashing():
    create = _create_args()
    create["scenarios"][0]["adjustments"][0]["metric_id"] = ["revenue"]
    ev = _evaluate(create, _OK, parts=[])
    assert ev.metric_correct is False
    assert ev.maql_correct is False


# ── effect ──────────────────────────────────────────────────────────────────
# Values as ecommerce_demo returns them; the expected ratios come from the AFM override the tool sends.

_NET_SALES = 254110992.79


def _effect(result: dict, effect: list, *, scenarios: int = 1, calls: list | None = None) -> WhatIfEvaluation:
    expected = {"metric_id": ["total_returns", "total_discounts", "total_sales"], "expected_effect": effect}
    return _evaluate(_create_args(metric="total_returns", scenarios=scenarios), result, expected=expected, calls=calls)


def test_the_effect_on_a_metric_downstream_of_the_lever_is_checked():
    """Total Returns -20% moves Net Sales by 1.003366, not by the lever's own 0.8."""
    result = _execute(
        ("Baseline", [{"net_sales": _NET_SALES}], None), ("20% Lower Returns", [{"net_sales": 254966338.942}], None)
    )
    assert _effect(result, [{"metric": "net_sales", "ratio": 1.003366}]).effect_correct is True
    assert _effect(result, [{"metric": "net_sales", "ratio": 0.8}]).effect_correct is False


def test_expected_scenarios_match_distinct_scenarios_in_any_order():
    result = _execute(
        ("Baseline", [{"net_sales": _NET_SALES}], None),
        ("20% Higher Discounts", [{"net_sales": 251900675.55}], None),
        ("10% Higher Discounts", [{"net_sales": 253005834.17}], None),
    )
    effect = [{"metric": "net_sales", "ratio": 0.995651}, {"metric": "net_sales", "ratio": 0.991302}]
    assert _effect(result, effect, scenarios=2).effect_correct is True


def test_one_scenario_cannot_satisfy_two_expected_ones():
    """Both expected entries fit the 10% scenario only; the other scenario fits neither."""
    result = _execute(
        ("Baseline", [{"net_sales": _NET_SALES}], None),
        ("10% Higher Discounts", [{"net_sales": 253005834.17}], None),
        ("50% Higher Discounts", [{"net_sales": 248585480.0}], None),
    )
    ten = {"metric": "net_sales", "ratio": 0.995651}
    effect = [ten, [ten, {"metric": "net_sales", "ratio": 0.991302}]]
    assert _effect(result, effect, scenarios=2).effect_correct is False


def test_any_alternative_may_match_the_chart_the_agent_chose():
    """'Compare revenue' may be charted as Net Sales or as Total Sales; both are correct."""
    result = _execute(
        ("Baseline", [{"net_sales": _NET_SALES}], None), ("Prices +5%", [{"net_sales": 267582958.2775}], None)
    )
    effect = [[{"metric": "total_sales", "ratio": 1.05}, {"metric": "net_sales", "ratio": 1.053016}]]
    assert _effect(result, effect).effect_correct is True
    assert _effect(result, [{"metric": "total_sales", "ratio": 1.05}]).effect_correct is False


_BY_CATEGORY = [
    {"product_category": "Audio & Video Accessories", "total_sales": 111320094.36},
    {"product_category": "Clothing", "total_sales": 24589066.22},
    {"product_category": "Home Goods", "total_sales": 15341361.42},
]


def _scaled(factors: dict[str, float]) -> list[dict]:
    return [{**r, "total_sales": r["total_sales"] * factors.get(r["product_category"], 1.0)} for r in _BY_CATEGORY]


def test_a_number_ratio_holds_on_every_row():
    uniform = _execute(
        ("Baseline", _BY_CATEGORY, None),
        ("+10%", _scaled(dict.fromkeys(("Audio & Video Accessories", "Clothing", "Home Goods"), 1.1)), None),
    )
    one_off = _execute(
        ("Baseline", _BY_CATEGORY, None), ("+10%", _scaled({"Audio & Video Accessories": 1.1, "Clothing": 1.1}), None)
    )
    effect = [{"metric": "total_sales", "ratio": 1.1}]
    assert _effect(uniform, effect).effect_correct is True
    assert _effect(one_off, effect).effect_correct is False


def test_a_ratio_per_row_label_checks_each_named_row():
    """'Clothing +20%, other categories unchanged'."""
    effect = [
        {"metric": "total_sales", "ratio": {"Clothing": 1.2, "Home Goods": 1.0, "Audio & Video Accessories": 1.0}}
    ]
    right = _execute(("Baseline", _BY_CATEGORY, None), ("Clothing +20%", _scaled({"Clothing": 1.2}), None))
    everywhere = _execute(
        ("Baseline", _BY_CATEGORY, None),
        ("All +20%", _scaled(dict.fromkeys(("Clothing", "Home Goods", "Audio & Video Accessories"), 1.2)), None),
    )
    assert _effect(right, effect).effect_correct is True
    assert _effect(everywhere, effect).effect_correct is False


def test_a_titled_field_names_its_column_by_the_title():
    """gen-ai names a result column after its field's title when the chart gives one."""
    viz = _tc(
        "create_adhoc_visualization",
        {"visualization": {"query": {"fields": {"m0": {"using": "metric/net_sales", "title": "Net Sales"}}}}},
        json.dumps({"status": "success", "ref": "viz_1"}),
    )
    result = _execute(
        ("Baseline", [{"Net Sales": _NET_SALES}], None), ("Returns -20%", [{"Net Sales": 254966338.942}], None)
    )
    assert _effect(result, [{"metric": "net_sales", "ratio": 1.003366}], calls=[viz]).effect_correct is True
    assert _effect(result, [{"metric": "net_sales", "ratio": 1.003366}]).effect_correct is False


def test_without_a_baseline_the_first_scenario_is_not_divided_into():
    """include_baseline false: no entry is the baseline, even one that would give the right ratio."""
    result = _execute(("Scenario A", [{"revenue": 100.0}], None), ("Scenario B", [{"revenue": 110.0}], None))
    expected = {"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": 1.1}]}
    create = _create_args(scenarios=2, baseline=False)
    assert _evaluate(create, result, expected=expected).effect_correct is False


def test_a_failed_scenario_has_no_effect():
    failed = _execute(("Baseline", [{"revenue": 100.0}], None), ("Scenario A", [{"revenue": 110.0}], "boom"))
    assert _effect(failed, [{"metric": "revenue", "ratio": 1.1}]).effect_correct is False


# ── the what-if part ────────────────────────────────────────────────────────


def test_the_answer_must_carry_the_part_of_the_scenario_that_ran():
    """Without the part the answer shows numbers but the UI draws no comparison."""
    assert _evaluate(_create_args(), _OK).part_present is True
    missing = _evaluate(_create_args(), _OK, parts=[])
    assert missing.part_present is False
    assert missing.strict_pass is False


def test_a_part_for_another_scenario_does_not_count():
    stale = _part(_create_args(maql="SELECT SUM({fact/price} * 1.20 * {fact/quantity})"))
    assert _evaluate(_create_args(), _OK, parts=[stale]).part_present is False


# ── what is published ───────────────────────────────────────────────────────


def test_the_effect_score_is_published_when_pinned_and_the_detail_shows_the_ratios():
    ctx = _scored({**_EXPECTED, "expected_effect": [{"metric": "revenue", "ratio": 1.1}]})
    assert ctx.scores["what_if_effect_correct"] == 1.0
    assert ctx.scores["what_if_part_present"] == 1.0

    outcome = _evaluate_item(_pair())
    assert outcome.detail["actual_effects"] == [{"label": "Scenario A", "ratios": {"revenue": {"": 1.1}}}]
    assert outcome.detail["part_present"] is True


def test_an_unchanged_row_must_stay_unchanged():
    effect = [{"metric": "total_sales", "ratio": {"Clothing": 1.2, "Home Goods": 1.0}}]
    nudged = _execute(
        ("Baseline", _BY_CATEGORY, None), ("Clothing +20%", _scaled({"Clothing": 1.2, "Home Goods": 1.001}), None)
    )
    assert _effect(nudged, effect).effect_correct is False


def test_a_scenario_that_drops_rows_does_not_hold_a_number_ratio():
    """An override restricted by a WHERE returns some rows only; the others must not be skipped."""
    effect = [{"metric": "total_sales", "ratio": 1.1}]
    partial = _execute(
        ("Baseline", _BY_CATEGORY, None),
        ("+10%", [{**_BY_CATEGORY[0], "total_sales": _BY_CATEGORY[0]["total_sales"] * 1.1}], None),
    )
    nulled = _execute(
        ("Baseline", _BY_CATEGORY, None),
        (
            "+10%",
            [{**r, "total_sales": r["total_sales"] * 1.1 if i == 0 else None} for i, r in enumerate(_BY_CATEGORY)],
            None,
        ),
    )
    assert _effect(partial, effect).effect_correct is False
    assert _effect(nulled, effect).effect_correct is False


def test_without_a_baseline_every_scenario_needs_rows():
    one_empty = _execute(("5% Sales Growth", [{"net_sales": 266.8}], None), ("10% Sales Growth", [], None))
    all_empty = _execute(("5% Sales Growth", [], None), ("10% Sales Growth", [], None))
    create = _create_args(scenarios=2, baseline=False)
    assert _evaluate(create, one_empty, expected={}).success is False
    assert _evaluate(create, all_empty, expected={}).success is False


def test_a_scenario_labelled_baseline_is_a_scenario_when_no_baseline_was_asked_for():
    result = _execute(("Baseline", [{"revenue": 110.0}], None))
    create = _create_args(baseline=False, label="Baseline")
    assert _evaluate(create, result, expected={}).success is True


def test_the_execution_is_paired_with_the_spec_its_ref_names():
    """A create the tool rejects after a run neither replaces the spec that ran nor stales it."""
    ran = _create_args()
    calls = [
        _tc("create_what_if_scenario", ran, json.dumps({"success": True, "scenario_ref": "wia_1"})),
        _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE),
        _tc("create_what_if_scenario", _create_args(metric="orders"), json.dumps({"success": False, "error": "bad"})),
    ]
    create, result = _extract_what_if_calls(calls)
    assert create is ran
    assert result == _OK
    assert _evaluate(create, result).strict_pass is True


def test_an_older_spec_run_by_its_ref_is_the_one_scored():
    first, second = _create_args(), _create_args(metric="orders")
    calls = [
        _tc("create_what_if_scenario", first, json.dumps({"success": True, "scenario_ref": "wia_1"})),
        _tc("create_what_if_scenario", second, json.dumps({"success": True, "scenario_ref": "wia_2"})),
        _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE),
    ]
    assert _extract_what_if_calls(calls)[0] is first


def test_a_previewed_saved_chart_names_its_column_by_the_measure_title():
    preview = _tc(
        "preview_existing_visualization",
        {"visualization": "net_sales_over_time"},
        json.dumps(
            {
                "status": "success",
                "ref": "viz_1",
                "title": "Net Sales Over Time",
                "measures": [{"field": "m1", "using": "metric/net_sales", "title": "Net Sales"}],
            }
        ),
    )
    result = _execute(
        ("Baseline", [{"Net Sales": _NET_SALES}], None), ("Returns -20%", [{"Net Sales": 254966338.942}], None)
    )
    assert _effect(result, [{"metric": "net_sales", "ratio": 1.003366}], calls=[preview]).effect_correct is True


def test_zero_and_negative_ratios_can_be_expected():
    _validate_expectation(
        {
            "metric_id": "cogs",
            "expected_effect": [{"metric": "gross_profit", "ratio": {"Clothing": -0.4, "Furniture": 0}}],
        }
    )
    result = _execute(("Baseline", [{"revenue": 100.0}], None), ("Stop selling", [{"revenue": 0.0}], None))
    assert (
        _evaluate(
            _create_args(), result, expected={"expected_effect": [{"metric": "revenue", "ratio": 0}]}
        ).effect_correct
        is True
    )


def test_the_simulated_user_gets_every_hint_the_item_gives():
    prompt = _build_clarification_prompt(
        "Which measure?", {"metric_id": "total_sales", "change": "+10% on Total Sales", "period": "all time"}
    )
    assert "the measure to adjust is 'total_sales'" in prompt
    assert "the adjustment is +10% on Total Sales" in prompt
    assert "the time period is all time" in prompt


def test_malformed_chart_and_part_entries_are_skipped():
    viz = _tc(
        "create_adhoc_visualization",
        {"visualization": {"query": {"fields": {"m0": {"using": "metric/net_sales"}, "a0": "label/region"}}}},
        json.dumps({"status": "success", "ref": "viz_1"}),
    )
    preview = _tc(
        "preview_existing_visualization", {}, json.dumps({"ref": "viz_1", "measures": ["junk", {"field": "m1"}]})
    )
    result = _execute(
        ("Baseline", [{"net_sales": _NET_SALES}], None), ("Returns -20%", [{"net_sales": 254966338.942}], None)
    )
    assert _effect(result, [{"metric": "net_sales", "ratio": 1.003366}], calls=[viz, preview]).effect_correct is True

    part = _part(_create_args())
    part["whatIf"]["scenarios"].insert(0, "junk")
    assert _evaluate(_create_args(), _OK, parts=[part]).part_present is True


def test_an_execution_of_a_spec_this_run_did_not_create_pairs_with_none():
    """A ref from before the collected events must not be scored against this run's spec."""
    calls = [
        _tc("create_what_if_scenario", _create_args(), json.dumps({"success": True, "scenario_ref": "wia_2"})),
        _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE),
    ]
    create, result = _extract_what_if_calls(calls)
    assert create is None
    assert result == _OK


def test_a_create_without_a_result_does_not_undo_a_finished_execution():
    ran = _create_args()
    calls = [
        _tc("create_what_if_scenario", ran, json.dumps({"success": True, "scenario_ref": "wia_1"})),
        _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE),
        _tc("create_what_if_scenario", _create_args(metric="orders")),
    ]
    assert _extract_what_if_calls(calls) == (ran, _OK)


def test_rows_are_told_apart_by_column_not_by_joined_label():
    """('A | B', 'C') and ('A', 'B | C') join to the same label but are different rows."""
    base = [{"x": "A | B", "y": "C", "s": 100.0}, {"x": "A", "y": "B | C", "s": 100.0}]
    scen = [{"x": "A | B", "y": "C", "s": 100.0}, {"x": "A", "y": "B | C", "s": 110.0}]
    result = _execute(("Baseline", base, None), ("+10%", scen, None))
    assert _effect(result, [{"metric": "s", "ratio": 1.1}]).effect_correct is False
    assert _effect(result, [{"metric": "s", "ratio": {"A | B | C": 1.1}}]).effect_correct is False


def test_a_part_for_the_same_scenarios_on_another_chart_or_baseline_does_not_count():
    create = _create_args()
    other_chart = _part(create)
    other_chart["whatIf"]["visualizationRef"] = "viz_2"
    no_baseline = _part(create)
    no_baseline["whatIf"]["includeBaseline"] = False
    assert _evaluate(create, _OK, parts=[other_chart]).part_present is False
    assert _evaluate(create, _OK, parts=[no_baseline]).part_present is False


def test_a_failed_turn_does_not_keep_an_earlier_turns_part():
    """Turn 1 builds the spec and shows its part; turn 2 fails before any answer."""
    first = _chat([_tc("create_what_if_scenario", _create_args())], text="Shall I run it?")
    summary = _run([first, ChatError("boom")])
    assert summary.best.evaluation.triggered is True
    assert summary.best.evaluation.part_present is False


def test_other_parts_beside_the_what_if_part_are_ignored():
    create = _create_args()
    assert _evaluate(create, _OK, parts=[{"type": "text", "text": "hi"}, _part(create)]).part_present is True


def test_a_cut_turn_is_scored_on_its_partial_answer():
    partial = _chat(_pair(), text="Here is the scenario.")
    error = TurnIncompleteError("no final answer", reason="cut")
    error.partial_result = partial
    summary = _run([error])
    ev = summary.best.evaluation
    assert (ev.triggered, ev.executed, ev.part_present, ev.turn_completed) == (True, True, True, False)


def test_a_rejected_create_never_pairs_with_an_execution():
    calls = [
        _tc("create_what_if_scenario", _create_args(metric="orders"), json.dumps({"success": False, "error": "bad"})),
        _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _OK_EXECUTE),
    ]
    create, result = _extract_what_if_calls(calls)
    assert create is None
    assert result == _OK


def test_a_label_naming_two_baseline_rows_matches_neither_even_if_one_dropped():
    base = [{"x": "A | B", "y": "C", "s": 100.0}, {"x": "A", "y": "B | C", "s": 100.0}]
    scen = [{"x": "A", "y": "B | C", "s": 110.0}]
    result = _execute(("Baseline", base, None), ("+10%", scen, None))
    assert _effect(result, [{"metric": "s", "ratio": {"A | B | C": 1.1}}]).effect_correct is False


def test_on_a_described_chart_the_bare_id_does_not_name_another_fields_column():
    """metric/cost is titled 'revenue'; the revenue expectation must not read the cost column."""
    viz = _tc(
        "create_adhoc_visualization",
        {
            "visualization": {
                "query": {
                    "fields": {
                        "m0": {"using": "metric/revenue", "title": "Revenue USD"},
                        "m1": {"using": "metric/cost", "title": "revenue"},
                    }
                }
            }
        },
        json.dumps({"status": "success", "ref": "viz_1"}),
    )
    result = _execute(
        ("Baseline", [{"Revenue USD": 100.0, "revenue": 50.0}], None),
        ("Cost +10%", [{"Revenue USD": 100.0, "revenue": 55.0}], None),
    )
    assert _effect(result, [{"metric": "revenue", "ratio": 1.1}], calls=[viz]).effect_correct is False
    assert _effect(result, [{"metric": "cost", "ratio": 1.1}], calls=[viz]).effect_correct is True


def test_a_number_ratio_needs_a_zero_baseline_row_to_stay_zero():
    """Scaling keeps zero at zero; an override that adds a constant moves it."""
    base = [{"c": "A", "s": 100.0}, {"c": "B", "s": 0.0}]
    effect = [{"metric": "s", "ratio": 1.1}]
    moved = _execute(("Baseline", base, None), ("+10%", [{"c": "A", "s": 110.0}, {"c": "B", "s": 500.0}], None))
    kept = _execute(("Baseline", base, None), ("+10%", [{"c": "A", "s": 110.0}, {"c": "B", "s": 0.0}], None))
    assert _effect(moved, effect).effect_correct is False
    assert _effect(kept, effect).effect_correct is True


def test_many_interchangeable_scenarios_are_matched_quickly():
    rows = [{"revenue": 100.0}]
    result = _execute(
        ("Baseline", rows, None),
        *[(f"S{i}", [{"revenue": 110.0}], None) for i in range(11)],
        ("S11", [{"revenue": 150.0}], None),
    )
    expected = {"metric_id": "revenue", "expected_effect": [{"metric": "revenue", "ratio": 1.1}] * 12}
    assert _evaluate(_create_args(scenarios=12), result, expected=expected).effect_correct is False
