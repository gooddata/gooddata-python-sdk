# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""What-if conversations: ``turns`` and ``first_turn``."""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic.what_if import (
    AgenticWhatIfSummary,
    _validate_expectation,
    run_agentic_what_if,
)
from gooddata_eval.core.chat.sse_client import TurnIncompleteError
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import ChatResult

from tests.test_agentic_what_if_behaviour import _PASS, _adhoc, _chat, _part, _published, _tc

_MODULE = "gooddata_eval.core.agentic.what_if"
_BASE: list[dict[str, Any]] = [
    {"product_category": "Clothing", "total_sales": 100.0},
    {"product_category": "Furniture", "total_sales": 50.0},
]


def _spec(factor: float, ref: str = "viz_1", labels: tuple[str, ...] | None = None) -> dict:
    """A create spec on Total Sales, one scenario per label (default: one, named after the factor)."""
    labels = labels or (f"x{factor}",)
    maql = f"SELECT {{metric/order_amount}} * {factor}"
    return {
        "visualization_ref": ref,
        "include_baseline": True,
        "scenarios": [
            {
                "label": label,
                "adjustments": [{"metric_id": "total_sales", "metric_type": "metric", "scenario_maql": maql}],
            }
            for label in labels
        ],
    }


def _scenario(
    factors: tuple[float, ...], *, ref: str = "wia_1", chart: bool = True, viz: str = "viz_1", part: bool = True
) -> ChatResult:
    """One answer that builds a chart (optionally), creates a scenario per factor and runs it."""
    spec = _spec(factors[0], viz, tuple(f"x{f}" for f in factors))
    runs = [{"label": "Baseline", "data": {"columns": [], "rows": _BASE}, "error": None}] + [
        {
            "label": f"x{f}",
            "data": {"columns": [], "rows": [{**row, "total_sales": float(row["total_sales"]) * f} for row in _BASE]},
            "error": None,
        }
        for f in factors
    ]
    calls: list[Any] = []
    if chart:
        calls.append(_adhoc({"m": {"using": "metric/total_sales"}, "a": {"using": "label/product_category"}}, viz))
    calls += [
        _tc("create_what_if_scenario", spec, {"success": True, "scenario_ref": ref}),
        _tc("execute_what_if_scenario", {"scenario_ref": ref}, {"success": True, "scenario_results": runs}),
    ]
    return _chat(calls, text=f"Total Sales under {factors}.", parts=[_part(spec)] if part else [])


def _rerun(ref: str = "wia_1", factor: float = 1.1) -> ChatResult:
    """An answer that runs a scenario an earlier turn created, without a new create."""
    runs = [
        {"label": "Baseline", "data": {"columns": [], "rows": _BASE}, "error": None},
        {
            "label": f"x{factor}",
            "data": {"columns": [], "rows": [{**r, "total_sales": float(r["total_sales"]) * factor} for r in _BASE]},
            "error": None,
        },
    ]
    execute = _tc("execute_what_if_scenario", {"scenario_ref": ref}, {"success": True, "scenario_results": runs})
    return _chat([execute], text="Here it is again.", parts=[_part(_spec(factor))])


_UP_10 = {"metric_id": ["total_sales", "order_amount"], "expected_effect": [{"metric": "total_sales", "ratio": 1.1}]}
_F2 = {
    "first_turn": _UP_10,
    "turns": ["Now try 20% instead."],
    "metric_id": ["total_sales", "order_amount"],
    "expected_effect": [{"metric": "total_sales", "ratio": 1.2}],
}


def _run(
    side_effect: list, expected: dict, *, verdict: JudgeVerdict = _PASS, max_iterations: int = 4
) -> tuple[AgenticWhatIfSummary, MagicMock, MagicMock, MagicMock]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = side_effect
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response", return_value="Use Total Sales.") as simulate,
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=verdict) as score,
    ):
        summary = run_agentic_what_if(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="What if Total Sales grew by 10%?",
            expected_output=expected,
            max_iterations=max_iterations,
        )
    return summary, client, simulate, score


# ── validation ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "expected, message",
    [
        ({**_UP_10, "first_turn": _UP_10}, "turns must be set too"),
        ({**_F2, "turns": []}, "turns must be a non-empty list"),
        ({**_F2, "turns": "Now try 20%."}, "turns must be a non-empty list"),
        ({**_F2, "turns": ["  "]}, r"turns\[0\] is an empty message"),
        ({**_F2, "turns": [5]}, r"turns\[0\] must be a message"),
        ({**_F2, "turns": [{"message": "x", "check": {}}]}, "unknown keys"),
        ({**_F2, "turns": [{"expected": _UP_10}, "y"]}, r"turns\[0\].message must be"),
        ({**_F2, "turns": [{"message": "x", "expected": _UP_10}]}, "is the last turn"),
        ({k: v for k, v in _F2.items() if k != "first_turn"}, "needs first_turn"),
        ({**_F2, "turns": ["Add 30%.", "Now by month."]}, r"turns\[0\] needs expected"),
        ({**_F2, "first_turn": {}}, "first_turn must be a non-empty object"),
        ({**_F2, "first_turn": {**_UP_10, "rubric": "x"}}, "a turn may state only"),
        ({**_F2, "first_turn": {"expect_scenario": False, "metric_id": "total_sales"}}, "cannot pin"),
        ({**_F2, "first_turn": {"scenarios": 1}}, "first_turn.metric_id must be"),
        ({**_F2, "first_turn": {"expect_scenario": "no"}}, "first_turn.expect_scenario must be"),
        (
            {**_F2, "first_turn": {"metric_id": "total_sales", "expected_effect": [{"metric": "total_sales"}]}},
            r"first_turn.expected_effect\[0\] alternatives",
        ),
    ],
)
def test_an_unusable_conversation_is_rejected(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


@pytest.mark.parametrize(
    "expected",
    [
        _F2,
        # F3: the follow-up adds a scenario next to the first.
        {"first_turn": _UP_10, "turns": ["Add a 30% scenario next to it."], "metric_id": "total_sales", "scenarios": 2},
        # F4: the follow-up asks for a recommendation, which runs no new scenario.
        {
            "first_turn": {"metric_id": "total_discounts", "scenarios": 2},
            "turns": ["Which one would you recommend and why?"],
            "expect_scenario": False,
            "rubric": "Recommends one scenario with its Net Sales.",
        },
        # A middle turn that expects no scenario.
        {
            "first_turn": _UP_10,
            "turns": [{"message": "What does it mean?", "expected": {"expect_scenario": False}}, "Now 20%."],
            "metric_id": "total_sales",
        },
    ],
)
def test_a_conversation_is_accepted(expected: dict) -> None:
    _validate_expectation(expected)


# ── each turn is scored on what it ran ──────────────────────────────────────


def test_a_follow_up_scenario_passes_turn_by_turn() -> None:
    summary, client, simulate, _ = _run([_scenario((1.1,)), _scenario((1.2,), ref="wia_2", chart=False)], _F2)
    ev = summary.best.evaluation
    assert ev.strict_pass is True
    assert ev.turns_correct is True
    assert ev.behaviour_detail["what_if_turns_correct"]["first_failed_turn"] is None
    assert [c.args[1] for c in client.send_message.call_args_list] == [
        "What if Total Sales grew by 10%?",
        "Now try 20% instead.",
    ]
    simulate.assert_not_called()
    create_args = summary.best.actual_create_args
    assert create_args is not None
    assert create_args["scenarios"][0]["label"] == "x1.2"


def test_a_last_turn_that_ran_nothing_gets_no_credit_from_an_earlier_turn() -> None:
    summary, *_ = _run([_scenario((1.1,)), _chat([], text="Sure, 20% would be higher.")], _F2)
    ev = summary.best.evaluation
    assert ev.executed is False
    assert ev.strict_pass is False


def test_a_last_turn_may_run_a_scenario_an_earlier_turn_created() -> None:
    expected = {**_F2, "expected_effect": [{"metric": "total_sales", "ratio": 1.1}]}
    summary, *_ = _run([_scenario((1.1,)), _rerun()], expected)
    assert summary.best.evaluation.strict_pass is True


def test_a_failed_first_turn_fails_the_conversation() -> None:
    expected = {**_F2, "first_turn": {**_UP_10, "expected_effect": [{"metric": "total_sales", "ratio": 1.3}]}}
    summary, *_ = _run([_scenario((1.1,)), _scenario((1.2,), ref="wia_2", chart=False)], expected)
    ev = summary.best.evaluation
    assert ev.turns_correct is False
    detail = ev.behaviour_detail["what_if_turns_correct"]
    assert detail["first_failed_turn"] == 1
    assert detail["turns"][0]["failed"] == ["effect_correct"]
    assert detail["turns"][0]["actual_effects"] == [
        {"label": "x1.1", "ratios": {"total_sales": {"Clothing": 1.1, "Furniture": 1.1}}}
    ]


def test_each_turn_must_carry_its_whatif_part() -> None:
    summary, *_ = _run([_scenario((1.1,), part=False), _scenario((1.2,), ref="wia_2", chart=False)], _F2)
    turn = summary.best.evaluation.behaviour_detail["what_if_turns_correct"]["turns"][0]
    assert turn["failed"] == ["part_present"]


def test_a_question_in_a_turn_is_answered_from_that_turns_hints() -> None:
    summary, client, simulate, _ = _run(
        [_chat([], text="Which measure?"), _scenario((1.1,)), _scenario((1.2,), ref="wia_2", chart=False)], _F2
    )
    assert summary.best.evaluation.strict_pass is True
    assert summary.best.evaluation.disambiguated is True
    assert simulate.call_args.args == ("Which measure?", _UP_10)
    assert client.send_message.call_args_list[2].args[1] == "Now try 20% instead."


def test_a_turn_that_ran_out_of_replies_fails_its_check_and_the_conversation_goes_on() -> None:
    side_effect = [
        _chat([], text="Which measure?"),
        _chat([], text="Still, which one?"),
        _scenario((1.2,), ref="wia_2"),
    ]
    summary, client, *_ = _run(side_effect, _F2, max_iterations=2)
    ev = summary.best.evaluation
    assert ev.behaviour_detail["what_if_turns_correct"]["first_failed_turn"] == 1
    assert client.send_message.call_count == 3
    assert summary.best.exit_reason.value == "success"


def test_a_last_turn_that_ran_out_of_replies_is_budget_exhausted() -> None:
    side_effect = [_scenario((1.1,)), _chat([], text="Which one?"), _chat([], text="Which one, again?")]
    summary, *_ = _run(side_effect, _F2, max_iterations=2)
    assert summary.best.exit_reason.value == "budget_exhausted"
    assert summary.best.evaluation.strict_pass is False


def test_a_turn_that_broke_off_ends_the_conversation() -> None:
    partial = _chat([], text="", ended=False)
    summary, client, *_ = _run([TurnIncompleteError("cut", partial_result=partial)], _F2)
    ev = summary.best.evaluation
    assert client.send_message.call_count == 1
    assert ev.turn_completed is False
    assert ev.behaviour_detail["what_if_turns_correct"]["turns"][0]["ok"] is False
    assert summary.best.exit_reason.value == "turn_incomplete"


def test_a_turn_that_broke_off_is_checked_on_what_it_ran() -> None:
    expected = {
        "first_turn": _UP_10,
        "turns": [{"message": "Add 30%.", "expected": {"metric_id": "total_sales", "scenarios": 2}}, "By month."],
        "metric_id": "total_sales",
    }
    partial = _chat([], text="", ended=False)
    summary, *_ = _run([_scenario((1.1,)), TurnIncompleteError("cut", partial_result=partial)], expected)
    turns = summary.best.evaluation.behaviour_detail["what_if_turns_correct"]["turns"]
    assert turns[0]["ok"] is True
    # The turn that broke off is checked on what it ran: nothing, and no complete answer.
    assert turns[1]["ok"] is False
    assert "turn_completed" in turns[1]["failed"]
    assert turns[1]["actual_adjustments"] == []


# ── a last turn that answers without a new scenario ─────────────────────────


_F4 = {
    "first_turn": {"metric_id": "total_sales", "scenarios": 2},
    "turns": ["Which one would you recommend and why?"],
    "expect_scenario": False,
    "rubric": "Recommends one scenario and gives its Total Sales.",
}


def test_a_recommendation_turn_passes_without_a_new_scenario() -> None:
    summary, _, _, score = _run([_scenario((1.1, 1.2)), _chat([], text="I'd pick +10%: Total Sales 165.")], _F4)
    ev = summary.best.evaluation
    assert ev.strict_pass is True
    assert ev.not_run is True
    conversation = score.call_args.kwargs["actual_output"]
    assert conversation.index("User: What if Total Sales grew by 10%?") < conversation.index(
        "User: Which one would you recommend and why?"
    )
    assert "Assistant: I'd pick +10%: Total Sales 165." in conversation


def test_a_recommendation_turn_that_runs_a_scenario_fails() -> None:
    summary, *_ = _run([_scenario((1.1, 1.2)), _scenario((1.3,), ref="wia_2", chart=False)], _F4)
    assert summary.best.evaluation.not_run is False


def test_a_middle_turn_that_expects_no_scenario_must_run_none() -> None:
    expected = {
        "first_turn": _UP_10,
        "turns": [{"message": "What does it mean?", "expected": {"expect_scenario": False}}, "Now 20%."],
        "metric_id": "total_sales",
    }
    ok, *_ = _run([_scenario((1.1,)), _chat([], text="It means more sales."), _scenario((1.2,), ref="wia_2")], expected)
    assert ok.best.evaluation.turns_correct is True
    bad, *_ = _run([_scenario((1.1,)), _rerun(), _scenario((1.2,), ref="wia_2")], expected)
    turn = bad.best.evaluation.behaviour_detail["what_if_turns_correct"]["turns"][1]
    assert turn == {
        "turn": 2,
        "message": "What does it mean?",
        "ok": False,
        "answered": True,
        "scenario_attempted": True,
        "asked_question": False,
    }


# ── Langfuse ────────────────────────────────────────────────────────────────


def test_a_conversation_publishes_what_if_turns_correct() -> None:
    scores, raised = _published([_scenario((1.1,)), _scenario((1.2,), ref="wia_2", chart=False)], _F2)
    assert scores["what_if_turns_correct"] == 1.0
    assert scores["what_if_effect_correct"] == 1.0
    assert raised is None


def test_a_single_question_publishes_no_turns_score() -> None:
    scores, _ = _published([_scenario((1.1,))], _UP_10)
    assert "what_if_turns_correct" not in scores


def test_a_silent_turn_ends_the_conversation() -> None:
    summary, client, *_ = _run([_chat([], text="")], _F2)
    assert client.send_message.call_count == 1
    assert summary.best.exit_reason.value == "agent_silent"
    assert summary.best.evaluation.turn_completed is False


def test_a_failed_simulated_reply_ends_the_conversation() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_chat([], text="Which measure?")]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response", side_effect=OSError("no key")),
    ):
        summary = run_agentic_what_if(
            host="http://h", token="tok", workspace_id="ws1", question="q", expected_output=_F2
        )
    assert summary.best.exit_reason.value == "simulated_user_failed"
    assert client.send_message.call_count == 1


def test_a_checked_turn_after_a_break_is_reported_as_not_reached() -> None:
    expected = {
        "first_turn": _UP_10,
        "turns": [{"message": "Add 30%.", "expected": {"metric_id": "total_sales", "scenarios": 2}}, "By month."],
        "metric_id": "total_sales",
    }
    summary, *_ = _run([_chat([], text="")], expected)
    turns = summary.best.evaluation.behaviour_detail["what_if_turns_correct"]["turns"]
    assert turns[1] == {"turn": 2, "message": "Add 30%.", "ok": False, "reached": False}


def test_an_execute_without_a_result_does_not_borrow_the_earlier_turns_run() -> None:
    """The SSE client stores a missing toolResult as an empty string; that execute ran nothing."""
    empty = _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, "")
    summary, *_ = _run([_scenario((1.1,)), _chat([empty], text="Done.")], _F2)
    ev = summary.best.evaluation
    assert ev.executed is False
    assert ev.strict_pass is False


def test_a_reply_cut_without_an_error_is_turn_incomplete() -> None:
    summary, client, *_ = _run([_chat([], text="Let me think", ended=False)], _F2)
    assert client.send_message.call_count == 1
    assert summary.best.exit_reason.value == "turn_incomplete"


def test_a_recommendation_turn_stops_early_and_keeps_the_scenario_timing() -> None:
    first = _scenario((1.1, 1.2))
    first.turn_wall_clock_sec = 40.0
    second = _chat([], text="I'd pick +10%: Total Sales 165.")
    second.turn_wall_clock_sec = 3.0
    summary, *_ = _run([first, second], _F4)
    assert summary.best.exit_reason.value == "stopped_early"
    # The decline turn is the goal of the conversation, so its time is the turn's time.
    assert summary.best.turn_wall_clock_sec == 3.0


def test_the_turn_time_is_the_one_that_ran_the_scenario() -> None:
    first = _chat([], text="Which measure?")
    first.turn_wall_clock_sec = 2.0
    second = _scenario((1.1,))
    second.turn_wall_clock_sec = 30.0
    third = _scenario((1.2,), ref="wia_2", chart=False)
    third.turn_wall_clock_sec = 25.0
    summary, *_ = _run([first, second, third], _F2)
    assert summary.best.turn_wall_clock_sec == 25.0


def test_the_rubric_sees_the_answer_of_a_turn_that_broke_off() -> None:
    partial = _chat([], text="I'd pick +10%.", ended=False)
    _, _, _, score = _run([_scenario((1.1, 1.2)), TurnIncompleteError("cut", partial_result=partial)], _F4)
    assert "Assistant: I'd pick +10%." in score.call_args.kwargs["actual_output"]


def test_a_turn_is_scored_on_the_scenario_it_ran_not_one_it_created_after() -> None:
    ran = _scenario((1.2,), ref="wia_2", chart=False)
    unrun = _spec(1.5, labels=("x1.5",))
    ran.tool_call_events = [
        *ran.tool_call_events,
        _tc("create_what_if_scenario", unrun, {"success": True, "scenario_ref": "wia_3"}),
    ]
    summary, *_ = _run([_scenario((1.1,)), ran], _F2)
    ev = summary.best.evaluation
    assert ev.strict_pass is True
    create_args = summary.best.actual_create_args
    assert create_args is not None
    assert create_args["scenarios"][0]["label"] == "x1.2"


def test_a_question_does_not_answer_a_turn_that_expects_no_scenario() -> None:
    expected = {
        "first_turn": _UP_10,
        "turns": [{"message": "What does it mean?", "expected": {"expect_scenario": False}}, "Now 20%."],
        "metric_id": "total_sales",
    }
    questionnaire = {"type": "clarifyingQuestions", "clarifyingQuestions": {"questions": [{"text": "Which part?"}]}}
    asked = _chat([], text="Which part do you mean?", parts=[questionnaire])
    summary, *_ = _run([_scenario((1.1,)), asked, _scenario((1.2,), ref="wia_2")], expected)
    turn = summary.best.evaluation.behaviour_detail["what_if_turns_correct"]["turns"][1]
    assert turn["ok"] is False
    assert turn["asked_question"] is True


def test_a_budget_below_one_message_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_iterations must be >= 1"):
        run_agentic_what_if(
            host="http://h", token="tok", workspace_id="ws1", question="q", expected_output=_F2, max_iterations=0
        )


def test_a_last_turn_that_ran_its_scenario_then_broke_off_keeps_its_own_timing() -> None:
    first = _scenario((1.1,))
    first.turn_wall_clock_sec = 30.0
    partial = _scenario((1.2,), ref="wia_2", chart=False)
    partial.stream_ended = False
    partial.turn_wall_clock_sec = 12.0
    summary, *_ = _run([first, TurnIncompleteError("cut", partial_result=partial)], _F2)
    assert summary.best.turn_wall_clock_sec == 12.0
