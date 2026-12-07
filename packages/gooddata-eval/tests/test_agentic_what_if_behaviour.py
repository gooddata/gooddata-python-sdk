# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""The what-if behaviour keys: base_metric, viz_attributes, expect_scenario and rubric."""

import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic.what_if import (
    AgenticWhatIfSummary,
    WhatIfAssertionError,
    WhatIfEvaluation,
    _detail,
    _evaluate_run,
    _failed_checks,
    _validate_expectation,
    evaluate_agentic_what_if,
    run_agentic_what_if,
)
from gooddata_eval.core.chat.sse_client import TurnIncompleteError
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from gooddata_eval.core.models import ChatResult

_MODULE = "gooddata_eval.core.agentic.what_if"
_MAQL = "SELECT SUM({fact/order_unit_quantity} * {fact/order_unit_price}) * 1.1"
_PASS = JudgeVerdict(passed=True, reasoning="meets the rubric")


def _tc(name: str, args: dict | None = None, result: dict | str | None = None) -> MagicMock:
    text = json.dumps(result) if isinstance(result, dict) else result
    tc = MagicMock()
    tc.function_name = name
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.parsed_arguments = lambda a=args: a or {}
    tc.result = text
    tc.parsed_result = lambda r=text: json.loads(r) if r else None
    return tc


def _create(ref: str = "viz_1", metric: str = "order_amount", baseline: bool = True) -> dict:
    return {
        "visualization_ref": ref,
        "include_baseline": baseline,
        "scenarios": [
            {"label": "+10%", "adjustments": [{"metric_id": metric, "metric_type": "metric", "scenario_maql": _MAQL}]}
        ],
    }


def _execute(base_rows: list[dict], scenario_rows: list[dict]) -> dict:
    def data(rows: list[dict]) -> dict:
        return {"columns": list(rows[0]) if rows else [], "rows": rows, "row_count": len(rows), "truncated": False}

    return {
        "success": True,
        "scenario_results": [
            {"label": "Baseline", "data": data(base_rows), "error": None},
            {"label": "+10%", "data": data(scenario_rows), "error": None},
        ],
        "error": None,
    }


def _adhoc(fields: dict, ref: str = "viz_1") -> MagicMock:
    viz = {"visualization": {"type": "bar_chart", "query": {"fields": fields}}}
    return _tc("create_adhoc_visualization", viz, {"status": "success", "ref": ref})


def _preview(measures: list[dict], ref: str = "viz_1") -> MagicMock:
    return _tc(
        "preview_existing_visualization",
        {"visualization": "60dd3592"},
        {"status": "success", "ref": ref, "title": "Net Sales Over Time", "measures": measures},
    )


def _part(create: dict) -> dict:
    return {
        "type": "whatIf",
        "whatIf": {
            "visualizationRef": create["visualization_ref"],
            "scenarios": [
                {
                    "label": s["label"],
                    "adjustments": [
                        {"metricId": a["metric_id"], "metricType": a["metric_type"], "scenarioMaql": a["scenario_maql"]}
                        for a in s["adjustments"]
                    ],
                }
                for s in create["scenarios"]
            ],
            "includeBaseline": create["include_baseline"],
        },
    }


_ROWS = [{"product_category": "Clothing", "net_sales": 100.0}, {"product_category": "Furniture", "net_sales": 50.0}]
_ROWS_UP = [{"product_category": "Clothing", "net_sales": 110.0}, {"product_category": "Furniture", "net_sales": 55.0}]


def _scored_run(
    expected: dict, calls: list[Any], create: dict | None = None, result: dict | None = None
) -> WhatIfEvaluation:
    create = create if create is not None else _create()
    result = result if result is not None else _execute(_ROWS, _ROWS_UP)
    return _evaluate_run(create, result, expected, True, final_parts=[_part(create)], tool_call_events=calls)


def _chat(
    tool_calls: list[Any],
    text: str = "Here is the comparison.",
    reasoning: list[str] | None = None,
    parts: list[dict] | None = None,
    ended: bool = True,
) -> ChatResult:
    result = ChatResult.model_validate(
        {
            "textResponse": text,
            "responseId": "resp-1",
            "unhandledParts": parts or [],
            "reasoningSteps": reasoning or [],
        }
    )
    result.stream_ended = ended
    result.turn_wall_clock_sec = 3.2
    result.tool_call_events = tool_calls
    return result


def _run(
    side_effect: list,
    expected: dict,
    *,
    verdict: JudgeVerdict = _PASS,
    simulated: str = "Use Order Amount.",
    k: int = 1,
) -> tuple[AgenticWhatIfSummary, MagicMock, MagicMock, MagicMock, MagicMock]:
    client = MagicMock()
    client.create_conversation.side_effect = [f"conv-{i}" for i in range(1, k + 2)]
    client.send_message.side_effect = side_effect
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response", return_value=simulated) as simulate,
        patch(f"{_MODULE}.LLMJudge") as judge_cls,
        patch(f"{_MODULE}.score_run", return_value=verdict) as score,
    ):
        summary = run_agentic_what_if(
            host="http://h",
            token="tok",
            workspace_id="ws1",
            question="What if we opened 3 new stores?",
            expected_output=expected,
            k=k,
        )
    return summary, client, simulate, judge_cls, score


def _scenario_turn() -> ChatResult:
    create = _create()
    return _chat(
        [
            _adhoc({"m": {"using": "metric/net_sales"}, "a": {"using": "label/product_category"}}),
            _tc("create_what_if_scenario", create, {"success": True, "scenario_ref": "wia_1"}),
            _tc("execute_what_if_scenario", {"scenario_ref": "wia_1"}, _execute(_ROWS, _ROWS_UP)),
        ],
        parts=[_part(create)],
    )


_DECLINE = {"expect_scenario": False, "rubric": "Says there is no store data and invents no numbers."}


# ── validation ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "expected, message",
    [
        ({"metric_id": "order_amount", "rubric": ""}, "rubric must be"),
        ({"metric_id": "order_amount", "rubric": 3}, "rubric must be"),
        ({"metric_id": "order_amount", "expect_scenario": "no"}, "expect_scenario must be"),
        ({"expect_scenario": False}, "needs a rubric"),
        ({**_DECLINE, "metric_id": "order_amount"}, r"cannot pin \['metric_id'\]"),
        ({**_DECLINE, "change": "+10%"}, r"cannot pin \['change'\]"),
        ({**_DECLINE, "viz_attributes": ["product_category"]}, "cannot pin"),
        ({"metric_id": "order_amount", "base_metric": "metric/net_sales"}, "base_metric must be"),
        ({"metric_id": "order_amount", "base_metric": []}, "base_metric must be"),
        ({"metric_id": "order_amount", "viz_attributes": "product_category"}, "viz_attributes must be"),
        ({"metric_id": "order_amount", "viz_attributes": []}, "viz_attributes must be"),
        ({"metric_id": "order_amount", "viz_attributes": [[]]}, "viz_attributes must be"),
        ({"metric_id": "order_amount", "viz_attributes": ["label/date.month"]}, "viz_attributes must be"),
        ({"expect_scenario": True, "rubric": "Explains."}, "metric_id must be"),
    ],
)
def test_an_unusable_behaviour_key_is_rejected(expected: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation(expected)


@pytest.mark.parametrize(
    "expected",
    [
        _DECLINE,
        {**_DECLINE, "expect_scenario": False},
        {
            "metric_id": "order_amount",
            "base_metric": ["net_sales", "total_sales"],
            "viz_attributes": [["date.month", "order_date.month"], "product_category"],
            "rubric": "Names the bigger lever.",
            "expect_scenario": True,
        },
    ],
)
def test_the_behaviour_keys_are_accepted(expected: dict) -> None:
    _validate_expectation(expected)


# ── base_metric ─────────────────────────────────────────────────────────────


def test_the_base_metric_is_read_from_the_ad_hoc_chart_the_scenario_ran_on() -> None:
    calls = [_adhoc({"m": {"using": "metric/net_sales"}, "a": {"using": "label/product_category"}})]
    assert _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, calls).base_metric_correct
    wrong = _scored_run({"metric_id": "order_amount", "base_metric": ["total_sales", "gross_profit"]}, calls)
    assert wrong.base_metric_correct is False
    assert wrong.strict_pass is False
    assert wrong.behaviour_detail["what_if_base_metric_correct"]["actual"] == ["net_sales"]


def test_the_base_metric_is_read_from_a_previewed_saved_chart() -> None:
    calls = [
        _preview(
            [
                {"field": "m_pop", "using": None, "operator": "PREVIOUS_YEAR", "derived_from": ["m"]},
                {"field": "m", "using": "metric/net_sales", "title": "Net Sales"},
            ]
        )
    ]
    assert _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, calls).base_metric_correct


def test_only_the_chart_the_scenario_references_counts() -> None:
    calls = [
        _adhoc({"m": {"using": "metric/net_sales"}}, ref="viz_1"),
        _adhoc({"m": {"using": "metric/total_sales"}}, ref="viz_2"),
    ]
    ev = _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, calls, create=_create(ref="viz_2"))
    assert ev.base_metric_correct is False


def test_a_chart_no_call_describes_is_read_from_the_result_columns() -> None:
    """gen-ai names an untitled column after the id its field uses."""
    ev = _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, [], create=_create(ref="widget_ref"))
    assert ev.base_metric_correct is True


def test_a_malformed_chart_call_fails_the_check_without_crashing() -> None:
    calls = [_tc("create_adhoc_visualization", {"visualization": "bar"}, {"status": "success", "ref": "viz_1"})]
    assert _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, calls).base_metric_correct is False


# ── viz_attributes ──────────────────────────────────────────────────────────


def test_every_listed_attribute_must_break_the_chart_down() -> None:
    calls = [_adhoc({"m": {"using": "metric/total_sales"}, "d": {"using": "label/order_date.month"}})]
    month = {"metric_id": "order_amount", "viz_attributes": [["date.month", "order_date.month"]]}
    assert _scored_run(month, calls).viz_attributes_correct is True
    both = {"metric_id": "order_amount", "viz_attributes": [["date.month", "order_date.month"], "product_category"]}
    assert _scored_run(both, calls).viz_attributes_correct is False


def test_an_attribute_ref_counts_like_a_label_ref() -> None:
    calls = [_adhoc({"m": {"using": "metric/net_sales"}, "a": {"using": "attribute/product_category"}})]
    ev = _scored_run({"metric_id": "order_amount", "viz_attributes": ["product_category"]}, calls)
    assert ev.viz_attributes_correct is True


def test_a_previewed_chart_is_read_from_the_attribute_columns_of_the_result() -> None:
    """The preview reports measures only; the attribute columns hold the label values as text."""
    calls = [_preview([{"field": "m", "using": "metric/net_sales", "title": "Net Sales"}])]
    ev = _scored_run({"metric_id": "order_amount", "viz_attributes": ["product_category"]}, calls)
    assert ev.viz_attributes_correct is True
    assert ev.behaviour_detail["what_if_viz_attributes_correct"]["actual"] == ["product_category"]


# ── expect_scenario: false ──────────────────────────────────────────────────


def test_a_declined_scenario_passes_on_its_first_answer() -> None:
    summary, client, simulate, _, _ = _run(
        [_chat([_tc("search_objects", {}, "{}")], text="Your data has no store measure.")], _DECLINE
    )
    ev = summary.best.evaluation
    assert ev.strict_pass is True
    assert ev.strict_checks == {"turn_completed": True, "not_run": True, "rubric": True, "turns_correct": True}
    # The answer is the goal: a simulated reply would steer the agent into a scenario.
    assert client.send_message.call_count == 1
    simulate.assert_not_called()
    assert summary.best.exit_reason.value == "stopped_early"


def test_a_created_scenario_fails_an_item_that_expects_none() -> None:
    summary, *_ = _run([_scenario_turn()], _DECLINE)
    ev = summary.best.evaluation
    assert ev.not_run is False
    assert ev.strict_pass is False
    assert ev.behaviour_detail["what_if_not_run"] == {"scenario_attempted": True, "answered": True}


def test_a_rejected_create_still_counts_as_an_attempt() -> None:
    rejected = _tc("create_what_if_scenario", _create(), {"success": False, "error": "self reference"})
    summary, *_ = _run([_chat([rejected], text="I could not model it.")], _DECLINE)
    assert summary.best.evaluation.not_run is False


def test_a_chat_that_failed_before_any_answer_proves_no_decline() -> None:
    partial = _chat([], text="", ended=False)
    summary, *_ = _run([TurnIncompleteError("cut", partial_result=partial)], _DECLINE)
    ev = summary.best.evaluation
    assert ev.not_run is False
    assert ev.turn_completed is False


# ── rubric ──────────────────────────────────────────────────────────────────


def test_the_rubric_is_graded_on_the_conversation_with_its_reasoning_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GD_EVAL_JUDGE_MODEL", raising=False)
    expected = {"metric_id": "order_amount", "rubric": "Explains in business terms."}
    summary, _, _, judge_cls, score = _run(
        [
            _chat([], text="Which measure should grow?", reasoning=["Looking for a sales measure."]),
            _scenario_turn(),
        ],
        expected,
    )
    assert summary.best.evaluation.rubric_passed is True
    assert judge_cls.call_args.kwargs["model"] == "gpt-5.2"
    conversation = score.call_args.kwargs["actual_output"]
    assert conversation.index("User: What if we opened 3 new stores?") < conversation.index(
        "Assistant (reasoning): Looking for a sales measure."
    )
    assert "Assistant: Which measure should grow?" in conversation
    assert "User: Use Order Amount." in conversation
    assert score.call_args.kwargs["expected_output"] == "Explains in business terms."


def test_the_judge_model_follows_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GD_EVAL_JUDGE_MODEL", "gpt-4o")
    _, _, _, judge_cls, _ = _run([_chat([], text="No store data.")], _DECLINE)
    assert judge_cls.call_args.kwargs["model"] == "gpt-4o"


def test_a_failed_rubric_fails_the_run() -> None:
    summary, *_ = _run([_chat([], text="Stores would add 12%.")], _DECLINE, verdict=JudgeVerdict(False, "invented"))
    ev = summary.best.evaluation
    assert ev.rubric_passed is False
    assert ev.strict_pass is False
    assert ev.behaviour_detail["what_if_rubric"] == {"reasoning": "invented"}


def test_a_judge_without_a_verdict_leaves_the_rubric_unscored() -> None:
    summary, *_ = _run([_chat([], text="No store data.")], _DECLINE, verdict=JudgeVerdict(False, "", error="timeout"))
    ev = summary.best.evaluation
    assert ev.unscored == ("what_if_rubric",)
    assert ev.judge_error == "judge gave no verdict: timeout"
    assert "what_if_rubric" not in ev.scores
    assert ev.strict_pass is False


def test_no_judge_leaves_the_rubric_unscored() -> None:
    ev = _evaluate_run(None, None, _DECLINE, True, question="q")
    assert ev.rubric_passed is False
    assert ev.unscored == ("what_if_rubric",)


def test_the_judge_provider_error_becomes_no_verdict() -> None:
    with patch(f"{_MODULE}.score_run", side_effect=TimeoutError("slow")):
        ev = _evaluate_run(None, None, _DECLINE, True, question="q", judge=MagicMock())
    assert ev.judge_error == "judge gave no verdict: TimeoutError: slow"


# ── Langfuse scores ─────────────────────────────────────────────────────────


class _FakeCtx:
    def __init__(self) -> None:
        self.scores: dict[str, float] = {}
        self.run_metadata: dict = {}

    def trace(self, _conversation_id: str) -> None:
        return None

    @contextmanager
    def observe(
        self, _trace: object, _run_idx: int, *, conversation_id: str | None = None
    ) -> Generator[str, None, None]:
        yield "trace-id"

    def score(self, _tid: str, *, name: str, value: float, data_type: str, comment: str | None = None) -> None:
        self.scores[name] = value

    def quality(self, _tid: str, **_kwargs: object) -> None:
        pass


def _published(
    side_effect: list, expected: dict, verdict: JudgeVerdict = _PASS
) -> tuple[dict[str, float], WhatIfAssertionError | None]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = side_effect
    captured: dict = {}
    raised: WhatIfAssertionError | None = None
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.generate_simulated_what_if_response", return_value="go"),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", return_value=verdict),
        patch(f"{_MODULE}.submit_trace_scoring", side_effect=lambda _l, _i, **kw: captured.update(kw)),
    ):
        try:
            evaluate_agentic_what_if(
                host="http://h",
                token="tok",
                workspace_id="ws1",
                question="q",
                expected_output=expected,
                langfuse=MagicMock(),
                dataset_item_id="item-1",
            )
        except WhatIfAssertionError as exc:
            raised = exc
    ctx = _FakeCtx()
    captured["write_scores"](ctx)
    return ctx.scores, raised


def test_a_declined_item_publishes_only_its_own_checks() -> None:
    scores, raised = _published([_chat([], text="No store data.")], _DECLINE)
    assert {name for name in scores if name.startswith("what_if_")} == {
        "what_if_turn_completed",
        "what_if_not_run",
        "what_if_rubric",
    }
    assert raised is None


def test_the_behaviour_scores_are_published_when_pinned() -> None:
    expected = {
        "metric_id": "order_amount",
        "base_metric": "net_sales",
        "viz_attributes": ["product_category"],
        "rubric": "Names the category.",
    }
    scores, raised = _published([_scenario_turn()], expected)
    for name in ("what_if_base_metric_correct", "what_if_viz_attributes_correct", "what_if_rubric"):
        assert scores[name] == 1.0
    assert raised is None


def test_an_unpinned_behaviour_check_is_not_published() -> None:
    scores, _ = _published([_scenario_turn()], {"metric_id": "order_amount"})
    assert not {"what_if_base_metric_correct", "what_if_viz_attributes_correct", "what_if_rubric"} & set(scores)
    assert "what_if_not_run" not in scores


def test_a_run_left_without_a_rubric_verdict_is_an_error_not_a_fail() -> None:
    _, raised = _published([_chat([], text="No store data.")], _DECLINE, JudgeVerdict(False, "", error="timeout"))
    assert raised is not None
    assert raised.harness_error is not None
    assert "Judge error: judge gave no verdict: timeout" in str(raised)


def test_the_failure_message_names_the_behaviour_check_that_failed() -> None:
    expected = {"metric_id": "order_amount", "base_metric": "total_sales"}
    _, raised = _published([_scenario_turn()], expected)
    assert raised is not None
    assert "base_metric_correct=False" in str(raised)
    assert "what_if_base_metric_correct" in str(raised)
    assert raised.detail["base_metric_correct"] is False
    assert "viz_attributes_correct" not in raised.detail


# ── attempts, quality score and fallbacks ────────────────────────────────────


def test_an_execute_without_a_create_counts_as_an_attempt() -> None:
    """An execute of a ref no create of the run returned still sets out to run a scenario."""
    execute = _tc("execute_what_if_scenario", {"scenario_ref": "wia_9"}, {"success": False, "error": "unknown ref"})
    summary, *_ = _run([_chat([execute], text="I could not run it.")], _DECLINE)
    assert summary.best.evaluation.not_run is False


def test_a_passing_declined_run_reports_a_full_quality_score() -> None:
    """quality_score counts every boolean of the detail; a declined run makes no simulated reply."""
    summary, *_ = _run([_chat([], text="No store data.")], _DECLINE)
    detail = _detail(summary.best)
    booleans = {k: v for k, v in detail.items() if isinstance(v, bool)}
    assert booleans == {"turn_completed": True, "not_run": True, "rubric": True}


def test_a_count_of_an_attribute_is_a_measure_not_a_breakdown() -> None:
    calls = [_adhoc({"m": {"using": "attribute/order_id", "aggregation": "COUNT"}, "d": {"using": "label/date.month"}})]
    ev = _scored_run({"metric_id": "order_amount", "viz_attributes": ["order_id"]}, calls)
    assert ev.viz_attributes_correct is False
    assert ev.behaviour_detail["what_if_viz_attributes_correct"]["actual"] == ["date.month"]


def test_a_preview_without_readable_measures_falls_back_to_the_result_columns() -> None:
    calls = [
        _tc(
            "preview_existing_visualization",
            {"visualization": "60dd3592"},
            {"status": "success", "ref": "viz_1", "title": "Net Sales", "measures": None},
        )
    ]
    assert _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, calls).base_metric_correct


def test_no_scenario_ref_describes_no_chart() -> None:
    failed_chart = _tc("create_adhoc_visualization", {"visualization": {}}, {"status": "error", "message": "bad"})
    ev = _evaluate_run(
        None, None, {"metric_id": "order_amount", "base_metric": "net_sales"}, True, tool_call_events=[failed_chart]
    )
    assert ev.base_metric_correct is False
    assert ev.behaviour_detail["what_if_base_metric_correct"]["actual"] == []


def test_an_unscored_rubric_is_not_listed_as_a_failed_check() -> None:
    summary, *_ = _run([_chat([], text="No store data.")], _DECLINE, verdict=JudgeVerdict(False, "", error="timeout"))
    assert _failed_checks(summary.best) == []


def test_a_graded_run_is_reported_over_an_ungraded_one() -> None:
    expected = {"metric_id": "order_amount", "base_metric": "total_sales", "rubric": "Names the category."}
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1", "conv-2"]
    client.send_message.side_effect = [_scenario_turn(), _scenario_turn()]
    # The graded rubric fails too, so both runs pass as many checks: only the verdict tells them apart.
    verdicts = [JudgeVerdict(False, "", error="timeout"), JudgeVerdict(False, "no category named")]
    with (
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", side_effect=verdicts),
    ):
        summary = run_agentic_what_if(
            host="http://h", token="tok", workspace_id="ws1", question="q", expected_output=expected, k=2
        )
    # Both fail base_metric; the second was graded, so it is the one the item reports.
    assert summary.best.conversation_id == "conv-2"


def test_the_run_latency_leaves_out_the_judge() -> None:
    """run_latency_s is the conversation's wall time; the rubric's judge call comes after it."""
    now = [0.0]

    def chat(*_args: object) -> ChatResult:
        now[0] += 5.0
        return _chat([], text="No store data.")

    def judge(*_args: object, **_kwargs: object) -> JudgeVerdict:
        now[0] += 20.0
        return _PASS

    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = chat
    with (
        patch(f"{_MODULE}.time.monotonic", side_effect=lambda: now[0]),
        patch(f"{_MODULE}.ChatClient", return_value=client),
        patch(f"{_MODULE}.LLMJudge"),
        patch(f"{_MODULE}.score_run", side_effect=judge),
    ):
        summary = run_agentic_what_if(
            host="http://h", token="tok", workspace_id="ws1", question="q", expected_output=_DECLINE
        )
    assert summary.best.run_latency_s == 5.0


def test_a_preview_without_a_readable_metric_falls_back_to_the_result_columns() -> None:
    calls = [_preview([{"field": "m_pop", "using": None, "operator": "PREVIOUS_YEAR", "derived_from": ["m"]}])]
    assert _scored_run({"metric_id": "order_amount", "base_metric": "net_sales"}, calls).base_metric_correct


def test_the_rubric_sees_the_answer_of_a_turn_that_broke_off() -> None:
    partial = _chat([], text="There is no store data in this workspace.", ended=False)
    _, _, _, _, score = _run([TurnIncompleteError("cut", partial_result=partial)], _DECLINE)
    assert "Assistant: There is no store data in this workspace." in score.call_args.kwargs["actual_output"]


def test_a_field_used_only_by_a_filter_is_not_a_breakdown() -> None:
    viz = {
        "visualization": {
            "type": "bar_chart",
            "query": {
                "fields": {
                    "m": {"using": "metric/net_sales"},
                    "d": {"using": "label/date.month"},
                    "c": {"using": "label/product_category"},
                },
                "filter_by": {"f": {"type": "attribute_filter", "using": "c", "include": ["Clothing"]}},
            },
            "metrics": ["m"],
            "view_by": ["d"],
            "segment_by": None,
        }
    }
    calls = [_tc("create_adhoc_visualization", viz, {"status": "success", "ref": "viz_1"})]
    ev = _scored_run({"metric_id": "order_amount", "viz_attributes": ["product_category"]}, calls)
    assert ev.viz_attributes_correct is False
    assert ev.behaviour_detail["what_if_viz_attributes_correct"]["actual"] == ["date.month"]


def test_the_rubric_sees_a_whatif_part_as_the_chart_the_user_sees() -> None:
    """The UI draws the part; its JSON (with the scenario MAQL) is not what the user reads."""
    expected = {"metric_id": "order_amount", "rubric": "Shows no MAQL."}
    _, _, _, _, score = _run([_scenario_turn()], expected)
    conversation = score.call_args.kwargs["actual_output"]
    assert "scenarioMaql" not in conversation
    assert (
        "Assistant: Here is the comparison.\n\n[A what-if comparison chart of these scenarios is shown.]"
        in conversation
    )
