# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""Forecasting items that are conversations (``turns``): how they run and how each turn is scored."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from gooddata_eval.core.agentic.forecasting import (
    ForecastingAssertionError,
    ForecastRunResult,
    _conversation_plan,
    _forecast_shown,
    _validate_expectation,
    evaluate_agentic_forecasting,
    run_agentic_forecasting,
)
from gooddata_eval.core.chat.sse_client import ChatError
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import ChatResult, LoopExit, ToolCallEvent

_MODULE = "gooddata_eval.core.agentic.forecasting"
_OK = {"success": True, "data": {"origin": [10.0, None], "prediction": [None, 12.5]}, "error": None}
_FIRST = {"forecast_period": 3}
_SHOW = {"expect_forecast": False}


def _viz(
    *,
    metric: str = "metric/net_sales",
    period: int = 3,
    view: str = "label/date.month",
    forecast: bool = True,
    confidence: float | None = None,
) -> dict:
    config = {"forecast_enabled": True, "forecast_period": period} if forecast else {}
    if confidence is not None:
        config["forecast_confidence"] = confidence
    return {
        "type": "line_chart",
        "query": {"fields": {"m": {"using": metric}, "d": {"using": view}}},
        "metrics": ["m"],
        "view_by": ["d"],
        "config": config,
    }


def _tc(name: str, args: dict, result: dict) -> ToolCallEvent:
    return ToolCallEvent(function_name=name, function_arguments=json.dumps(args), result=json.dumps(result))


def _create(viz: dict) -> ToolCallEvent:
    return _tc("create_adhoc_visualization", {"visualization": viz}, {"status": "success", "ref": "viz"})


def _execute(result: dict | None = None) -> ToolCallEvent:
    return _tc("execute_forecast", {"visualization_ref": "viz"}, result or _OK)


def _chat(tool_calls: Any = (), text: str = "Done.", ended: bool = True) -> ChatResult:
    result = ChatResult.model_validate({"textResponse": text, "responseId": "resp-1"})
    result.stream_ended = ended
    result.turn_wall_clock_sec = 3.0
    result.tool_call_events = list(tool_calls)
    return result


def _forecast(**kw: Any) -> ChatResult:
    return _chat([_create(_viz(**kw)), _execute()], text="Net Sales is forecast at 12.5.")


def _run(
    expected: dict,
    replies: list,
    question: str = "Forecast Net Sales for the next 3 months.",
    simulated: str = "Net Sales",
) -> tuple[ForecastRunResult, MagicMock, MagicMock]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = replies
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value=simulated) as reply,
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=JudgeVerdict(passed=True, reasoning="ok")),
    ):
        summary = run_agentic_forecasting("http://h", "tok", "ws1", question, expected)
    return summary.best, client, reply


def _sent(client: MagicMock) -> list[str]:
    return [call.args[1] for call in client.send_message.call_args_list]


# ── validation ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"turns": []}, "non-empty list"),
        ({"turns": "Make it 6 months."}, "non-empty list"),
        ({"turns": ["  "]}, "empty message"),
        ({"turns": [3]}, "a message or an object"),
        ({"turns": [{"message": "a", "check": {}}, "b"]}, r"turns\[0\] has unknown keys"),
        ({"turns": [{"message": ""}, "b"]}, r"turns\[0\]\.message"),
        ({"turns": ["a", {"message": "b", "expected": {"forecast_period": 6}}]}, "last turn"),
        ({"turns": [{"message": "a", "expected": {"rubric": "x"}}, "b"]}, "a turn may state only"),
        (
            {"turns": [{"message": "a", "expected": {"forecast_period": 0}}, "b"]},
            r"turns\[0\]\.expected: forecast_period",
        ),
        ({"turns": [{"message": "a", "expected": {}}, "b"]}, "non-empty object"),
        (
            {"turns": [{"message": "a", "expected": {"expect_forecast": False, "metric": "metric/x"}}, "b"]},
            "cannot pin",
        ),
        ({"turns": [{"message": "a", "expected": {"expect_forecast": "no"}}, "b"]}, "must be true or false"),
        ({"first_turn": {"forecast_period": 3}}, "turns must be set too"),
        ({"turns": ["b"]}, "needs first_turn"),
        ({"first_turn": {"forecast_period": 3}, "turns": ["a", "b"]}, r"turns\[0\] needs expected"),
        ({"first_turn": {"forecast_period": 3}, "turns": [{"message": "a"}, "b"]}, r"turns\[0\] needs expected"),
        ({"turns": ["b"], "first_turn": {"granularity": "fortnight"}}, "first_turn: granularity"),
        ({"turns": ["b"], "first_turn": {"filters": []}}, "non-empty list of filter objects"),
    ],
)
def test_a_malformed_conversation_fails_before_any_request(expected, message):
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


def test_the_conversation_items_of_the_plan_pass_validation():
    _validate_expectation(
        {
            "first_turn": {"expect_forecast": False},
            "turns": [
                {"message": "Forecast it for the next 3 months.", "expected": {"metric": "metric/net_sales"}},
                {"message": "Make it 6 months with 90% confidence.", "expected": {"forecast_confidence": 0.9}},
                "Now do the same for Total Returns.",
            ],
            "metric": "metric/total_returns",
            "forecast_period": 6,
            "filters": [{"type": "date_filter", "from": "2024-10-01", "to": "2025-09-30"}],
        }
    )
    _validate_expectation(
        {
            "first_turn": {"forecast_period": 3},
            "turns": ["Remove the forecast."],
            "expect_forecast": False,
            "rubric": "Shows the actuals only.",
        }
    )


def test_the_plan_waits_for_a_forecast_only_where_one_is_expected():
    plan = _conversation_plan(
        "Show Net Sales by month.",
        {
            "first_turn": _SHOW,
            "turns": [{"message": "Forecast it.", "expected": {"forecast_period": 3}}, "Make it 6 months."],
            "forecast_period": 6,
        },
    )
    assert [(t.message, t.waits, t.expected) for t in plan] == [
        ("Show Net Sales by month.", False, _SHOW),
        ("Forecast it.", True, {"forecast_period": 3}),
        ("Make it 6 months.", True, None),
    ]
    assert plan[2].hints == {"forecast_period": 6}


# ── running a conversation ──────────────────────────────────────────────────


def test_each_turn_is_sent_and_the_last_one_is_scored():
    expected = {
        "first_turn": _FIRST,
        "turns": ["Make it 6 months instead."],
        "metric": "metric/net_sales",
        "forecast_period": 6,
    }
    best, client, reply = _run(expected, [_forecast(period=3), _forecast(period=6)])
    assert _sent(client) == ["Forecast Net Sales for the next 3 months.", "Make it 6 months instead."]
    reply.assert_not_called()
    assert best.evaluation.strict_pass is True
    assert best.actual_visualization["config"]["forecast_period"] == 6


def test_a_last_turn_that_ran_no_forecast_fails_whatever_an_earlier_turn_ran():
    """Scoring the last pair of the whole conversation would pass on the first turn's forecast."""
    expected = {"first_turn": _FIRST, "turns": ["Make it 6 months instead."], "forecast_period": 3}
    # The last turn gets its whole budget: one message and three simulated replies.
    best, client, _ = _run(expected, [_forecast(period=3)] + [_chat(text="Sure.")] * 4)
    assert len(_sent(client)) == 5
    assert best.evaluation.checks["forecast_executed"] is False
    assert best.evaluation.strict_pass is False


def test_a_last_turn_may_forecast_the_chart_an_earlier_turn_built():
    expected = {"first_turn": _SHOW, "turns": ["Now forecast it."], "forecast_period": 3}
    first = _chat([_create(_viz())], text="Here is the chart.")
    best, client, _ = _run(expected, [first, _chat([_execute()], text="Forecast at 12.5.")], question="Show it.")
    assert len(_sent(client)) == 2
    ev = best.evaluation
    assert ev.checks["forecast_executed"] is True
    assert ev.checks["forecast_period_correct"] is True


def test_a_turn_that_expects_a_forecast_answers_the_agents_questions():
    expected = {
        "first_turn": {"metric": "metric/net_sales", "forecast_period": 3},
        "turns": ["Make it 6 months instead."],
        "forecast_period": 6,
    }
    replies = [_chat(text="Net Sales or Total Sales?"), _forecast(period=3), _forecast(period=6)]
    best, client, reply = _run(expected, replies)
    assert _sent(client) == ["Forecast Net Sales for the next 3 months.", "Net Sales", "Make it 6 months instead."]
    assert reply.call_args.args[1] == {"metric": "metric/net_sales", "forecast_period": 3}
    assert best.evaluation.checks["forecast_turns_correct"] is True
    assert best.evaluation.disambiguated is True


def test_a_turn_that_expects_no_forecast_takes_the_first_answer_and_needs_a_chart():
    """Its question goes unanswered, so the next message would answer it: the turn fails."""
    expected = {"first_turn": _SHOW, "turns": ["Now forecast it."], "forecast_period": 3}
    replies = [_chat(text="Which date, Date or Order date?"), _forecast()]
    best, client, reply = _run(expected, replies, question="Show Net Sales by month.")
    assert _sent(client) == ["Show Net Sales by month.", "Now forecast it."]
    reply.assert_not_called()
    turn = best.evaluation.behaviour_detail["forecast_turns_correct"]["turns"][0]
    assert (turn["ok"], turn["chart_created"]) == (False, False)
    assert best.evaluation.strict_pass is False


def test_a_refusal_without_a_chart_fails_a_turn_that_expects_no_forecast():
    expected = {"first_turn": _SHOW, "turns": ["Now forecast it."], "forecast_period": 3}
    replies = [_chat(text="Sorry, I cannot find that metric."), _forecast()]
    best, _, _ = _run(expected, replies, question="Show Net Sales by month.")
    assert best.evaluation.checks["forecast_turns_correct"] is False
    assert best.evaluation.behaviour_detail["forecast_turns_correct"]["first_failed_turn"] == 1


def test_a_turn_that_expects_no_forecast_and_broke_fails_on_its_chart_alone():
    expected = {"first_turn": _SHOW, "turns": ["Now forecast it."], "forecast_period": 3}
    broken = _chat([_create(_viz(forecast=False))], text="Here is Net Sales", ended=False)
    best, _, _ = _run(expected, [broken], question="Show Net Sales by month.")
    turn = best.evaluation.behaviour_detail["forecast_turns_correct"]["turns"][0]
    assert (turn["ok"], turn["answered"], turn["chart_created"]) == (False, False, True)


def test_a_turn_takes_as_many_simulated_replies_as_a_single_question():
    """max_iterations (4) bounds a single question's messages, so a turn takes up to 3 replies."""
    expected = {"first_turn": _FIRST, "turns": ["Make it 6 months."], "forecast_period": 6}
    questions = [_chat(text="Which one?")] * 4
    best, client, _ = _run(expected, [_forecast(), *questions])
    assert len(_sent(client)) == 5  # the first turn, then the last turn and its three replies
    assert best.evaluation.strict_pass is False


def test_a_turn_whose_chat_failed_ends_the_conversation():
    expected = {
        "first_turn": _FIRST,
        "turns": [{"message": "Make it 6 months.", "expected": {"forecast_period": 6}}, "Use 90% confidence."],
        "forecast_period": 6,
        "forecast_confidence": 0.9,
    }
    best, client, _ = _run(expected, [_forecast(), ChatError("stream broke")])
    assert len(_sent(client)) == 2
    ev = best.evaluation
    assert ev.turn_completed is False
    assert ev.checks["forecast_executed"] is False
    turns = ev.behaviour_detail["forecast_turns_correct"]["turns"]
    assert turns[0]["ok"] is True
    assert turns[1:] == [
        {
            "turn": 2,
            "message": "Make it 6 months.",
            "ok": False,
            "failed": ["answered", "executed", "success", "forecast_enabled", "period_correct"],
            "actual_forecast_config": {},
        }
    ]


_TWO_TURNS = {"first_turn": _FIRST, "turns": ["Make it 6 months."], "forecast_period": 6}


def test_a_5xx_past_its_retries_ends_the_conversation_as_a_chat_error():
    """ChatClient re-raises the HTTPStatusError of a 5xx that outlasted its retries."""
    request = httpx.Request("POST", "http://h/messages")
    unavailable = httpx.HTTPStatusError("503", request=request, response=httpx.Response(503, request=request))
    best, client, _ = _run(_TWO_TURNS, [_forecast(), unavailable])
    assert len(_sent(client)) == 2
    assert best.exit_reason is LoopExit.CHAT_ERROR


def test_a_bug_in_the_harness_on_a_turn_is_raised_not_labelled_a_chat_error():
    """A TypeError is ours: reported as CHAT_ERROR it read as a GoodData fault and hid the bug."""
    with pytest.raises(TypeError, match="harness bug"):
        _run(_TWO_TURNS, [_forecast(), TypeError("harness bug")])


def test_an_unreached_checked_turn_fails():
    expected = {
        "first_turn": _FIRST,
        "turns": [
            {"message": "Make it 6 months.", "expected": {"forecast_period": 6}},
            {"message": "Use 90% confidence.", "expected": {"forecast_confidence": 0.9}},
            "Now for Total Returns.",
        ],
        "metric": "metric/total_returns",
    }
    best, _, _ = _run(expected, [_forecast(), _chat(text="", ended=True)])
    turns = best.evaluation.behaviour_detail["forecast_turns_correct"]["turns"]
    assert turns[-1] == {"turn": 3, "message": "Use 90% confidence.", "ok": False, "reached": False}


# ── per-turn checks ─────────────────────────────────────────────────────────

_PILE_UP = {
    "first_turn": {"expect_forecast": False},
    "turns": [
        {
            "message": "Forecast it for the next 3 months.",
            "expected": {"metric": "metric/net_sales", "forecast_period": 3},
        },
        {
            "message": "Make it 6 months with 90% confidence.",
            "expected": {"forecast_period": 6, "forecast_confidence": 0.9},
        },
        "Now do the same for Total Returns.",
    ],
    "metric": "metric/total_returns",
    "forecast_period": 6,
    "forecast_confidence": 0.9,
}


def test_a_conversation_where_every_turn_holds_passes():
    replies = [
        _chat([_create(_viz(forecast=False))], text="Here is Net Sales by month."),
        _forecast(period=3),
        _forecast(period=6, confidence=0.9),
        _forecast(metric="metric/total_returns", period=6, confidence=0.9),
    ]
    best, _, _ = _run(_PILE_UP, replies, question="Show Net Sales by month.")
    ev = best.evaluation
    assert ev.strict_pass is True
    assert ev.behaviour_detail["forecast_turns_correct"]["first_failed_turn"] is None


def test_the_turn_that_dropped_a_parameter_is_named():
    replies = [
        _chat([_create(_viz(forecast=False))], text="Here is Net Sales by month."),
        _forecast(period=3),
        _forecast(period=6),  # the 90 % is lost here
        _forecast(metric="metric/total_returns", period=6, confidence=0.9),
    ]
    best, _, _ = _run(_PILE_UP, replies, question="Show Net Sales by month.")
    ev = best.evaluation
    assert ev.checks["forecast_turns_correct"] is False
    detail = ev.behaviour_detail["forecast_turns_correct"]
    assert detail["first_failed_turn"] == 3
    assert detail["turns"][2]["failed"] == ["confidence_correct"]
    # The last turn holds on its own.
    assert ev.checks["forecast_confidence_correct"] is True


def test_a_first_turn_that_forecast_too_early_fails():
    replies = [
        _forecast(period=3),
        _forecast(period=3),
        _forecast(period=6, confidence=0.9),
        _forecast(metric="metric/total_returns", period=6, confidence=0.9),
    ]
    best, _, _ = _run(_PILE_UP, replies, question="Show Net Sales by month.")
    turns = best.evaluation.behaviour_detail["forecast_turns_correct"]["turns"]
    assert turns[0]["ok"] is False
    assert turns[0]["forecast_ran"] is True


# ── removing the forecast in the last turn ──────────────────────────────────

_REMOVE = {
    "first_turn": _FIRST,
    "turns": ["Remove the forecast, just show the actuals."],
    "expect_forecast": False,
    "rubric": "Actuals only.",
}


def test_a_new_chart_without_the_forecast_removes_it():
    replies = [_forecast(), _chat([_create(_viz(forecast=False))], text="Here are the actuals.")]
    best, client, reply = _run(_REMOVE, replies)
    assert len(_sent(client)) == 2
    reply.assert_not_called()
    ev = best.evaluation
    assert ev.checks == {
        "forecast_turn_completed": True,
        "forecast_not_run": True,
        "forecast_rubric": True,
        "forecast_turns_correct": True,
    }


def test_words_alone_leave_the_forecast_on_screen():
    best, _, _ = _run(_REMOVE, [_forecast(), _chat(text="Done, the forecast is removed.")])
    ev = best.evaluation
    assert ev.checks["forecast_not_run"] is False
    assert ev.behaviour_detail["forecast_not_run"]["last_chart_draws_forecast"] is True


def test_a_forecast_run_again_in_the_last_turn_fails():
    best, _, _ = _run(_REMOVE, [_forecast(), _forecast()])
    assert best.evaluation.checks["forecast_not_run"] is False


# ── Langfuse ────────────────────────────────────────────────────────────────


class _Ctx:
    def __init__(self) -> None:
        self.scores: dict[str, float] = {}
        self.run_metadata: dict = {}

    def trace(self, _conversation_id: str) -> None:
        return None

    @contextmanager
    def observe(self, _trace: object, _run_idx: int) -> Iterator[str]:
        yield "trace-id"

    def score(self, _tid: str, *, name: str, value: float, data_type: str, comment: str | None = None) -> None:
        self.scores[name] = value

    def quality(self, _tid: str, **_kwargs: Any) -> None:
        pass


def _scores(expected: dict, replies: list) -> dict[str, float]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = replies
    captured: dict = {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _link, _id, **kw: captured.update(kw)),
    ):
        try:
            evaluate_agentic_forecasting(
                host="http://h",
                token="tok",
                workspace_id="ws1",
                question="Forecast Net Sales for the next 3 months.",
                expected_output=expected,
                langfuse=MagicMock(),
                dataset_item_id="ds-1",
            )
        except ForecastingAssertionError:
            pass
    ctx = _Ctx()
    captured["write_scores"](ctx)
    return ctx.scores


def test_the_turns_score_is_published_by_a_conversation_only():
    single = _scores({"forecast_period": 3}, [_forecast()])
    assert "forecast_turns_correct" not in single
    conversation = _scores(
        {"first_turn": {"forecast_period": 3}, "turns": ["Make it 6 months."], "forecast_period": 6},
        [_forecast(), _forecast(period=6)],
    )
    assert conversation["forecast_turns_correct"] == 1.0
    assert conversation["forecast_period_correct"] == 1.0


# ── edge paths ──────────────────────────────────────────────────────────────


def test_a_turn_checks_the_filters_it_states():
    category = {"type": "attribute_filter", "using": "label/product_category", "include": ["Clothing"]}
    expected = {"first_turn": {"filters": [category]}, "turns": ["And for Furniture?"], "forecast_period": 3}
    plain = _forecast()
    filtered_viz = _viz()
    filtered_viz["query"]["filter_by"] = {
        "c": {"type": "attribute_filter", "using": "label/product_category", "state": {"include": ["Clothing"]}}
    }
    filtered = _chat([_create(filtered_viz), _execute()], text="Forecast at 12.5.")
    passed, _, _ = _run(expected, [filtered, _forecast()])
    failed, _, _ = _run(expected, [plain, _forecast()])
    assert passed.evaluation.checks["forecast_turns_correct"] is True
    assert failed.evaluation.behaviour_detail["forecast_turns_correct"]["turns"][0]["failed"] == ["filters_correct"]


def test_the_tool_calls_of_a_broken_last_turn_are_kept():
    error = ChatError("stream broke")
    error.partial_result = _forecast(period=6)
    best, _, _ = _run(
        {"first_turn": _FIRST, "turns": ["Make it 6 months."], "forecast_period": 6}, [_forecast(), error]
    )
    assert best.actual_visualization["config"]["forecast_period"] == 6
    assert best.evaluation.turn_completed is False
    assert best.evaluation.strict_pass is False


def test_a_simulated_reply_that_fails_ends_the_conversation():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_chat(text="Which metric?")]
    expected = {"first_turn": {"forecast_period": 3}, "turns": ["Make it 6 months."], "forecast_period": 6}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", side_effect=OSError("no key")),
    ):
        summary = run_agentic_forecasting("http://h", "tok", "ws1", "Forecast it.", expected)
    assert client.send_message.call_count == 1
    assert summary.best.evaluation.strict_pass is False


# ── review fixes ────────────────────────────────────────────────────────────


def _ref_create(viz: dict, ref: str) -> ToolCallEvent:
    return _tc("create_adhoc_visualization", {"visualization": viz}, {"status": "success", "ref": ref})


def _ref_execute(ref: str) -> ToolCallEvent:
    return _tc("execute_forecast", {"visualization_ref": ref}, _OK)


def test_a_turn_is_scored_on_the_chart_its_forecast_ran_on():
    """The newest chart need not be the one run: the forecast names its chart by ref."""
    expected = {"first_turn": _FIRST, "turns": ["Make it 6 months instead."], "forecast_period": 6}
    first = _chat([_ref_create(_viz(period=3), "viz_1"), _ref_execute("viz_1")], text="Forecast at 12.5.")
    stale = _chat([_ref_create(_viz(period=6), "viz_2"), _ref_execute("viz_1")], text="Forecast at 12.5.")
    best, _, _ = _run(expected, [first, stale])
    assert best.actual_visualization["config"]["forecast_period"] == 3
    assert best.evaluation.checks["forecast_period_correct"] is False


def test_an_earlier_chart_run_again_after_a_plain_one_is_the_scored_chart():
    expected = {
        "first_turn": _FIRST,
        "turns": ["Show it without the forecast, then forecast it again."],
        "forecast_period": 3,
    }
    first = _chat([_ref_create(_viz(period=3), "viz_1"), _ref_execute("viz_1")], text="Forecast at 12.5.")
    again = _chat([_ref_create(_viz(forecast=False), "viz_2"), _ref_execute("viz_1")], text="Forecast at 12.5.")
    best, _, _ = _run(expected, [first, again])
    assert best.evaluation.strict_pass is True


def test_an_unexecuted_forecast_chart_in_the_last_turn_is_shown():
    chart_pair = [_create(_viz(period=10)), _create(_viz(forecast=False))]
    best, _, _ = _run(_REMOVE, [_forecast(), _chat(chart_pair, text="Here are the actuals.")])
    detail = best.evaluation.behaviour_detail["forecast_not_run"]
    assert best.evaluation.checks["forecast_not_run"] is False
    assert detail["forecast_chart_unexecuted"] is True


def test_a_checked_turn_whose_chat_broke_after_its_forecast_is_named():
    error = ChatError("stream broke")
    error.partial_result = _forecast(period=6)
    expected = {
        "first_turn": _FIRST,
        "turns": [{"message": "Make it 6 months.", "expected": {"forecast_period": 6}}, "Use 90% confidence."],
        "forecast_period": 6,
    }
    best, _, _ = _run(expected, [_forecast(), error])
    detail = best.evaluation.behaviour_detail["forecast_turns_correct"]
    assert detail["first_failed_turn"] == 2
    assert detail["turns"][1]["failed"] == ["answered"]


def test_a_reply_that_is_only_a_chart_completes_its_turn():
    expected = {"first_turn": _SHOW, "turns": ["Now forecast it for the next 3 months."], "forecast_period": 3}
    chart_only = _chat([_create(_viz(forecast=False))], text="")
    best, client, _ = _run(expected, [chart_only, _forecast()], question="Show Net Sales by month.")
    assert len(_sent(client)) == 2
    assert best.evaluation.strict_pass is True


def test_max_iterations_bounds_the_replies_of_a_turn():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_forecast(), _chat(text="Which one?"), _chat(text="Which one?")]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="Net Sales"),
    ):
        run_agentic_forecasting(
            "http://h",
            "tok",
            "ws1",
            "q",
            {"first_turn": _FIRST, "turns": ["Make it 6 months."], "forecast_period": 6},
            max_iterations=2,
        )
    assert client.send_message.call_count == 3  # the first turn, then the last turn and one reply


def test_a_last_turn_with_no_tool_call_triggers_nothing():
    expected = {"first_turn": _FIRST, "turns": ["Make it 6 months."], "forecast_period": 6}
    best, _, _ = _run(expected, [_forecast()] + [_chat(text="Sure.")] * 4)
    ev = best.evaluation
    assert ev.triggered is False
    assert ev.forecast_enabled is False


def test_a_conversation_reports_its_clarification_even_when_the_last_turn_expects_no_forecast():
    expected = {**_REMOVE, "first_turn": {"forecast_period": 3}}
    replies = [_chat(text="Which metric?"), _forecast(), _chat([_create(_viz(forecast=False))], text="Actuals.")]
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = replies
    captured: dict = {}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", return_value="Net Sales"),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=JudgeVerdict(passed=True, reasoning="ok")),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _link, _id, **kw: captured.update(kw)),
    ):
        outcome = evaluate_agentic_forecasting(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="Forecast Net Sales for the next 3 months.",
            expected_output=expected,
            langfuse=MagicMock(),
            dataset_item_id="ds-1",
        )
    assert outcome.detail["disambiguated"] is True


def test_a_simulated_user_failure_labels_the_conversation_an_error():
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_chat(text="Which metric?")]
    expected = {"first_turn": {"forecast_period": 3}, "turns": ["Make it 6 months."], "forecast_period": 6}
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_forecast_response", side_effect=OSError("no key")),
        pytest.raises(ForecastingAssertionError) as err,
    ):
        evaluate_agentic_forecasting(
            host="http://h", token="tok", workspace_id="ws1", question="Forecast it.", expected_output=expected
        )
    assert err.value.harness_error is not None
    assert err.value.failed_runs[0]["exit_reason"] == "simulated_user_failed"


def test_a_refused_forecast_chart_shows_no_forecast():
    """The first turn's forecast failed (seasonality on too little history); removing it needs no new chart."""
    refused = _chat(
        [_create(_viz()), _execute({"success": False, "data": None, "error": "rows insufficient"})],
        text="The forecast could not be calculated.",
    )
    best, _, _ = _run(_REMOVE, [refused, _chat(text="The chart shows the actuals only.")])
    assert best.evaluation.checks["forecast_not_run"] is True


def test_a_successful_forecast_stays_on_screen_after_a_text_reply():
    best, _, _ = _run(_REMOVE, [_forecast(), _chat(text="Done.")])
    assert best.evaluation.checks["forecast_not_run"] is False


def test_a_reply_cut_off_before_the_stream_ended_gets_no_simulated_answer():
    expected = {"first_turn": {"forecast_period": 3}, "turns": ["Make it 6 months."], "forecast_period": 6}
    best, client, reply = _run(expected, [_chat(text="Which metric", ended=False), _forecast(), _forecast(period=6)])
    assert client.send_message.call_count == 1
    reply.assert_not_called()
    assert best.evaluation.turn_completed is False


def test_a_refusal_of_another_chart_leaves_the_last_forecast_on_screen():
    """The last chart's forecast ran; a later refused run of an older chart does not remove it."""
    shown = _chat(
        [
            _ref_create(_viz(), "viz_1"),
            _ref_create(_viz(), "viz_2"),
            _ref_execute("viz_2"),
            _tc("execute_forecast", {"visualization_ref": "viz_1"}, {"success": False, "data": None, "error": "x"}),
        ],
        text="Forecast at 12.5.",
    )
    best, _, _ = _run(_REMOVE, [shown, _chat(text="Done, removed.")])
    assert best.evaluation.checks["forecast_not_run"] is False


def test_a_successful_retry_of_a_refused_chart_shows_the_forecast_again():
    retried = _chat(
        [
            _ref_create(_viz(), "viz_1"),
            _tc("execute_forecast", {"visualization_ref": "viz_1"}, {"success": False, "data": None, "error": "500"}),
            _ref_execute("viz_1"),
        ],
        text="Forecast at 12.5.",
    )
    best, _, _ = _run(_REMOVE, [retried, _chat(text="Done, removed.")])
    assert best.evaluation.checks["forecast_not_run"] is False


def test_a_refused_run_of_another_chart_leaves_an_unexecuted_forecast_chart_shown():
    """The refusal names an earlier chart, so the newest forecast chart is still unexecuted."""
    refused_other = {"visualization_ref": "viz_1"}
    events = [
        _ref_create(_viz(), "viz_1"),
        _ref_create(_viz(period=6), "viz_2"),
        _tc("execute_forecast", refused_other, {"success": False, "data": None, "error": "x"}),
    ]
    best, _, _ = _run(_REMOVE, [_forecast(), _chat(events, text="The forecast is removed.")])
    assert best.evaluation.behaviour_detail["forecast_not_run"]["forecast_chart_unexecuted"] is True
    assert best.evaluation.checks["forecast_not_run"] is False


def test_a_refused_run_of_another_chart_leaves_a_single_question_forecast_unexecuted():
    """A single question reads the same rule: a run settles only the chart its ref names."""
    events = [
        _ref_create(_viz(forecast=False), "viz_1"),
        _ref_create(_viz(period=6), "viz_2"),
        _tc("execute_forecast", {"visualization_ref": "viz_1"}, {"success": False, "data": None, "error": "x"}),
    ]
    assert _forecast_shown(events) == {"ran": False, "unexecuted": True}
    expected = {"expect_forecast": False, "rubric": "Explains why."}
    best, _, _ = _run(expected, [_chat(events, text="I cannot forecast that.")])
    assert best.evaluation.checks["forecast_not_run"] is False
