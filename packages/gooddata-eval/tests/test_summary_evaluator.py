# (C) 2026 GoodData Corporation
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.evaluators import get_evaluator
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.evaluators.summary import DashboardSummaryEvaluator
from gooddata_eval.core.models import ChatResult, DatasetItem, SummaryInput

from tests._summary_responses import summary_response


def _next_verdict(it):
    """Next scripted judge result, raising it if it is an exception."""
    v = next(it)
    if isinstance(v, Exception):
        raise v
    return v


def _make_evaluator():
    with patch("openai.OpenAI"), patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}):
        ev = DashboardSummaryEvaluator()
        # The judges are built on first use; build them while the key is set.
        _ = ev._positive_judge, ev._violation_judge
        return ev


def _item(expected_output) -> DatasetItem:
    return DatasetItem(
        id="s1",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="Summarize the dashboard",
        expected_output=expected_output,
    )


def _chat(text: str = "Revenue grew QoQ; West is the top region.") -> ChatResult:
    return ChatResult.model_validate({"textResponse": text})


def test_passes_when_all_criteria_satisfied():
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(return_value=(True, "ok"))
    ev._violation_judge.score = MagicMock(return_value=(False, "characteristic absent"))

    item = _item({"must_include": ["a", "b"], "must_not_include": ["x"], "rubric": ["r"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is True
    # 4 bool checks, all True -> quality 1.0
    assert res.rank_key == (1, 1.0)


def test_fails_when_must_not_include_violated():
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(return_value=(True, "ok"))
    # violation judge detects the forbidden characteristic is present -> avoided=False
    ev._violation_judge.score = MagicMock(return_value=(True, "has a separate filter section"))

    item = _item({"must_include": ["a"], "must_not_include": ["x"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is False
    # include_0 True, exclude_0 False -> quality 0.5
    assert res.rank_key == (0, 0.5)


def test_fails_when_a_must_include_is_missing():
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(side_effect=[(True, "ok"), (False, "missing")])
    ev._violation_judge.score = MagicMock(return_value=(False, "characteristic absent"))

    item = _item({"must_include": ["a", "b"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is False
    assert res.rank_key == (0, 0.5)


def test_rubric_does_not_gate_pass_but_lowers_quality():
    ev = _make_evaluator()
    # must_include passes; rubric fails.
    ev._positive_judge.score = MagicMock(side_effect=[(True, "ok"), (False, "weak")])

    item = _item({"must_include": ["a"], "rubric": ["nice prose"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is True  # rubric failure does not fail the item
    assert res.rank_key == (1, 0.5)  # but quality reflects it


def test_non_dict_expected_output_is_a_single_gating_criterion():
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(return_value=(True, "ok"))

    item = _item("A good summary mentions the overall revenue trend.")
    res = ev.evaluate(item, _chat())

    assert res.passed is True
    assert res.rank_key == (1, 1.0)
    ev._positive_judge.score.assert_called_once()


# --- one unreadable judge body must not cost every other criterion ---


def test_one_ungraded_criterion_does_not_discard_the_ones_already_graded():
    """dashboard_summary makes ONE judge request PER CRITERION.

    Letting JudgeResponseError raise out of the loop discarded every criterion already
    graded and abandoned the ones after it -- a 4-criterion item losing all 4 to one bad
    body, ending as runs=0 with an empty best_detail, and dropping out of
    avg_quality_score's denominator entirely while the CLI still exited 0.
    """
    ev = _make_evaluator()
    verdicts = iter([(True, "ok"), JudgeResponseError("empty body twice"), (True, "ok")])
    ev._positive_judge.score = MagicMock(side_effect=lambda *a, **k: _next_verdict(verdicts))
    ev._violation_judge.score = MagicMock(return_value=(False, "characteristic absent"))

    item = _item({"must_include": ["a", "b"], "must_not_include": ["x"], "rubric": ["r"]})
    res = ev.evaluate(item, _chat())

    # include_0 graded True, include_1 ungraded, exclude_0 graded True, rubric_0 graded True.
    assert res.detail["include_0"] is True
    assert "include_1" not in res.detail, "an ungraded criterion must not be stored as a bool"
    assert "UNGRADED" in res.detail["include_1_reason"]
    assert res.detail["exclude_0"] is True
    assert res.detail["rubric_0"] is True
    assert res.detail["ungraded_criteria"] == 1
    assert res.error is None, "three criteria were graded; this run has a verdict"
    # An ungraded criterion is not a failed one -- no bool, so it stays out of the quality
    # denominator (3 graded checks, all True) -- but a mandatory fact the judge could not
    # confirm cannot carry a pass either.
    assert res.passed is False
    assert res.rank_key == (0, 1.0)


def test_an_ungraded_rubric_criterion_does_not_fail_the_item():
    # Rubric criteria never gate `passed`, so one the judge could not grade cannot either.
    ev = _make_evaluator()
    verdicts = iter([(True, "ok"), JudgeResponseError("empty body twice")])
    ev._positive_judge.score = MagicMock(side_effect=lambda *a, **k: _next_verdict(verdicts))

    item = _item({"must_include": ["a"], "rubric": ["r"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is True
    assert res.rank_key == (1, 1.0)
    assert res.detail["ungraded_criteria"] == 1


def test_an_ungraded_criterion_still_cannot_mask_a_real_failure():
    ev = _make_evaluator()
    verdicts = iter([(False, "missing"), JudgeResponseError("unparseable JSON")])
    ev._positive_judge.score = MagicMock(side_effect=lambda *a, **k: _next_verdict(verdicts))

    item = _item({"must_include": ["a", "b"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is False
    assert res.rank_key == (0, 0.0)


def test_an_item_with_no_gradeable_criterion_is_an_ungraded_run():
    # Nothing was assessed, so `passed` would still be its initial True -- a pass nobody
    # made. That is not a verdict: the run is reported ungraded, and the runner errors the
    # item only if none of its runs could be graded.
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(side_effect=JudgeResponseError("empty body twice"))

    item = _item({"must_include": ["a", "b"]})
    res = ev.evaluate(item, _chat())

    assert res.error is not None and "no readable verdict for any of the 2 criterion" in res.error
    assert res.passed is False
    assert res.rank_key < (0, 0.0), "an ungraded run must rank below every graded one"


def test_a_graded_rubric_cannot_carry_a_pass_when_every_gating_criterion_went_ungraded():
    """Both mandatory facts ungraded, one rubric line graded True.

    Keyed on "any bool in detail", the no-verdict guard was satisfied by the rubric bool,
    `passed` kept its initial True and quality read 100% -- a clean PASS with not one
    criterion that decides the verdict assessed. Worse than a silent FAIL: a false PASS is
    never investigated.
    """
    ev = _make_evaluator()
    verdicts = iter([JudgeResponseError("length"), JudgeResponseError("length"), (True, "nice prose")])
    ev._positive_judge.score = MagicMock(side_effect=lambda *a, **k: _next_verdict(verdicts))

    item = _item({"must_include": ["FACT A", "FACT B"], "rubric": ["r"]})
    res = ev.evaluate(item, _chat())

    assert res.passed is False
    assert res.error is not None and "2 criterion" in res.error
    assert res.detail["rubric_0"] is True, "what was graded is still kept"
    assert res.detail["ungraded_criteria"] == 2


def _recorded(name: str) -> ChatResult:
    body = summary_response(name)
    return ChatResult(text_response=body["summary"], raw_response=body)


def _agent_item(expected_output: Any, *, agent_id: str | None = "qa_summary_agent") -> DatasetItem:
    return DatasetItem(
        id="s2",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="Summarize the dashboard as the agent",
        expected_output=expected_output,
        summary_input=SummaryInput(dashboard_id="dash1", agent_id=agent_id),
    )


def _judged_evaluator() -> DashboardSummaryEvaluator:
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(return_value=(True, "ok"))
    ev._violation_judge.score = MagicMock(return_value=(False, "characteristic absent"))
    return ev


@pytest.mark.parametrize(
    ("expected_output", "agent_id", "message"),
    [
        ({"must_include": ["a"], "must_inlcude": ["b"]}, "qa_agent", "unknown expected_output key"),
        ({"must_include": "a"}, "qa_agent", "must_include must be a JSON array"),
        ({"no_data": "yes"}, "qa_agent", "no_data must be true or false"),
        ({"must_include": ["a"], "context_omitted": ["memories"]}, "qa_agent", "context_omitted must be a list"),
        ({"must_include": ["a"], "context_omitted": ["memory", "memory"]}, "qa_agent", "list of distinct"),
        ({"must_include": ["a"], "context_omitted": []}, None, "context_omitted needs summary_input.agent_id"),
        ({"no_data": False}, "qa_agent", "states no must_include or no_data: true"),
        ({"rubric": ["Reads as a coherent business summary"]}, None, "states no must_include or no_data: true"),
        ({"must_not_include": ["Describes the date-off chart as one quarter"]}, None, "states no must_include"),
        ({"no_data": True, "must_include": ["a"]}, None, "would never be checked"),
        ({"no_data": True, "context_omitted": []}, "qa_agent", "would never be checked"),
        ({"must_include": ["a", " "]}, None, "non-blank strings"),
        ({"must_include": ["a"], "visualizations_excluded": ["v1", "v1"]}, None, "distinct visualization ids"),
        ({"must_include": ["a"], "visualizations_excluded": "v1"}, None, "distinct visualization ids"),
        (None, None, "has no expected_output"),
        (" ", None, "blank string"),
        (["a"], None, "must be a JSON object or a criterion string, got list"),
    ],
)
def test_validate_rejects_an_item_the_checks_cannot_read(
    expected_output: Any, agent_id: str | None, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        DashboardSummaryEvaluator.validate(_agent_item(expected_output, agent_id=agent_id))


def test_validate_accepts_the_envelope_keys_the_loader_reads_from_expected_output() -> None:
    DashboardSummaryEvaluator.validate(
        _agent_item(
            {
                "rubric": ["Reads as a coherent business summary"],
                "test_kind": "dashboard_summary",
                "must_include": ["States the overall revenue trend"],
                "must_not_include": ["Numbers not present in the visualizations"],
                "summary_input": {"dashboard_id": "dash1"},
            },
            agent_id=None,
        )
    )


@pytest.mark.parametrize(
    "expected_output",
    [
        {"must_include": ["a"], "no_data": None, "context_omitted": None},
        {"must_include": ["a"], "rubric": None, "must_not_include": None},
        {"no_data": True},
    ],
)
def test_validate_accepts_null_as_unset_and_a_no_data_item_without_criteria(expected_output: dict[str, Any]) -> None:
    DashboardSummaryEvaluator.validate(_agent_item(expected_output, agent_id=None))


def test_null_criteria_are_graded_as_empty() -> None:
    ev = _judged_evaluator()
    item = _agent_item({"must_include": ["a"], "must_not_include": None, "rubric": None}, agent_id=None)
    DashboardSummaryEvaluator.validate(item)

    res = ev.evaluate(item, _recorded("with_agent"))

    assert res.detail["include_0"] is True
    assert "rubric_0" not in res.detail
    ev._violation_judge.score.assert_not_called()


@pytest.mark.parametrize(("expected_excluded", "passed"), [(["missing_chart"], True), ([], False)])
def test_visualizations_excluded_matches_the_recorded_partial_response(
    expected_excluded: list[str], passed: bool
) -> None:
    res = _judged_evaluator().evaluate(
        _agent_item({"must_include": ["a"], "visualizations_excluded": expected_excluded}, agent_id=None),
        _recorded("with_excluded"),
    )

    assert res.detail["dashboard_summary_visualizations_excluded_correct"] is passed
    assert res.passed is passed
    assert [v["code"] for v in res.detail["visualizations_excluded"]] == ["NOT_FOUND"]


def test_expected_no_data_passes_on_the_no_data_response_without_the_judge() -> None:
    ev = _judged_evaluator()

    res = ev.evaluate(_agent_item({"no_data": True}, agent_id=None), _recorded("no_data"))

    assert res.passed is True
    assert res.detail["dashboard_summary_no_data_correct"] is True
    ev._positive_judge.score.assert_not_called()
    ev._violation_judge.score.assert_not_called()


def test_expected_no_data_fails_on_a_summary_with_data() -> None:
    res = _judged_evaluator().evaluate(_agent_item({"no_data": True}), _recorded("with_agent"))

    assert res.passed is False
    assert res.detail["dashboard_summary_no_data_correct"] is False


def test_a_no_data_response_fails_an_item_that_expects_data_without_the_judge() -> None:
    ev = _judged_evaluator()

    res = ev.evaluate(_agent_item({"must_include": ["a"], "no_data": False}, agent_id=None), _recorded("no_data"))

    assert res.passed is False
    assert res.detail["dashboard_summary_no_data_correct"] is False
    ev._positive_judge.score.assert_not_called()


def test_an_item_without_no_data_still_sends_a_no_data_response_to_the_judge() -> None:
    ev = _judged_evaluator()

    res = ev.evaluate(_agent_item({"must_include": ["a"]}, agent_id=None), _recorded("no_data"))

    assert res.passed is True
    assert "dashboard_summary_no_data_correct" not in res.detail
    ev._positive_judge.score.assert_called_once()


def test_context_omitted_matches_the_recorded_agent_response() -> None:
    res = _judged_evaluator().evaluate(
        _agent_item({"must_include": ["a"], "no_data": False, "context_omitted": []}),
        _recorded("with_agent"),
    )

    assert res.passed is True
    assert res.detail["diagnostics"]["dashboard_summary_context_omitted_diagnostic"] is True
    assert res.detail["dashboard_summary_no_data_correct"] is True
    assert res.detail["agent_id"] == "qa_summary_agent"


def test_a_context_part_that_did_not_load_is_a_diagnostic_that_does_not_fail_the_run() -> None:
    recorded = _recorded("with_agent")
    assert recorded.raw_response is not None
    recorded.raw_response["contextOmitted"] = ["knowledge"]

    res = _judged_evaluator().evaluate(
        _agent_item({"must_include": ["a"], "context_omitted": []}, agent_id="qa_summary_agent"), recorded
    )

    assert res.passed is True
    assert res.detail["diagnostics"]["dashboard_summary_context_omitted_diagnostic"] is False
    assert res.detail["context_omitted"] == ["knowledge"]
    assert res.detail["include_0"] is True
    assert res.rank_key == (1, 1.0)


def test_a_response_without_context_omitted_reports_the_diagnostic_false() -> None:
    recorded = _recorded("with_agent")
    assert recorded.raw_response is not None
    del recorded.raw_response["contextOmitted"]

    res = _judged_evaluator().evaluate(
        _agent_item({"must_include": ["a"], "context_omitted": []}, agent_id="qa_summary_agent"), recorded
    )

    assert res.passed is True
    assert res.detail["diagnostics"]["dashboard_summary_context_omitted_diagnostic"] is False


@pytest.mark.parametrize("expected_output", [{"must_include": ["a"]}, {"must_include": ["a"], "context_omitted": []}])
@pytest.mark.parametrize("answered_agent", [None, "another_agent"])
def test_a_response_naming_another_agent_or_none_fails(
    answered_agent: str | None, expected_output: dict[str, Any]
) -> None:
    recorded = _recorded("with_agent")
    assert recorded.raw_response is not None
    recorded.raw_response.pop("agentId")
    if answered_agent is not None:
        recorded.raw_response["agentId"] = answered_agent

    res = _judged_evaluator().evaluate(_agent_item(expected_output, agent_id="qa_summary_agent"), recorded)

    assert recorded.raw_response["contextOmitted"] == []
    assert res.passed is False
    assert res.detail["dashboard_summary_agent_correct"] is False


def test_an_item_without_an_agent_gets_no_agent_check() -> None:
    res = _judged_evaluator().evaluate(_agent_item({"must_include": ["a"]}, agent_id=None), _recorded("no_data"))

    assert "dashboard_summary_agent_correct" not in res.detail


def test_a_non_string_context_part_fails_the_check() -> None:
    recorded = _recorded("with_agent")
    assert recorded.raw_response is not None
    recorded.raw_response["contextOmitted"] = [{"part": "memory"}, {"part": "knowledge"}]

    res = _judged_evaluator().evaluate(_agent_item({"must_include": ["a"], "context_omitted": []}), recorded)

    assert res.detail["diagnostics"]["dashboard_summary_context_omitted_diagnostic"] is False


def test_the_callers_own_exclusions_do_not_count_as_lost() -> None:
    recorded = _recorded("with_excluded")
    assert recorded.raw_response is not None
    recorded.raw_response["visualizationsExcluded"].append(
        {
            "visualizationId": "v2",
            "title": "Hidden child",
            "reason": "Excluded by the caller.",
            "code": "EXCLUDED_BY_CALLER",
        }
    )
    item = DatasetItem(
        id="s3",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="q",
        expected_output={"must_include": ["a"], "visualizations_excluded": ["missing_chart"]},
        summary_input=SummaryInput(dashboard_id="dash1", exclude_visualizations=["v2"]),
    )

    res = _judged_evaluator().evaluate(item, recorded)

    assert res.detail["dashboard_summary_visualizations_excluded_correct"] is True


def test_validate_rejects_expecting_the_callers_own_exclusion() -> None:
    item = DatasetItem(
        id="s3",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="q",
        expected_output={"must_include": ["a"], "visualizations_excluded": ["v2"]},
        summary_input=SummaryInput(dashboard_id="dash1", exclude_visualizations=["v2"]),
    )

    with pytest.raises(ValueError, match="excluded by summary_input.exclude_visualizations"):
        DashboardSummaryEvaluator.validate(item)


def test_an_unknown_visualizations_excluded_shape_fails_the_check() -> None:
    recorded = _recorded("with_agent")
    assert recorded.raw_response is not None
    recorded.raw_response["visualizationsExcluded"] = ["missing_chart"]

    res = _judged_evaluator().evaluate(
        _agent_item({"must_include": ["a"], "visualizations_excluded": []}, agent_id=None), recorded
    )

    assert res.passed is False
    assert res.detail["dashboard_summary_visualizations_excluded_correct"] is False


def test_evaluate_leaves_validation_to_its_callers_and_keeps_the_single_criterion_fallback() -> None:
    ev = _judged_evaluator()

    res = ev.evaluate(_item({"notes": "Reads as a summary"}), _chat())

    assert res.passed is True
    ev._positive_judge.score.assert_called_once()
    assert ev._positive_judge.score.call_args.kwargs["expected_output"] == "{'notes': 'Reads as a summary'}"


def test_a_no_data_response_goes_to_the_judge_and_a_failed_must_include_fails_the_item() -> None:
    ev = _make_evaluator()
    ev._positive_judge.score = MagicMock(return_value=(False, "the summary states no period"))
    ev._violation_judge.score = MagicMock(return_value=(False, "characteristic absent"))

    res = ev.evaluate(
        _agent_item({"must_include": ["States each chart's period"]}, agent_id=None), _recorded("no_data")
    )

    assert res.passed is False
    assert ev._positive_judge.score.call_args.kwargs["actual_output"].startswith("No data is available")


def _no_data_with_a_failed_chart() -> ChatResult:
    # gen-ai says noData when every chart that ran came back empty, even if others failed; the
    # failed chart is listed the way gen-ai lists one. The checks read the body, not the text.
    body = summary_response("no_data")
    body["visualizationsExcluded"] = [
        {
            "visualizationId": "failed_chart",
            "title": "Sales by Region",
            "reason": "Visualization execution failed: 500 Internal Server Error",
            "code": "EXECUTION_FAILED",
        }
    ]
    return ChatResult(text_response=body["summary"], raw_response=body)


@pytest.mark.parametrize(("expected_excluded", "passed"), [(None, False), ([], False), (["failed_chart"], True)])
def test_expected_no_data_fails_when_a_chart_failed_unless_the_item_lists_it(
    expected_excluded: list[str] | None, passed: bool
) -> None:
    ev = _judged_evaluator()

    res = ev.evaluate(
        _agent_item({"no_data": True, "visualizations_excluded": expected_excluded}, agent_id=None),
        _no_data_with_a_failed_chart(),
    )

    assert res.detail["dashboard_summary_no_data_correct"] is True
    assert res.detail["dashboard_summary_visualizations_excluded_correct"] is passed
    assert res.passed is passed
    ev._positive_judge.score.assert_not_called()


def test_the_registry_evaluator_grades_a_no_data_item_without_judge_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    ev = get_evaluator("dashboard_summary")

    res = ev.evaluate(_agent_item({"no_data": True}, agent_id=None), _recorded("no_data"))

    assert res.passed is True
    with pytest.raises(OSError, match="OPENAI_API_KEY"):
        ev.evaluate(_agent_item({"must_include": ["a"]}, agent_id=None), _recorded("with_agent"))


@pytest.mark.parametrize("expected_output", [{"must_include": ["a"]}, {"must_include": ["a"], "no_data": False}])
def test_an_item_that_expects_data_does_not_check_the_excluded_charts_unless_it_lists_them(
    expected_output: dict[str, Any],
) -> None:
    res = _judged_evaluator().evaluate(_agent_item(expected_output, agent_id=None), _recorded("with_excluded"))

    assert "dashboard_summary_visualizations_excluded_correct" not in res.detail
    assert res.passed is True


def test_the_string_fallback_is_one_gating_criterion() -> None:
    ev = _judged_evaluator()
    ev._positive_judge.score = MagicMock(return_value=(False, "missing"))
    item = _agent_item("States the revenue trend", agent_id=None)
    DashboardSummaryEvaluator.validate(item)

    res = ev.evaluate(item, _recorded("with_agent"))

    assert res.detail["include_0"] is False
    assert res.passed is False
