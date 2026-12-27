# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import copy
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic.forecasting import (
    ForecastingAssertionError,
    _build_clarification_prompt,
    _evaluate_run,
    _extract_forecast_calls,
    _metric_uris,
    _validate_expectation,
    evaluate_agentic_forecasting,
    run_agentic_forecasting,
)
from gooddata_eval.core.models import ChatResult

_MODULE = "gooddata_eval.core.agentic.forecasting"

_EXPECTED = {"metric": "metric/spend", "forecast_period": 3}


def _viz_args(*, period=3, enabled=True, metric="metric/spend", confidence=0.95, seasonal=False) -> dict:
    return {
        "visualization": {
            "type": "line_chart",
            "title": "Spend forecast",
            "query": {
                "fields": {
                    "m_spend": {"using": metric},
                    "d_month": {"using": "label/process_date.month"},
                },
                "filter_by": {},
            },
            "metrics": ["m_spend"],
            "view_by": ["d_month"],
            "config": {
                "forecast_enabled": enabled,
                "forecast_period": period,
                "forecast_confidence": confidence,
                "forecast_seasonal": seasonal,
            },
        }
    }


def _tc(name: str, args: dict | None = None, result: str | None = None):
    tc = MagicMock()
    tc.function_name = name
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.parsed_arguments = lambda a=args: a or {}
    tc.result = result
    tc.parsed_result = lambda r=result: __import__("json").loads(r) if r else None
    return tc


_OK_FORECAST = '{"success": true, "data": {"points": [{"value": 1}], "truncated": false}, "error": null}'


def _chat(tool_calls, text="Here is the forecast.", ended=True) -> ChatResult:
    """A real ChatResult, so render_answer_text sees every field it reads."""
    result = ChatResult.model_validate({"textResponse": text, "responseId": "resp-1"})
    result.stream_ended = ended
    result.turn_wall_clock_sec = 4.2
    # Assigned after validation: these are hand-built tool-call doubles, not payload.
    result.tool_call_events = tool_calls
    return result


# ── extraction ──────────────────────────────────────────────────────────────


def test_extract_pairs_the_execute_with_the_visualization_it_followed():
    """A new chart clears the previous forecast: picking the last of each independently
    would pair a fresh visualization with a stale result."""
    calls = [
        _tc("create_adhoc_visualization", _viz_args(period=1)),
        _tc("execute_forecast", {}, _OK_FORECAST),
        _tc("create_adhoc_visualization", _viz_args(period=3)),
    ]
    viz, result = _extract_forecast_calls(calls)

    assert viz["config"]["forecast_period"] == 3
    assert result is None


def test_extract_unwraps_the_visualization_argument():
    viz, _ = _extract_forecast_calls([_tc("create_adhoc_visualization", _viz_args())])
    assert viz["type"] == "line_chart"


def test_metric_uris_resolves_aliases_and_ignores_dimensions():
    viz, _ = _extract_forecast_calls([_tc("create_adhoc_visualization", _viz_args())])
    assert _metric_uris(viz) == {"metric/spend"}


def test_metric_uris_handles_a_bare_uri_field():
    """Tool-call arguments are raw JSON, where a field may be a plain string rather than
    the object core.scoring's parsed model always has."""
    viz = {"query": {"fields": {"m": "metric/spend"}}, "metrics": ["m"]}
    assert _metric_uris(viz) == {"metric/spend"}


# ── scoring ─────────────────────────────────────────────────────────────────


def _evaluate(viz=None, result=None, expected=None, turn_completed=True):
    return _evaluate_run(viz, result, expected if expected is not None else _EXPECTED, turn_completed)


def _viz(**kw):
    return _viz_args(**kw)["visualization"]


def test_a_correct_forecast_passes_every_check():
    ev = _evaluate(_viz(), {"success": True})
    assert ev.strict_pass is True
    assert ev.asserted == ["forecast_period", "metric"]


def test_the_wrong_horizon_fails_on_period_alone():
    """The number the agent chose is in the tool call, so 'next 3 months' is checkable
    exactly -- no judge, no paraphrase tolerance."""
    ev = _evaluate(_viz(period=6), {"success": True})
    assert ev.period_correct is False
    assert ev.metric_correct is True
    assert ev.strict_pass is False


def test_forecasting_the_wrong_measure_fails_on_metric_alone():
    ev = _evaluate(_viz(metric="metric/orders"), {"success": True})
    assert ev.metric_correct is False
    assert ev.period_correct is True


def test_forecast_enabled_must_be_explicitly_true():
    """The tool refuses on forecast_enabled=false, and treats an unset value the same way,
    so only an explicit true counts."""
    assert _evaluate(_viz(enabled=None), {"success": True}).forecast_enabled is False
    assert _evaluate(_viz(enabled=False), {"success": True}).forecast_enabled is False
    assert _evaluate(_viz(enabled=True), {"success": True}).forecast_enabled is True


def test_an_unstated_expectation_neither_fails_nor_silently_passes():
    """A fixture that pins nothing must not fail, but the report has to say nothing was
    checked -- otherwise it reads identically to a run where everything matched."""
    ev = _evaluate(_viz(period=99, metric="metric/anything"), {"success": True}, expected={})
    assert ev.period_correct is True
    assert ev.metric_correct is True
    assert ev.asserted == []


def test_a_failed_execution_is_not_a_success():
    ev = _evaluate(_viz(), {"success": False, "error": "no forecast for you"})
    assert ev.executed is True
    assert ev.success is False
    assert ev.strict_pass is False


def test_never_reaching_execute_is_not_triggered_by_a_chart_alone():
    ev = _evaluate(_viz(), None)
    assert ev.executed is False
    assert ev.success is False


def test_an_integer_valued_float_period_still_matches():
    """The AAC config is JSON, so 3 may arrive as 3.0."""
    assert _evaluate(_viz(period=3.0), {"success": True}).period_correct is True


# ── run loop ────────────────────────────────────────────────────────────────


def _run(side_effect, *, k=1, expected=None, max_iterations=4):
    client = MagicMock()
    client.create_conversation.side_effect = [f"conv-{i}" for i in range(1, k + 2)]
    client.send_message.side_effect = side_effect
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="use spend, 3 months"),
    ):
        return run_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast spend for 3 months",
            expected_output=expected if expected is not None else _EXPECTED,
            k=k,
            max_iterations=max_iterations,
        )


def test_a_single_turn_forecast_passes():
    calls = [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    summary = _run([_chat(calls)])
    assert summary.pass_at_k is True
    assert summary.best.evaluation.disambiguated is False


def test_a_clarifying_question_is_answered_and_the_run_continues():
    """Observed live: the agent asks which Spend metric before building anything."""
    calls = [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    summary = _run([_chat([], text="Which Spend metric did you mean?"), _chat(calls)])
    assert summary.pass_at_k is True
    assert summary.best.evaluation.disambiguated is True


def test_the_loop_stops_at_max_iterations_without_a_forecast():
    summary = _run([_chat([], text="Still thinking")] * 4, max_iterations=4)
    assert summary.pass_at_k is False
    assert summary.best.evaluation.executed is False


def test_an_empty_response_ends_the_run_immediately():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat([], text="")
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response") as sim,
    ):
        run_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output=_EXPECTED,
        )
    assert client.send_message.call_count == 1
    sim.assert_not_called()


def test_a_chat_error_ends_the_run_and_keeps_what_the_partial_carried():
    error = RuntimeError("stream died")
    error.partial_result = _chat(
        [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    )
    summary = _run([error])
    # The forecast landed before the stream broke, so it is still scored -- but the turn
    # did not complete, which strict_pass requires.
    assert summary.best.evaluation.executed is True
    assert summary.best.evaluation.turn_completed is False


def test_a_chat_error_on_a_later_run_does_not_discard_the_earlier_one():
    calls = [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    summary = _run([_chat(calls), RuntimeError("boom")], k=2)
    assert len(summary.run_results) == 2
    assert summary.pass_at_k is True


def test_k_must_be_at_least_one():
    with pytest.raises(ValueError, match="k must be >= 1"):
        run_agentic_forecasting(host="h", token="t", workspace_id="w", question="q", expected_output={}, k=0)


# ── evaluate_* wrapper ──────────────────────────────────────────────────────


def _evaluate_item(calls):
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(calls)
    with patch(f"{_MODULE}.ChatClient", return_value=client):
        return evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast spend for 3 months",
            expected_output=_EXPECTED,
        )


def test_detail_reports_the_config_the_agent_chose():
    outcome = _evaluate_item(
        [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    )
    assert outcome.detail["actual_forecast_config"]["forecast_period"] == 3
    assert outcome.detail["actual_metrics"] == ["metric/spend"]
    assert outcome.detail["asserted"] == ["forecast_period", "metric"]
    assert "latency_breakdown" in outcome.detail
    assert outcome.runs_passed == 1


def test_a_wrong_horizon_raises_naming_what_the_agent_actually_did():
    with pytest.raises(ForecastingAssertionError) as exc_info:
        _evaluate_item(
            [_tc("create_adhoc_visualization", _viz_args(period=12)), _tc("execute_forecast", {}, _OK_FORECAST)]
        )

    error = exc_info.value
    assert "period_correct=False" in str(error)
    assert error.detail["actual_forecast_config"]["forecast_period"] == 12
    assert error.runs_passed == 0
    assert error.conversation_id == "conv-1"


# ── confidence and seasonality ──────────────────────────────────────────────


def test_confidence_is_checked_when_pinned():
    expected = {"forecast_confidence": 0.99}
    assert _evaluate(_viz(confidence=0.99), {"success": True}, expected=expected).confidence_correct is True
    assert _evaluate(_viz(confidence=0.95), {"success": True}, expected=expected).confidence_correct is False


def test_seasonality_is_checked_when_pinned():
    expected = {"forecast_seasonal": True}
    assert _evaluate(_viz(seasonal=True), {"success": True}, expected=expected).seasonal_correct is True
    assert _evaluate(_viz(seasonal=False), {"success": True}, expected=expected).seasonal_correct is False


def test_an_absent_seasonal_counts_as_the_tools_default():
    """The tool defaults seasonal to false, so an agent that leaves it alone has asked for
    a non-seasonal forecast -- failing that would penalise correct behaviour."""
    viz = _viz()
    del viz["config"]["forecast_seasonal"]
    assert _evaluate(viz, {"success": True}, expected={"forecast_seasonal": False}).seasonal_correct is True


def test_confidence_and_seasonality_are_unasserted_by_default():
    ev = _evaluate(_viz(confidence=0.5, seasonal=True), {"success": True})
    assert ev.confidence_correct is True
    assert ev.seasonal_correct is True
    assert "forecast_confidence" not in ev.asserted
    assert "forecast_seasonal" not in ev.asserted


# ── cross-turn extraction ───────────────────────────────────────────────────


def test_a_chart_built_on_an_earlier_turn_is_still_the_one_scored():
    """The agent may build the chart on one turn and forecast on the next -- reading only
    the current turn's calls would drop the visualization the forecast actually ran on and
    fail a correct run for an empty config."""
    summary = _run(
        [
            _chat([_tc("create_adhoc_visualization", _viz_args())], text="Building the chart, one moment."),
            _chat([_tc("execute_forecast", {"visualization_ref": "viz_1"}, _OK_FORECAST)]),
        ]
    )

    assert summary.best.evaluation.executed is True
    assert summary.best.evaluation.period_correct is True
    assert summary.best.evaluation.metric_correct is True
    assert summary.pass_at_k is True


# ── Langfuse scoring ────────────────────────────────────────────────────────


class _FakeCtx:
    """Records what the deferred Langfuse block writes, without a Langfuse."""

    def __init__(self):
        self.scores: dict[str, float] = {}
        # Not named `quality`: the method below would overwrite itself on first call.
        self.quality_call: dict = {}
        # stamp_gate_metadata writes the gate and K here, the way every other kind does.
        self.run_metadata: dict = {}
        # The conversation each run was observed under, so its joined root can be exported.
        self.observed_conversations: list[str | None] = []

    def trace(self, _conversation_id):
        return None

    @contextmanager
    def observe(
        self, _trace: object, _run_idx: int, *, conversation_id: str | None = None, output: object = None
    ) -> Iterator[str]:
        self.observed_conversations.append(conversation_id)
        yield "trace-id"

    def score(self, _tid, *, name, value, data_type):
        self.scores[name] = value

    def quality(self, _tid, *, strict_checks, latency_sec, cost_usd):
        self.quality_call = {"strict_checks": strict_checks, "latency_sec": latency_sec, "cost_usd": cost_usd}


def _scored(expected_output, calls=None):
    """Run one item with Langfuse on, then execute the deferred block against a fake ctx."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    default = [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    client.send_message.return_value = _chat(calls if calls is not None else default)
    captured = {}

    def _capture(_link, _identity, **kwargs):
        captured.update(kwargs)

    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=_capture),
    ):
        try:
            evaluate_agentic_forecasting(
                host="http://h",
                token="tok",
                workspace_id="ws1",
                question="Forecast spend for 3 months",
                expected_output=expected_output,
                langfuse=MagicMock(),
                dataset_item_id="ds-1",
            )
        except ForecastingAssertionError:
            pass  # scores are written before the pass@K raise, which is the point

    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    return ctx


def test_only_the_checks_the_fixture_pinned_are_scored():
    """An unasserted check is True internally so it cannot fail a run. Publishing that as a
    BOOLEAN 1 would claim the evaluator verified something it never looked at."""
    ctx = _scored({"forecast_period": 3})  # metric, confidence, seasonality unpinned

    assert ctx.scores["forecast_period_correct"] == 1.0
    for absent in ("forecast_metric_correct", "forecast_confidence_correct", "forecast_seasonal_correct"):
        assert absent not in ctx.scores
    # The process checks are unconditional -- they are always actually evaluated.
    assert set(ctx.scores) >= {"forecast_triggered", "forecast_executed", "forecast_enabled"}


def test_every_pinned_check_is_scored():
    ctx = _scored(
        {"metric": "metric/spend", "forecast_period": 3, "forecast_confidence": 0.95, "forecast_seasonal": False}
    )
    for name in (
        "forecast_period_correct",
        "forecast_metric_correct",
        "forecast_confidence_correct",
        "forecast_seasonal_correct",
    ):
        assert ctx.scores[name] == 1.0


def test_cost_is_reported_even_when_the_tool_was_never_reached():
    """A run that answered without forecasting still spent tokens; gating cost on
    ev.triggered hid that and understated what the item cost."""
    ctx = _scored(_EXPECTED, calls=[])
    assert "cost_usd" in ctx.quality_call


def test_every_turn_of_a_run_is_sent_under_the_item_scope() -> None:
    """A run that needed a clarification turn must have both turns joined under one item root.

    The scope is what the chat client stamps on each turn; opening the bare trace window left
    it unset, so gen-ai exported every turn as a trace of its own.
    """
    scope = MagicMock(name="scope")
    events: list[object] = []

    @contextmanager
    def _recording_scope(entered: object) -> Iterator[None]:
        events.append(("enter", entered))
        yield
        events.append("exit")

    clarify = _chat([], text="Which metric do you want to forecast?")
    forecast = _chat([_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)])
    replies = [clarify, forecast, clarify, forecast]

    def _send(conv_id: str, _message: str) -> ChatResult:
        events.append(("send", conv_id))
        return replies.pop(0)

    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = _send
    captured: dict[str, Any] = {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        # The window start only travels to submit_trace_scoring, which is patched below.
        patch(f"{_MODULE}.open_item_trace", return_value=(MagicMock(), object(), scope)) as open_trace,
        patch(f"{_MODULE}.item_scope", side_effect=_recording_scope),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="spend, 3 months"),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _link, _id, **kw: captured.update(kw)),
    ):
        evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast spend for 3 months",
            expected_output=_EXPECTED,
            k=2,
            langfuse=MagicMock(),
            dataset_item_id="ds-1",
        )

    sends = [("send", "conv-1")] * 2 + [("send", "conv-2")] * 2
    assert events == [("enter", scope), *sends, "exit"]
    assert open_trace.call_args.args[2] == "ds-1"
    # The scope names its runs before they run; the scores must land in the same dataset runs.
    assert open_trace.call_args.kwargs == {"suffix_runs": True}
    assert captured["suffix_runs"] is True
    assert captured["scope"] is scope
    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    assert ctx.observed_conversations == ["conv-1", "conv-2"]


# ── the gate decides the verdict, not pass@K alone ──────────────────────────
#
# Every other multi-run kind takes `gate` and asks `gate_passed(...)`. Forecasting computed
# pass^K and then ignored it, so `--gate power` on a flaky item reported a pass on the
# strength of one good run out of K -- the precise case the gate exists to catch.


def _two_runs(gate=None):
    """One passing run then one failing one, which pass@K clears and pass^K must not."""
    passing = _chat([_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)])
    failing = _chat([])
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = [passing, failing, failing, failing, failing, failing]
    kwargs = {"gate": gate} if gate is not None else {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="use spend, 3 months"),
    ):
        return evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast spend for 3 months",
            expected_output=_EXPECTED,
            k=2,
            **kwargs,
        )


def test_power_gate_fails_an_item_where_only_some_runs_passed():
    with pytest.raises(ForecastingAssertionError) as excinfo:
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
    outcome = _two_runs()
    assert outcome.runs_passed == 1


# ── the simulated user's reply ──────────────────────────────────────────────


def test_the_reply_carries_every_hint_the_fixture_pins():
    """Anything the fixture pins is also scored, so withholding it would let the harness fail
    a run on a value it refused to supply: the agent asks which confidence level to use, the
    simulated user guesses, and `confidence_correct` reports the guess as the agent's error."""
    prompt = _build_clarification_prompt(
        "Which confidence level, and should I model seasonality?",
        {
            "metric": "metric/spend",
            "forecast_period": 3,
            "granularity": "MONTH",
            "forecast_confidence": 0.8,
            "forecast_seasonal": True,
        },
    )
    assert "metric/spend" in prompt
    assert "3 periods ahead" in prompt
    assert "MONTH" in prompt
    assert "confidence level is 0.8" in prompt
    assert "seasonality should be modelled" in prompt


def test_a_pinned_false_seasonal_is_an_answer_not_an_absence():
    """`is not None`, not a truth test. `forecast_seasonal: false` is scored -- the tool
    defaults it to false -- so the simulated user has to be able to say so."""
    prompt = _build_clarification_prompt("Seasonal?", {**_EXPECTED, "forecast_seasonal": False})
    assert "seasonality should not be modelled" in prompt


def test_an_unpinned_hint_is_dropped_rather_than_asserted_as_none():
    prompt = _build_clarification_prompt("Which measure?", {"metric": "metric/spend"})
    assert "confidence" not in prompt
    assert "seasonality" not in prompt
    assert "None" not in prompt


# ── expectation validation ──────────────────────────────────────────────────

# A create_adhoc_visualization argument as the agent sends it, trimmed to the keys the evaluator
# reads. forecast_confidence and forecast_seasonal: null are what it sends when it leaves them alone.
_PROBED_RETURNS_CHART = {
    "visualization": {
        "type": "line_chart",
        "title": "Total Returns Forecast",
        "query": {
            "fields": {
                "m_total_returns": {"using": "metric/total_returns"},
                "d_return_month": {"using": "label/return_date.month"},
            },
            "filter_by": None,
            "sort_by": [{"type": "attribute_sort", "by": "d_return_month", "direction": "ASC", "aggregation": None}],
        },
        "metrics": ["m_total_returns"],
        "config": {
            "forecast_enabled": True,
            "forecast_confidence": None,
            "forecast_period": 3,
            "forecast_seasonal": None,
        },
        "view_by": ["d_return_month"],
        "segment_by": None,
    },
    "show_to_user": None,
}


@pytest.mark.parametrize(
    "expected",
    [
        {"forecast_periods": 3},  # misspelt key would assert nothing
        {"Forecast_period": 3},
        {"forecast_period": "3"},
        {"forecast_period": 0},
        {"forecast_period": True},
        {"forecast_period": 3.5},
        {"forecast_confidence": 90},  # a percentage, not a level
        {"forecast_confidence": 1},
        {"forecast_confidence": 0},
        {"forecast_confidence": True},
        {"forecast_seasonal": "false"},
        {"granularity": "fortnight"},
        {"granularity": "monthOfYear"},
        {"metric": "net_sales"},
        {"metric": []},
        {"metric": ["metric/net_sales", ""]},
        {"date_dataset": "order_date"},  # narrows a granularity check that is not there
        {"granularity": "month", "date_dataset": "label/order_date.month"},
        {"granularity": "month", "date_dataset": []},
    ],
)
def test_a_malformed_expectation_is_rejected(expected):
    with pytest.raises(ValueError):
        _validate_expectation(expected)


def test_an_expectation_that_is_not_an_object_is_rejected():
    with pytest.raises(ValueError):
        _validate_expectation(["metric/net_sales"])


@pytest.mark.parametrize(
    "expected",
    [
        {},
        {"forecast_period": None, "forecast_confidence": None, "forecast_seasonal": None, "granularity": None},
        {"metric": ["metric/net_sales", "fact/order_unit_quantity"], "forecast_period": 12},
        {"granularity": "MONTH"},  # the agent's tools write MONTH; the check compares case-blind
        {"granularity": "month", "date_dataset": ["date", "order_date"]},
        {"forecast_confidence": 0.9, "forecast_seasonal": False},
    ],
)
def test_a_well_formed_expectation_is_accepted(expected):
    _validate_expectation(expected)


def test_a_malformed_item_fails_before_any_request_or_trace_window():
    with (
        patch(f"{_MODULE}.ChatClient") as chat_client,
        patch(f"{_MODULE}.open_item_trace") as trace_window,
        pytest.raises(ValueError, match="unknown keys"),
    ):
        evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast Net Sales for the next 3 months.",
            expected_output={"forecast_periods": 3},
        )
    chat_client.assert_not_called()
    trace_window.assert_not_called()


# ── granularity ─────────────────────────────────────────────────────────────


def _probed_chart(view_using: str = "label/return_date.month") -> dict:
    viz = copy.deepcopy(_PROBED_RETURNS_CHART["visualization"])
    viz["query"]["fields"]["d_return_month"] = {"using": view_using}
    return viz


def test_the_granularity_of_a_probed_chart_is_read_from_its_view_by():
    ev = _evaluate_run(_probed_chart(), {"success": True}, {"granularity": "month"}, True)
    assert ev.granularity_correct is True
    assert ev.actual_date_attribute == "return_date.month"
    assert ev.asserted == ["granularity"]


def test_a_quarter_chart_for_a_monthly_request_fails_on_granularity_alone():
    ev = _evaluate_run(
        _probed_chart("label/return_date.quarter"),
        {"success": True},
        {"metric": "metric/total_returns", "forecast_period": 3, "granularity": "month"},
        True,
    )
    assert ev.granularity_correct is False
    assert ev.period_correct is True
    assert ev.metric_correct is True
    assert ev.strict_pass is False


def test_any_date_dataset_passes_when_the_item_does_not_name_one():
    """On ecommerce_demo date, order_date and return_date give the same numbers; the agent
    picks either, so an item that does not care must not fail one of them."""
    for using in ("label/date.month", "label/order_date.month", "attribute/return_date.month"):
        ev = _evaluate_run(_probed_chart(using), {"success": True}, {"granularity": "MONTH"}, True)
        assert ev.granularity_correct is True, using


def test_date_dataset_accepts_any_listed_dataset_and_nothing_else():
    expected = {"granularity": "month", "date_dataset": ["date", "order_date"]}
    assert _evaluate_run(_probed_chart("label/order_date.month"), {"success": True}, expected, True).granularity_correct
    ev = _evaluate_run(_probed_chart("label/return_date.month"), {"success": True}, expected, True)
    assert ev.granularity_correct is False
    assert ev.actual_date_attribute == "return_date.month"


def test_an_of_period_label_is_not_a_monthly_trend():
    ev = _evaluate_run(_probed_chart("label/date.monthOfYear"), {"success": True}, {"granularity": "month"}, True)
    assert ev.granularity_correct is False
    assert ev.actual_date_attribute is None


def test_a_bare_string_view_field_is_read_like_an_object():
    viz = _probed_chart()
    viz["query"]["fields"]["d_return_month"] = "label/return_date.month"
    assert _evaluate_run(viz, {"success": True}, {"granularity": "month"}, True).granularity_correct is True


@pytest.mark.parametrize(
    "mangle",
    [
        pytest.param(lambda v: v.pop("view_by"), id="no-view-by"),
        pytest.param(lambda v: v.update(view_by="d_return_month"), id="view-by-string"),
        pytest.param(lambda v: v.update(view_by=[7]), id="view-by-number"),
        pytest.param(lambda v: v["query"].update(fields=["d_return_month"]), id="fields-list"),
        pytest.param(lambda v: v["query"]["fields"].update(d_return_month={"using": 42}), id="using-number"),
        pytest.param(lambda v: v.update(query=None), id="no-query"),
    ],
)
def test_a_malformed_chart_fails_granularity_without_crashing(mangle):
    viz = _probed_chart()
    mangle(viz)
    ev = _evaluate_run(viz, {"success": True}, {"granularity": "month"}, True)
    assert ev.granularity_correct is False


def test_a_view_by_alias_object_is_resolved():
    viz = _probed_chart()
    viz["view_by"] = [{"field": "d_return_month"}]
    assert _evaluate_run(viz, {"success": True}, {"granularity": "month"}, True).granularity_correct is True


def test_granularity_is_unasserted_by_default():
    ev = _evaluate_run(_probed_chart("label/return_date.quarter"), {"success": True}, {}, True)
    assert ev.granularity_correct is True
    assert "granularity" not in ev.asserted


# ── confidence default ──────────────────────────────────────────────────────


def test_an_absent_confidence_is_the_tools_default():
    """An absent forecast_confidence runs at the tool's 0.95 default, so "with 95% confidence" is met."""
    chart = _probed_chart()  # forecast_confidence: None
    assert _evaluate_run(chart, {"success": True}, {"forecast_confidence": 0.95}, True).confidence_correct is True
    assert _evaluate_run(chart, {"success": True}, {"forecast_confidence": 0.9}, True).confidence_correct is False


def test_a_boolean_confidence_is_not_a_level():
    chart = _probed_chart()
    chart["config"]["forecast_confidence"] = True
    assert _evaluate_run(chart, {"success": True}, {"forecast_confidence": 0.95}, True).confidence_correct is False


# ── granularity in Langfuse and in the report ───────────────────────────────


def test_granularity_is_scored_only_when_pinned():
    unpinned = _scored({"forecast_period": 3})
    assert "forecast_granularity_correct" not in unpinned.scores
    pinned = _scored({"forecast_period": 3, "granularity": "month"})
    # _viz_args trends by label/process_date.month.
    assert pinned.scores["forecast_granularity_correct"] == 1.0
    assert pinned.quality_call["strict_checks"]["forecast_granularity_correct"] is True


def test_a_wrong_granularity_raises_naming_the_date_the_agent_used():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(
        [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    )
    with patch(f"{_MODULE}.ChatClient", return_value=client), pytest.raises(ForecastingAssertionError) as err:
        evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast spend for the next 3 quarters",
            expected_output={"forecast_period": 3, "granularity": "quarter"},
        )
    assert "granularity_correct=False" in str(err.value)
    assert "process_date.month" in str(err.value)
    assert err.value.detail["actual_date_attribute"] == "process_date.month"
    assert err.value.detail["granularity_correct"] is False


# ── date hint for the simulated user ────────────────────────────────────────


def test_the_reply_names_the_first_listed_date_dataset():
    prompt = _build_clarification_prompt(
        "Which date should the forecast use: Order date or Date?",
        {"granularity": "month", "date_dataset": ["order_date", "date"]},
    )
    assert "the date dataset to trend by has the id order_date" in prompt


def test_the_date_hint_reads_naturally_for_a_dataset_called_date():
    prompt = _build_clarification_prompt("Order date or Date?", {"granularity": "month", "date_dataset": ["date"]})
    assert "has the id date" in prompt
    assert "date date" not in prompt


def test_no_date_hint_without_date_dataset():
    prompt = _build_clarification_prompt("Which date?", {"granularity": "month"})
    assert "dataset to trend by" not in prompt


def test_a_metric_list_reads_as_alternatives_in_the_reply():
    prompt = _build_clarification_prompt("Which measure?", {"metric": ["metric/net_sales", "fact/order_unit_quantity"]})
    assert "metric/net_sales or fact/order_unit_quantity" in prompt
    assert "[" not in prompt


# ── review fixes ────────────────────────────────────────────────────────────


def test_test_kind_inside_expected_output_is_not_an_unknown_key():
    """The loader routes an item by expectedOutput.test_kind and leaves the key in place."""
    _validate_expectation({"test_kind": "agentic_forecasting", "forecast_period": 3})


@pytest.mark.parametrize("dataset", ["order_date.month", "label/order_date.month"])
def test_a_date_label_is_not_a_dataset_id(dataset):
    with pytest.raises(ValueError, match="dataset id"):
        _validate_expectation({"granularity": "month", "date_dataset": dataset})


def test_a_dataset_id_with_a_dot_is_accepted_and_matched():
    _validate_expectation({"granularity": "month", "date_dataset": "sales.date"})
    ev = _evaluate_run(
        _probed_chart("label/sales.date.month"),
        {"success": True},
        {"granularity": "month", "date_dataset": "sales.date"},
        True,
    )
    assert ev.granularity_correct is True
    assert ev.actual_date_attribute == "sales.date.month"


@pytest.mark.parametrize("viz", [None, {"config": {}}, {"config": {"clustering_enabled": True}}])
def test_without_forecast_config_a_pinned_confidence_or_seasonality_is_not_met(viz):
    """The tool's defaults apply only to a chart it would run; without one nothing was checked."""
    ev = _evaluate_run(viz, None, {"forecast_confidence": 0.95, "forecast_seasonal": False}, True)
    assert ev.confidence_correct is False
    assert ev.seasonal_correct is False


def test_detail_carries_granularity_only_when_pinned():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = _chat(
        [_tc("create_adhoc_visualization", _viz_args()), _tc("execute_forecast", {}, _OK_FORECAST)]
    )
    with patch(f"{_MODULE}.ChatClient", return_value=client):
        unpinned = evaluate_agentic_forecasting(
            host="http://h", token="tok", workspace_id="ws1", question="q", expected_output={"forecast_period": 3}
        )
        pinned = evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={"forecast_period": 3, "granularity": "month"},
        )
    assert "granularity_correct" not in unpinned.detail
    assert pinned.detail["granularity_correct"] is True


def test_a_view_by_field_that_is_not_a_date_label_is_not_a_trend():
    """Only label/ and attribute/ refs are dates; a metric or dataset ref that happens to end in .month is not."""
    for using in ("metric/sales.month", "dataset/date.month"):
        ev = _evaluate_run(_probed_chart(using), {"success": True}, {"granularity": "month"}, True)
        assert ev.granularity_correct is False, using
        assert ev.actual_date_attribute is None


def test_a_config_of_null_forecast_keys_is_not_forecast_config():
    """The strict schema makes the agent send every config key; the tool drops the nulls before it checks."""
    viz = _probed_chart()
    viz["config"] = {
        "forecast_enabled": None,
        "forecast_confidence": None,
        "forecast_period": None,
        "forecast_seasonal": None,
        "clustering_enabled": None,
        "clustering_amount": None,
    }
    ev = _evaluate_run(viz, None, {"forecast_confidence": 0.95, "forecast_seasonal": False}, True)
    assert ev.confidence_correct is False
    assert ev.seasonal_correct is False
    assert ev.forecast_enabled is False
