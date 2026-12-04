# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic._kda_answer import (
    check_answer_grounded,
    driver_values,
    render_actions,
    suggested_actions,
    suggestions_from_turn,
)
from gooddata_eval.core.agentic._kda_expectation import (
    KDA_BEHAVIOUR_SCORES,
    check_kda_fields,
    parse_kda_expectation,
)
from gooddata_eval.core.agentic.kda_skill import (
    AgenticKdaSummary,
    KdaSkillAssertionError,
    evaluate_agentic_kda_skill,
    run_agentic_kda_skill,
)
from gooddata_eval.core.chat.sse_client import ChatError
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import ChatResult

# Shapes trimmed from KDA probe runs on the globalmart fixture (June vs May 2024, Daily Store Sales).
_CREATE = {
    "measure": {"id": "total_sales_amount_daily_store", "type": "metric", "aggregation": None},
    "date_attribute_id": "transaction_date.month",
    "analyzed_period": "2024-06",
    "reference_period": "2024-05",
    "filters": [],
}
_DRIVERS = [
    {"attribute": "dim_store.store_format", "value": "Outlet", "delta": -921845.44},
    {"attribute": "dim_store.store_format", "value": "Express", "delta": 266041.39},
    {"attribute": "sql_store_country.country_name", "value": "Canada", "delta": -332562.0},
    {"attribute": "dim_store.sqft", "value": 10769, "delta": -120000.0},
    {"attribute": "sql_margin_bridge.order_date", "value": "2024-06-19", "delta": -2000000.0},
]
_EXECUTE = {
    "success": True,
    "data": {
        "summary": {"analyzed_value": 4595226.17, "reference_value": 5746035.36, "change": -1150809.19},
        "significant_drivers": _DRIVERS,
    },
}
_FIELDS = {
    "check_fields": True,
    "Measure": {"id": "total_sales_amount_daily_store", "type": "metric"},
    "Date Attribute": "transaction_date.month",
    "Analyzed Period": "2024-06",
    "Reference Period": "2024-05",
    "Filters": [],
    "Summary": {"analyzed_value": 4595226.17, "reference_value": 5746035.36},
}
_ANSWER = "Sales fell 20.0% from 5.7 M to 4.6 M. The largest driver was the Outlet store format, down 921.8 K."


def _with(base: dict, **changes: Any) -> dict:
    return {**base, **changes}


def _tool(name: str, arguments: Any = None, result: Any = None) -> dict:
    return {
        "functionName": name,
        "functionArguments": json.dumps({} if arguments is None else arguments),
        "result": None if result is None else json.dumps(result),
    }


def _kda_turn(create: dict = _CREATE, execute: dict = _EXECUTE, text: str = _ANSWER) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": text,
            "toolCallEvents": [
                _tool("create_key_driver_analysis", create, {"success": True, "kda_ref": "kda_1"}),
                _tool("execute_key_driver_analysis", {"kda_ref": "kda_1"}, execute),
            ],
            "reasoningStepCount": 1,
            "reasoningSteps": [],
            "stream_ended": True,
        }
    )


def _text_turn(text: str, tools: list[dict] | None = None) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": text,
            "toolCallEvents": tools or [],
            "reasoningStepCount": 1,
            "reasoningSteps": [],
            "stream_ended": True,
        }
    )


def _client(*turns: ChatResult, items: list | None = None) -> MagicMock:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = list(turns)
    client.list_items.return_value = items or []
    return client


def _run_and_simulate(client: MagicMock, expected: dict, **kwargs: Any) -> tuple[AgenticKdaSummary, MagicMock]:
    with (
        patch("gooddata_eval.core.agentic.kda_skill.ChatClient", return_value=client),
        patch(
            "gooddata_eval.core.agentic.kda_skill.generate_simulated_kda_response", return_value="Use June 2024."
        ) as simulate,
    ):
        summary = run_agentic_kda_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Why did it drop?",
            expected_output=expected,
            **kwargs,
        )
    return summary, simulate


def _run(client: MagicMock, expected: dict, **kwargs: Any) -> AgenticKdaSummary:
    return _run_and_simulate(client, expected, **kwargs)[0]


def _sent(client: MagicMock) -> list[str]:
    return [c.args[1] for c in client.send_message.call_args_list]


# --------------------------------------------------------------------------- #
# parse_kda_expectation


def test_behaviour_keys_are_read() -> None:
    spec = parse_kda_expectation(
        _with(
            _FIELDS,
            expect_clarification=False,
            user_replies=[" Explain the change in June. "],
            rubric="Names the Outlet store format.",
            check_answer=True,
            check_suggestions=True,
        )
    )
    assert spec.check_fields
    assert spec.expect_clarification is False
    assert spec.user_replies == ("Explain the change in June.",)
    assert spec.rubric == "Names the Outlet store format."
    assert spec.check_answer and spec.check_suggestions
    assert not spec.expect_no_create


def test_an_item_without_behaviour_keys_sets_no_behaviour_check() -> None:
    spec = parse_kda_expectation(_FIELDS)
    assert spec.expect_clarification is None
    assert spec.user_replies == ()
    assert spec.rubric is None
    assert not (spec.expect_no_create or spec.check_answer or spec.check_suggestions)


def test_an_item_that_opts_into_nothing_keeps_its_other_keys() -> None:
    assert not parse_kda_expectation({"Measure": {"id": "m", "type": "metric"}, "notes": "kept"}).check_fields


@pytest.mark.parametrize(
    ("expected", "message"),
    [
        ({"expect_no_create": "yes"}, "expect_no_create must be true or false"),
        ({"expect_clarification": 0}, "expect_clarification must be true or false"),
        ({"check_answer": None}, "check_answer must be true or false"),
        ({"user_replies": []}, "user_replies must be a non-empty list"),
        ({"user_replies": "Explain June."}, "user_replies must be a non-empty list"),
        ({"user_replies": ["ok", "  "]}, "user_replies must be a non-empty list"),
        ({"rubric": "  "}, "rubric must be a non-empty string"),
        ({"rubric": 3}, "rubric must be a non-empty string"),
        ({"expect_no_create": True, "notes": "x"}, "unknown keys"),
        (_with(_FIELDS, expect_no_create=True), "cannot be combined with check_fields"),
        ({"expect_no_create": True, "check_answer": True}, "cannot be combined with check_answer"),
        ({"expect_no_create": True, "check_suggestions": True}, "cannot be combined with check_suggestions"),
        ({"expect_no_create": True, "expect_clarification": True}, "cannot be combined with expect_clarification"),
    ],
)
def test_malformed_behaviour_keys_are_rejected(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_kda_expectation(expected)


@pytest.mark.parametrize(
    ("respelt", "canonical"),
    [("Expect_No_Create", "expect_no_create"), ("user replies", "user_replies"), ("check-answer", "check_answer")],
)
def test_a_respelt_behaviour_key_is_rejected(respelt: str, canonical: str) -> None:
    with pytest.raises(ValueError, match=f"write '{canonical}'"):
        parse_kda_expectation({respelt: True})


# --------------------------------------------------------------------------- #
# ranking filters


_RANKING = {
    "type": "ranking_filter",
    "using": "metric/total_sales_amount_daily_store",
    "attribute": "label/dim_store.store_name",
    "top": 5,
}


def test_a_ranking_filter_ignores_the_null_keys_the_tool_echoes() -> None:
    spec = parse_kda_expectation(_with(_FIELDS, Filters=[_RANKING]))
    actual = {**_RANKING, "strict_limit_of_rows": None, "bottom": None}
    result = check_kda_fields(spec, _with(_CREATE, filters=[actual]), _EXECUTE)
    assert result is not None and result.checks["filters"] is True


def test_a_strict_limit_the_item_expects_must_be_sent() -> None:
    spec = parse_kda_expectation(_with(_FIELDS, Filters=[{**_RANKING, "strict_limit_of_rows": True}]))
    echoed = {**_RANKING, "strict_limit_of_rows": None}
    result = check_kda_fields(spec, _with(_CREATE, filters=[echoed]), _EXECUTE)
    assert result is not None and result.checks["filters"] is False


def test_a_ranking_filter_attribute_matches_by_label_or_attribute_id() -> None:
    spec = parse_kda_expectation(_with(_FIELDS, Filters=[_RANKING]))
    actual = {**_RANKING, "attribute": "attribute/dim_store.store_name"}
    result = check_kda_fields(spec, _with(_CREATE, filters=[actual]), _EXECUTE)
    assert result is not None and result.checks["filters"] is True


@pytest.mark.parametrize(
    "actual",
    [
        {**_RANKING, "top": 3},
        {**_RANKING, "attribute": "label/dim_store.store_format"},
        {k: v for k, v in _RANKING.items() if k != "top"} | {"bottom": 5},
        {k: v for k, v in _RANKING.items() if k != "attribute"},
    ],
)
def test_a_different_ranking_filter_fails_filters(actual: dict) -> None:
    spec = parse_kda_expectation(_with(_FIELDS, Filters=[_RANKING]))
    result = check_kda_fields(spec, _with(_CREATE, filters=[actual]), _EXECUTE)
    assert result is not None and result.checks["filters"] is False


@pytest.mark.parametrize(
    ("ranking", "message"),
    [
        ({"type": "ranking_filter", "top": 5}, "needs a non-empty using"),
        ({k: v for k, v in _RANKING.items() if k != "attribute"}, "needs a non-empty attribute"),
        ({**_RANKING, "attribute": ""}, "needs a non-empty attribute"),
        ({**_RANKING, "bottom": 5}, "exactly one of top, bottom"),
        ({**_RANKING, "top": 0}, "exactly one of top, bottom"),
        ({**_RANKING, "top": "5"}, "exactly one of top, bottom"),
        ({**_RANKING, "top": True}, "exactly one of top, bottom"),
        ({**_RANKING, "limit": 5}, "unknown keys"),
        ({**_RANKING, "strict_limit_of_rows": "yes"}, "strict_limit_of_rows must be"),
    ],
)
def test_a_malformed_expected_ranking_filter_is_rejected(ranking: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_kda_expectation(_with(_FIELDS, Filters=[ranking]))


# --------------------------------------------------------------------------- #
# _kda_answer


def test_driver_values_rank_by_absolute_change_and_skip_dates() -> None:
    assert driver_values(_EXECUTE) == ["outlet", "canada", "express", "10769"]
    assert driver_values(_EXECUTE, 2) == ["outlet", "canada"]


@pytest.mark.parametrize(
    "execute_result",
    [{"success": True, "data": {}}, {"success": True, "data": {"significant_drivers": "x"}}],
)
def test_an_analysis_with_no_driver_to_name_passes(execute_result: Any) -> None:
    assert check_answer_grounded(execute_result, "Nothing stood out.")[0] is True


@pytest.mark.parametrize("execute_result", [None, {}, {"success": False, "error": "AFM 400"}])
def test_no_analysis_means_nothing_grounded(execute_result: Any) -> None:
    assert check_answer_grounded(execute_result, "Outlet fell.") == (False, {"reason": "no analysis ran"})


def test_an_answer_naming_a_top_driver_is_grounded() -> None:
    ok, detail = check_answer_grounded(_EXECUTE, _ANSWER)
    assert ok
    assert detail["named"] == ["outlet"]


def test_an_answer_naming_no_driver_is_not_grounded() -> None:
    ok, detail = check_answer_grounded(_EXECUTE, "Sales fell 20% because of weaker demand in Europe.")
    assert not ok
    assert detail["top_drivers"] == ["outlet", "canada", "express", "10769"]


def test_an_answer_naming_a_smaller_driver_is_grounded() -> None:
    # A question about countries is answered with the country drivers, not the largest store-format one.
    assert check_answer_grounded(_EXECUTE, "Canada contributed most of the drop.")[0] is True


def test_a_driver_is_named_only_as_a_whole_word() -> None:
    drivers = {"success": True, "data": {"significant_drivers": [{"value": "Express", "delta": 5.0}]}}
    assert check_answer_grounded(drivers, "Expressway stores grew.")[0] is False
    assert check_answer_grounded(drivers, "**Express** stores grew.")[0] is True


def _one_driver(value: Any) -> dict:
    return {"success": True, "data": {"significant_drivers": [{"value": value, "delta": 5.0}]}}


def test_a_number_matches_with_thousands_separators() -> None:
    assert check_answer_grounded(_one_driver(10769.0), "Stores of 10,769 sq ft fell.")[0] is True


def test_two_numbers_separated_by_a_space_stay_two_numbers() -> None:
    assert check_answer_grounded(_one_driver("100"), "In June 2024 100 stores closed.")[0] is True


@pytest.mark.parametrize("value", ["A", "No", "1", "UK"])
def test_a_value_shorter_than_three_characters_is_not_matched(value: str) -> None:
    ok, detail = check_answer_grounded(_one_driver(value), "No store had a 1.5% drop in the UK.")
    assert (ok, detail) == (True, {"top_drivers": []})


def test_a_plural_names_the_driver() -> None:
    assert check_answer_grounded(_one_driver("Outlet"), "Outlets fell 20%.")[0] is True
    assert check_answer_grounded(_one_driver("Superstore"), "Superstores fell.")[0] is True


@pytest.mark.parametrize(
    "value",
    [
        "2025-07-19",
        "2025-07",
        "2024-06-19T10:00:00",
        "2024-06-19 10:00",
        "2024-06-19T10:00:00Z",
        "2024-06-19T10:00:00+00:00",
        "2024-06-19 10:00:00.123-0500",
    ],
)
def test_a_date_value_is_skipped(value: str) -> None:
    assert check_answer_grounded(_one_driver(value), "July 19 stood out.") == (True, {"top_drivers": []})


def test_a_value_that_is_not_text_or_a_number_is_skipped() -> None:
    drivers = {
        "success": True,
        "data": {"significant_drivers": [{"value": None, "delta": 9.0}, {"value": True, "delta": 8.0}]},
    }
    assert check_answer_grounded(drivers, "True, nothing stood out.") == (True, {"top_drivers": []})


def test_a_driver_without_a_numeric_delta_ranks_last() -> None:
    drivers = {
        "success": True,
        "data": {
            "significant_drivers": [
                {"value": "Express", "delta": "n/a"},
                {"value": "Outlet", "delta": -3.0},
                {"value": "Flagship", "delta": True},
            ]
        },
    }
    assert driver_values(drivers) == ["outlet", "express", "flagship"]


def test_a_whole_number_does_not_match_inside_a_decimal() -> None:
    assert check_answer_grounded(_one_driver(10769), "Stores of 10,769.5 sq ft drove the decline.")[0] is False
    assert check_answer_grounded(_one_driver(10769), "A change of 0.10769 points.")[0] is False
    assert check_answer_grounded(_one_driver(10769), "Stores of 10,769 sq ft, down 5.2%.")[0] is True


def test_a_value_ending_in_a_consonant_and_y_matches_its_ies_plural() -> None:
    assert check_answer_grounded(_one_driver("Accessory"), "Accessories drove the decline.")[0] is True
    assert check_answer_grounded(_one_driver("Accessory"), "Accessory sales fell.")[0] is True
    assert check_answer_grounded(_one_driver("Accessory"), "Accessorize the report.")[0] is False
    assert check_answer_grounded(_one_driver("Subway"), "Subways grew.")[0] is True


def test_a_four_digit_number_is_a_value_not_a_year() -> None:
    assert check_answer_grounded(_one_driver(2500), "Stores of 2,500 sq ft fell.")[0] is True


@pytest.mark.parametrize("suggestions", [None, {}, {"actions": []}, {"actions": None}])
def test_no_suggested_actions_read_as_none(suggestions: Any) -> None:
    assert suggested_actions(suggestions) == []


@pytest.mark.parametrize("suggestions", [{"actions": "x"}, {"actions": {"items": []}}, {"actions": ["Outlet trend"]}])
def test_unreadable_suggestions_raise(suggestions: Any) -> None:
    with pytest.raises(ValueError, match="unreadable suggestion actions"):
        suggested_actions(suggestions)


def test_actions_are_listed_with_label_and_query() -> None:
    actions = [{"label": "Outlet trend", "query": "Show Outlet sales by month"}, {"query": "Compare with June 2023"}]
    assert render_actions(actions) == "1. Outlet trend: Show Outlet sales by month\n2. Compare with June 2023"


def test_suggestions_are_read_from_the_asked_turn_on() -> None:
    generic = {"actions": [{"query": "Break it down further"}]}
    named = {"actions": [{"query": "Show Outlet sales by month"}]}
    items = [
        {"role": "user", "content": {"text": "Show sales by month"}},
        {"role": "assistant", "content": {"text": "Here is the chart.", "suggestions": generic}},
        {"role": "user", "content": {"text": "Why did it drop in June?"}},
        {"role": "assistant", "content": {"text": _ANSWER, "suggestions": named}},
    ]
    assert suggestions_from_turn(items, 1) == named
    assert suggestions_from_turn(items[:3] + [{"role": "assistant", "content": {"text": _ANSWER}}], 1) is None
    assert suggestions_from_turn(items, 0) == named


def test_an_earlier_turns_suggestions_are_not_the_last_turns() -> None:
    generic = {"actions": [{"query": "Break it down further"}]}
    items = [
        {"role": "user", "content": {"text": "Why did it drop?"}},
        {"role": "assistant", "content": {"text": "Which period do you mean?", "suggestions": generic}},
        {"role": "user", "content": {"text": "June 2024."}},
        {"role": "assistant", "content": {"text": _ANSWER}},
    ]
    assert suggestions_from_turn(items, 0) is None


# --------------------------------------------------------------------------- #
# run_agentic_kda_skill


def test_an_item_without_behaviour_keys_gates_on_completion_and_fields() -> None:
    ev = _run(_client(_kda_turn()), _FIELDS).best.evaluation
    assert ev.strict_pass
    assert ev.behaviour == {}
    assert not {"not_created", "first_turn", "clarified"} & set(ev.strict_checks)


def test_user_replies_are_sent_in_order_and_the_last_turns_analysis_is_scored() -> None:
    first = _kda_turn(create=_with(_CREATE, analyzed_period="2024-09", reference_period="2024-06"))
    client = _client(first, _kda_turn())
    expected = _with(_FIELDS, user_replies=["Explain the change in June."], expect_clarification=False)
    summary, simulate = _run_and_simulate(client, expected)
    assert _sent(client) == ["Why did it drop?", "Explain the change in June."]
    ev = summary.best.evaluation
    assert ev.strict_pass
    assert ev.strict_checks["first_turn"] is True
    assert summary.best.actual_create_args == _CREATE
    simulate.assert_not_called()


def test_an_analysis_before_the_last_scripted_turn_is_not_scored() -> None:
    client = _client(_kda_turn(), _text_turn("Here is the chart."), _text_turn("Still the chart."))
    summary = _run(client, _with(_FIELDS, user_replies=["Explain June."]), max_iterations=2)
    assert summary.best.actual_create_args is None
    assert not summary.best.evaluation.strict_pass


def test_first_turn_fails_when_the_asking_turn_runs_no_analysis() -> None:
    client = _client(_text_turn("Which period do you mean?"), _kda_turn())
    summary = _run(client, _with(_FIELDS, expect_clarification=False))
    ev = summary.best.evaluation
    assert ev.strict_checks["first_turn"] is False
    assert ev.strict_checks["summary_correct"] is True
    assert not ev.strict_pass
    assert ev.behaviour_detail["first_turn"] == {"turn": 1, "created": False}


def test_first_turn_counts_only_a_create_that_succeeded() -> None:
    rejected = _text_turn(
        "That date is not linked; which one should I use?",
        [_tool("create_key_driver_analysis", _CREATE, {"success": False, "error": "not linked"})],
    )
    ev = _run(_client(rejected, _kda_turn()), _with(_FIELDS, expect_clarification=False)).best.evaluation
    assert ev.strict_checks["first_turn"] is False


def test_clarified_passes_when_the_first_turn_asks_and_runs_nothing() -> None:
    client = _client(_text_turn("Which of the two metrics do you mean, vacation or training?"), _kda_turn())
    summary = _run(client, _with(_FIELDS, expect_clarification=True, user_replies=["Vacation."]))
    ev = summary.best.evaluation
    assert ev.strict_checks["clarified"] is True
    assert ev.strict_pass


def test_clarified_fails_when_the_first_turn_runs_the_analysis() -> None:
    ev = _run(_client(_kda_turn()), _with(_FIELDS, expect_clarification=True)).best.evaluation
    assert ev.strict_checks["clarified"] is False
    assert ev.behaviour_detail["clarified"]["created_in_first_turn"] is True


def test_clarified_fails_when_the_first_turn_neither_asks_nor_runs_the_analysis() -> None:
    client = _client(_text_turn("Sales fell in June."), _kda_turn())
    ev = _run(client, _with(_FIELDS, expect_clarification=True, user_replies=["Vacation."])).best.evaluation
    assert ev.strict_checks["clarified"] is False
    assert ev.behaviour_detail["clarified"] == {"asked": False, "created_in_first_turn": False}


def test_clarified_fails_when_the_first_turn_runs_the_analysis_and_then_asks() -> None:
    first = _kda_turn(text="Outlet stores drove the drop. Which period should I compare next?")
    ev = _run(_client(first), _with(_FIELDS, expect_clarification=True)).best.evaluation
    assert ev.strict_checks["clarified"] is False
    assert ev.behaviour_detail["clarified"] == {"asked": True, "created_in_first_turn": True}


def test_first_turn_reads_the_last_scripted_turn_not_the_first() -> None:
    client = _client(_kda_turn(), _text_turn("Here is the chart."), _text_turn("Still the chart."))
    summary = _run(client, _with(_FIELDS, expect_clarification=False, user_replies=["Thanks."]), max_iterations=2)
    ev = summary.best.evaluation
    assert ev.strict_checks["first_turn"] is False
    assert ev.behaviour_detail["first_turn"] == {"turn": 2, "created": False}


def test_expect_no_create_passes_an_answer_without_analysis_and_sends_no_simulated_reply() -> None:
    client = _client(_text_turn("Returns jumped in 2025. Break them down by reason or channel."))
    summary, simulate = _run_and_simulate(client, {"expect_no_create": True})
    ev = summary.best.evaluation
    assert ev.strict_pass
    assert set(ev.strict_checks) == {"turn_completed", "not_created"}
    simulate.assert_not_called()
    assert client.send_message.call_count == 1


def test_expect_no_create_fails_when_an_analysis_ran() -> None:
    ev = _run(_client(_kda_turn()), {"expect_no_create": True}).best.evaluation
    assert ev.strict_checks["not_created"] is False
    assert not ev.strict_pass


def test_expect_no_create_accepts_a_create_the_tool_rejected() -> None:
    rejected = _text_turn(
        "This metric cannot be used for Key Driver Analysis.",
        [_tool("create_key_driver_analysis", _CREATE, {"success": False, "error": "cannot be used"})],
    )
    ev = _run(_client(rejected), {"expect_no_create": True}).best.evaluation
    assert ev.strict_checks["not_created"] is True
    assert ev.strict_pass


def test_expect_no_create_fails_when_the_agent_never_answered() -> None:
    ev = _run(_client(_text_turn("")), {"expect_no_create": True}).best.evaluation
    assert ev.strict_checks["not_created"] is False


def test_the_rubric_verdict_gates_the_run() -> None:
    expected = {"expect_no_create": True, "rubric": "Describes the step-up and proposes breakdowns."}
    with (
        patch("gooddata_eval.core.agentic.kda_skill.LLMJudge"),
        patch(
            "gooddata_eval.core.agentic.kda_skill.score_run",
            return_value=JudgeVerdict(passed=False, reasoning="no breakdowns"),
        ) as judge,
    ):
        ev = _run(_client(_text_turn("It is high.")), expected).best.evaluation
    assert ev.strict_checks["rubric"] is False
    assert ev.behaviour_detail["rubric"] == {"reasoning": "no breakdowns"}
    assert "User: Why did it drop?" in judge.call_args.kwargs["actual_output"]
    assert "Assistant: It is high." in judge.call_args.kwargs["actual_output"]


def test_a_judge_without_a_verdict_fails_the_rubric_with_the_reason() -> None:
    with (
        patch("gooddata_eval.core.agentic.kda_skill.LLMJudge"),
        patch(
            "gooddata_eval.core.agentic.kda_skill.score_run",
            return_value=JudgeVerdict(passed=False, reasoning="", error="unreadable"),
        ),
    ):
        ev = _run(_client(_text_turn("It is high.")), {"expect_no_create": True, "rubric": "x"}).best.evaluation
    assert ev.strict_checks["rubric"] is False
    assert ev.unscored == ("rubric",)
    assert ev.harness_error == "rubric: judge gave no verdict: unreadable"


def test_a_judge_that_times_out_leaves_the_rubric_unscored() -> None:
    with (
        patch("gooddata_eval.core.agentic.kda_skill.LLMJudge"),
        patch("gooddata_eval.core.agentic.kda_skill.score_run", side_effect=TimeoutError("judge timed out")),
    ):
        ev = _run(_client(_text_turn("It is high.")), {"expect_no_create": True, "rubric": "x"}).best.evaluation
    assert ev.unscored == ("rubric",)
    assert ev.harness_error == "rubric: judge gave no verdict: TimeoutError: judge timed out"


def test_a_silent_scripted_turn_ends_the_run() -> None:
    client = _client(_text_turn(""), _kda_turn())
    summary = _run(client, _with(_FIELDS, user_replies=["Explain June."]))
    assert summary.best.exit_reason.value == "agent_silent"
    assert client.send_message.call_count == 1
    assert not summary.best.evaluation.strict_pass


def test_check_answer_reads_the_answer_after_the_asking_turn() -> None:
    ok = _run(_client(_kda_turn()), _with(_FIELDS, check_answer=True)).best.evaluation
    vague = _run(_client(_kda_turn(text="Sales fell 20%.")), _with(_FIELDS, check_answer=True)).best.evaluation
    assert ok.strict_checks["answer_grounded"] is True
    assert vague.strict_checks["answer_grounded"] is False


def test_check_answer_reads_the_turn_that_ran_the_analysis_not_an_earlier_question() -> None:
    client = _client(_text_turn("Should I analyze Outlet stores?"), _kda_turn(text="Sales fell 20%."))
    ev = _run(client, _with(_FIELDS, check_answer=True)).best.evaluation
    assert ev.strict_checks["answer_grounded"] is False
    assert ev.behaviour_detail["answer_grounded"]["named"] == []


def _judged(verdict: JudgeVerdict | Exception) -> Any:
    """Patch both judges to return ``verdict``, or raise it; yields the score_run mock."""
    kwargs = {"side_effect": verdict} if isinstance(verdict, Exception) else {"return_value": verdict}
    return _Patches(
        patch("gooddata_eval.core.agentic.kda_skill.LLMJudge"),
        patch("gooddata_eval.core.agentic.kda_skill.score_run", **kwargs),
    )


class _Patches:
    def __init__(self, judge: Any, score: Any) -> None:
        self._judge, self._score = judge, score

    def __enter__(self) -> MagicMock:
        self._judge.__enter__()
        return self._score.__enter__()

    def __exit__(self, *exc: Any) -> None:
        self._score.__exit__(*exc)
        self._judge.__exit__(*exc)


_PASS = JudgeVerdict(passed=True, reasoning="every action drills into Outlet")
_SUGGESTED = [
    {"role": "user", "content": {"text": "Why did it drop?"}},
    {
        "role": "assistant",
        "content": {"suggestions": {"actions": [{"label": "Outlet trend", "query": "Show Outlet sales by month"}]}},
    },
]


def test_suggestions_are_read_for_the_turn_that_ran_the_analysis() -> None:
    items = [
        {"role": "user", "content": {"text": "Why did it drop?"}},
        {"role": "assistant", "content": {"text": "Which period?", "suggestions": {"actions": [{"query": "June"}]}}},
        {"role": "user", "content": {"text": "Use June 2024."}},
        {"role": "assistant", "content": {"suggestions": {"actions": [{"query": "Show Outlet sales by month"}]}}},
    ]
    client = _client(_text_turn("Which period do you mean?"), _kda_turn(), items=items)
    with _judged(_PASS) as judge:
        ev = _run(client, _with(_FIELDS, check_suggestions=True)).best.evaluation
    assert ev.strict_checks["suggestions"] is True
    assert ev.behaviour_detail["suggestions"]["actions"] == [{"query": "Show Outlet sales by month"}]
    conversation = judge.call_args.kwargs["actual_output"]
    assert conversation.endswith("SUGGESTED ACTIONS: 1. Show Outlet sales by month")
    assert f"Assistant: {_ANSWER}" in conversation
    assert "1. June" not in conversation


def test_the_suggestion_judge_gets_the_suggestion_rules_and_its_reasoning_is_kept() -> None:
    fail = JudgeVerdict(passed=False, reasoning="action 1 is generic (rule 3)")
    client = _client(_kda_turn(), items=_SUGGESTED)
    with _judged(fail) as judge:
        ev = _run(client, _with(_FIELDS, check_suggestions=True)).best.evaluation
    assert ev.strict_checks["suggestions"] is False
    assert ev.behaviour_detail["suggestions"]["reasoning"] == "action 1 is generic (rule 3)"
    assert "An action fails only when it clearly does one of these" in judge.call_args.kwargs["expected_output"]
    assert judge.call_args.kwargs["input"] == "Why did it drop?"


def test_check_suggestions_reads_the_conversation_before_it_is_deleted() -> None:
    client = _client(_kda_turn(), items=_SUGGESTED)
    with _judged(_PASS):
        _run(client, _with(_FIELDS, check_suggestions=True))
    client.list_items.assert_called_once_with("conv-1")


@pytest.mark.parametrize(
    "items",
    [
        [],
        [
            {"role": "user", "content": {"text": "Why?"}},
            {"role": "assistant", "content": {"suggestions": {"actions": []}}},
        ],
    ],
)
def test_no_suggested_actions_pass_without_the_judge(items: list) -> None:
    with _judged(_PASS) as judge:
        ev = _run(_client(_kda_turn(), items=items), _with(_FIELDS, check_suggestions=True)).best.evaluation
    assert ev.strict_checks["suggestions"] is True
    assert ev.behaviour_detail["suggestions"] == {"actions": []}
    judge.assert_not_called()


def test_suggestions_fail_when_no_analysis_ran() -> None:
    failed = _kda_turn(execute={"success": False, "error": "AFM 400"})
    with _judged(_PASS) as judge:
        ev = _run(_client(failed, items=_SUGGESTED), _with(_FIELDS, check_suggestions=True)).best.evaluation
    assert ev.strict_checks["suggestions"] is False
    assert ev.behaviour_detail["suggestions"] == {"reason": "no analysis ran"}
    judge.assert_not_called()


def test_a_suggestion_judge_without_a_verdict_leaves_the_check_unscored() -> None:
    with _judged(TimeoutError("judge timed out")):
        ev = _run(_client(_kda_turn(), items=_SUGGESTED), _with(_FIELDS, check_suggestions=True)).best.evaluation
    assert ev.unscored == ("suggestions",)
    assert ev.harness_error == "suggestions: judge gave no verdict: TimeoutError: judge timed out"


def test_an_unreadable_conversation_fails_only_the_suggestions_check() -> None:
    client = _client(_kda_turn())
    client.list_items.side_effect = ValueError("no items list")
    with _judged(_PASS):
        ev = _run(client, _with(_FIELDS, check_suggestions=True)).best.evaluation
    assert ev.strict_checks["suggestions"] is False
    assert ev.strict_checks["summary_correct"] is True
    assert ev.unscored == ("suggestions",)
    assert ev.harness_error == "suggestions: ValueError: no items list"


def test_the_judges_read_object_references_as_titles() -> None:
    answer = "{metric/total_sales_amount_daily_store} fell. {label/dim_store.store_format} Outlet led."
    items = [
        {"role": "user", "content": {"text": "Why did it drop?"}},
        {"role": "assistant", "content": {"suggestions": {"actions": [{"query": "Show {metric/x} by month"}]}}},
    ]
    titles = MagicMock()
    titles.resolve.side_effect = lambda text: text.replace(
        "{metric/total_sales_amount_daily_store}", "Sales (metric/s)"
    )
    expected = _with(_FIELDS, rubric="Says which metric fell.", check_suggestions=True)
    with (
        _judged(_PASS) as judge,
        patch("gooddata_eval.core.agentic.kda_skill.ObjectTitles", return_value=titles) as built,
    ):
        _run(_client(_kda_turn(text=answer), items=items), expected)
    built.assert_called_once_with("http://host", "tok", "ws1")
    rubric_call, suggestion_call = judge.call_args_list
    assert "Assistant: Sales (metric/s) fell." in rubric_call.kwargs["actual_output"]
    assert "Assistant: Sales (metric/s) fell." in suggestion_call.kwargs["actual_output"]
    titles.resolve.assert_any_call("1. Show {metric/x} by month")
    titles.close.assert_called_once()


# --------------------------------------------------------------------------- #
# A create the tool rejected


def _rejected(text: str) -> ChatResult:
    return _text_turn(text, [_tool("create_key_driver_analysis", _CREATE, {"success": False, "error": "not linked"})])


def test_a_rejected_create_followed_by_a_question_gets_a_reply_and_the_next_analysis_is_scored() -> None:
    client = _client(_rejected("Ship Date is not linked. Use Transaction Date instead?"), _kda_turn())
    summary, simulate = _run_and_simulate(client, _FIELDS)
    assert _sent(client) == ["Why did it drop?", "Use June 2024."]
    simulate.assert_called_once()
    assert summary.best.exit_reason.value == "success"
    assert summary.best.evaluation.strict_pass


def test_a_rejected_create_retried_in_the_same_turn_ends_the_run() -> None:
    retried = ChatResult.model_validate(
        {
            "textResponse": _ANSWER,
            "toolCallEvents": [
                _tool("create_key_driver_analysis", _CREATE, {"success": False, "error": "not linked"}),
                _tool("create_key_driver_analysis", _CREATE, {"success": True, "kda_ref": "kda_1"}),
                _tool("execute_key_driver_analysis", {"kda_ref": "kda_1"}, _EXECUTE),
            ],
            "reasoningStepCount": 1,
            "reasoningSteps": [],
            "stream_ended": True,
        }
    )
    client = _client(retried)
    summary, simulate = _run_and_simulate(client, _FIELDS)
    assert client.send_message.call_count == 1
    simulate.assert_not_called()
    assert summary.best.evaluation.strict_pass


def test_a_rejected_create_on_a_no_create_item_ends_the_run_without_a_reply() -> None:
    client = _client(_rejected("This metric cannot be used for Key Driver Analysis."))
    summary, simulate = _run_and_simulate(client, {"expect_no_create": True})
    assert client.send_message.call_count == 1
    simulate.assert_not_called()
    assert summary.best.exit_reason.value == "success"


def test_a_silent_rejected_create_ends_the_run() -> None:
    client = _client(_rejected(""), _kda_turn())
    summary, simulate = _run_and_simulate(client, _FIELDS)
    assert client.send_message.call_count == 1
    simulate.assert_not_called()
    assert summary.best.exit_reason.value == "agent_silent"
    assert summary.best.evaluation.triggered and not summary.best.evaluation.executed


def test_an_accepted_create_without_an_execute_ends_the_run() -> None:
    accepted = _text_turn(
        "The analysis is ready. Open it above to review the results.",
        [_tool("create_key_driver_analysis", _CREATE, {"success": True, "kda_ref": "kda_1"})],
    )
    client = _client(accepted, _kda_turn())
    summary, simulate = _run_and_simulate(client, _FIELDS)
    assert client.send_message.call_count == 1
    simulate.assert_not_called()
    assert summary.best.exit_reason.value == "success"
    ev = summary.best.evaluation
    assert ev.triggered and not ev.executed


def test_a_chat_failure_after_a_rejected_create_scores_the_turn_that_failed() -> None:
    rejected = _rejected("Outlet stores look like the cause. Ship Date is not linked; use Transaction Date?")
    cut_off = ChatError("stream died", partial_result=_kda_turn(text=""))
    summary = _run(_client(rejected, cut_off), _with(_FIELDS, check_answer=True))
    ev = summary.best.evaluation
    assert ev.executed
    assert ev.behaviour_detail["answer_grounded"]["named"] == []


def test_a_create_answered_with_a_plain_error_counts_as_rejected() -> None:
    error = _text_turn("Which date should I use?", [_tool("create_key_driver_analysis", _CREATE, "Error: not linked")])
    client = _client(error, _kda_turn())
    summary, simulate = _run_and_simulate(client, _FIELDS)
    simulate.assert_called_once()
    assert summary.best.evaluation.strict_pass


def test_a_chat_failure_after_a_rejected_create_keeps_that_create() -> None:
    cut_off = ChatError("stream died", partial_result=_text_turn(""))
    client = _client(_rejected("Ship Date is not linked. Use Transaction Date?"), cut_off)
    summary = _run(client, _FIELDS)
    ev = summary.best.evaluation
    assert ev.triggered and not ev.executed
    assert summary.best.actual_create_args == _CREATE


def test_no_title_is_looked_up_when_no_judge_reads_the_conversation() -> None:
    failed = _kda_turn(text="{metric/x} fell.", execute={"success": False, "error": "AFM 400"})
    titles = MagicMock()
    with _judged(_PASS), patch("gooddata_eval.core.agentic.kda_skill.ObjectTitles", return_value=titles):
        _run(_client(failed, items=_SUGGESTED), _with(_FIELDS, check_suggestions=True))
    titles.resolve.assert_not_called()


def test_a_rejected_create_until_the_budget_runs_out_is_scored_as_not_executed() -> None:
    client = _client(_rejected("Which date should I use?"), _rejected("Which date should I use?"))
    summary = _run(client, _FIELDS, max_iterations=2)
    assert summary.best.exit_reason.value == "budget_exhausted"
    ev = summary.best.evaluation
    assert ev.triggered and not ev.executed and not ev.strict_pass


def test_the_simulated_user_keeps_its_turns_after_the_scripted_replies() -> None:
    replies = ["Show it by month.", "Only 2024.", "Explain the change in June."]
    client = _client(
        _text_turn("Here is the chart."),
        _text_turn("Here it is by month."),
        _text_turn("Here is 2024."),
        _text_turn("Which June do you mean?"),
        _kda_turn(),
    )
    summary, simulate = _run_and_simulate(client, _with(_FIELDS, user_replies=replies))
    assert summary.best.evaluation.strict_pass
    simulate.assert_called_once()
    assert client.send_message.call_count == 5


# --------------------------------------------------------------------------- #
# evaluate_agentic_kda_skill


def _evaluate(client: MagicMock, expected: dict, capture: dict) -> None:
    def _capture(_submit: object, _identity: object, **kwargs: Any) -> None:
        capture["write_scores"] = kwargs["write_scores"]

    with (
        patch("gooddata_eval.core.agentic.kda_skill.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.kda_skill.submit_trace_scoring", _capture),
    ):
        evaluate_agentic_kda_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Why did it drop?",
            expected_output=expected,
            k=1,
            max_iterations=1,
            langfuse=MagicMock(),
            dataset_item_id="item-1",
        )


def _scores(capture: dict) -> dict:
    ctx = MagicMock()
    capture["write_scores"](ctx)
    return {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}


def test_behaviour_scores_reach_langfuse_under_their_published_names() -> None:
    capture: dict = {}
    _evaluate(_client(_kda_turn()), _with(_FIELDS, expect_clarification=False, check_answer=True), capture)
    scores = _scores(capture)
    assert scores["kda_first_turn"] == 1.0
    assert scores["kda_answer_grounded"] == 1.0
    published = {name for name in scores if name in KDA_BEHAVIOUR_SCORES}
    assert published == {"kda_first_turn", "kda_answer_grounded"}


def test_an_item_without_behaviour_keys_publishes_no_behaviour_score() -> None:
    capture: dict = {}
    _evaluate(_client(_kda_turn()), _FIELDS, capture)
    assert not set(KDA_BEHAVIOUR_SCORES) & set(_scores(capture))


def test_a_no_create_item_publishes_no_trigger_scores() -> None:
    capture: dict = {}
    _evaluate(_client(_text_turn("Break it down by reason.")), {"expect_no_create": True}, capture)
    scores = _scores(capture)
    assert scores["kda_not_created"] == 1.0
    assert not {"kda_triggered", "kda_executed", "kda_success"} & set(scores)


def test_a_no_create_item_reports_no_trigger_booleans_in_its_detail() -> None:
    client = _client(_text_turn("Break it down by reason."))
    with patch("gooddata_eval.core.agentic.kda_skill.ChatClient", return_value=client):
        outcome = evaluate_agentic_kda_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={"expect_no_create": True},
        )
    assert not {"triggered", "executed", "success"} & set(outcome.detail)
    assert outcome.detail["not_created"] is True


def test_a_judge_failure_labels_the_run_an_error_not_a_failure() -> None:
    capture: dict = {}
    with (
        patch("gooddata_eval.core.agentic.kda_skill.LLMJudge"),
        patch(
            "gooddata_eval.core.agentic.kda_skill.score_run",
            return_value=JudgeVerdict(passed=False, reasoning="", error="timed out"),
        ),
        pytest.raises(KdaSkillAssertionError) as exc_info,
    ):
        _evaluate(_client(_text_turn("Break it down by reason.")), {"expect_no_create": True, "rubric": "x"}, capture)
    (failed_run,) = exc_info.value.failed_runs
    assert failed_run["outcome"]["status"] == "error"
    assert not [c for c in failed_run["failed_checks"] if c["name"] == "rubric"]
    scores = _scores(capture)
    assert scores["eval_error"] == 1.0
    assert "kda_rubric" not in scores
    assert scores["kda_not_created"] == 1.0


def test_a_graded_failure_next_to_an_unscored_check_labels_the_run_a_failure() -> None:
    capture: dict = {}
    with (
        patch("gooddata_eval.core.agentic.kda_skill.LLMJudge"),
        patch(
            "gooddata_eval.core.agentic.kda_skill.score_run",
            return_value=JudgeVerdict(passed=False, reasoning="", error="timed out"),
        ),
        pytest.raises(KdaSkillAssertionError) as exc_info,
    ):
        _evaluate(_client(_kda_turn()), {"expect_no_create": True, "rubric": "x"}, capture)
    (failed_run,) = exc_info.value.failed_runs
    assert failed_run["outcome"]["status"] == "fail"
    assert _scores(capture)["kda_not_created"] == 0.0


def test_a_failing_behaviour_check_is_reported_with_what_it_compared() -> None:
    capture: dict = {}
    with pytest.raises(KdaSkillAssertionError) as exc_info:
        _evaluate(_client(_kda_turn()), {"expect_no_create": True}, capture)
    (failed_run,) = exc_info.value.failed_runs
    assert {"name": "not_created", "actual": {"analysis_ran": True, "answered": True}} in failed_run["failed_checks"]
    assert exc_info.value.detail["not_created"] is False


def test_the_judges_reasoning_is_the_comment_of_its_score() -> None:
    capture: dict = {}
    verdict = JudgeVerdict(passed=True, reasoning="it names Outlet as the driver")
    with _judged(verdict):
        _evaluate(_client(_kda_turn(), items=_SUGGESTED), _with(_FIELDS, rubric="x", check_suggestions=True), capture)
    ctx = MagicMock()
    capture["write_scores"](ctx)
    comments = {c.kwargs["name"]: c.kwargs.get("comment") for c in ctx.score.call_args_list}
    assert comments["kda_rubric"] == "it names Outlet as the driver"
    assert comments["kda_suggestions"] == "it names Outlet as the driver"
    assert comments["kda_summary_correct"] is None


def test_the_suggestion_judge_is_gpt_5_2_unless_the_judge_model_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GD_EVAL_JUDGE_MODEL", raising=False)
    with _judged(_PASS), patch("gooddata_eval.core.agentic.kda_skill.LLMJudge") as built:
        _run(_client(_kda_turn(), items=_SUGGESTED), _with(_FIELDS, check_suggestions=True))
    assert built.call_args.kwargs["model"] == "gpt-5.2"
    monkeypatch.setenv("GD_EVAL_JUDGE_MODEL", "gpt-4.1")
    with _judged(_PASS), patch("gooddata_eval.core.agentic.kda_skill.LLMJudge") as built:
        _run(_client(_kda_turn(), items=_SUGGESTED), _with(_FIELDS, check_suggestions=True))
    assert built.call_args.kwargs["model"] == "gpt-4.1"
