# (C) 2026 GoodData Corporation
from __future__ import annotations

from typing import Any, cast

import httpx
import pytest
from gooddata_eval.core.agentic import describe_object as kind
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.evaluators import describe_object as do
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError, LLMJudge
from gooddata_eval.core.models import ChatResult


class _Judge:
    model = "stub"

    def __init__(self, verdict: bool | None) -> None:
        self.verdict = verdict

    def score(self, input: str, expected_output: str, actual_output: str) -> tuple[bool, str]:
        if self.verdict is None:
            raise JudgeResponseError("unreadable")
        return self.verdict, "stub"


def test_a_describe_answer_must_rest_on_a_workspace_lookup() -> None:
    def grade(tools: list[str], expected: dict[str, Any]):
        return do.evaluate_answer(
            question="Explain the ARPU metric",
            answer="ARPU is Net Sales divided by Active Customers.",
            tool_names=tools,
            expected=expected,
            positive_judge=cast(LLMJudge, _Judge(True)),
            violation_judge=cast(LLMJudge, _Judge(False)),
        )

    assert grade(["set_skills", "search_objects"], {}).passed
    no_lookup = grade([], {})
    assert not no_lookup.passed
    assert no_lookup.detail["workspace_lookup"] is False
    # an item whose right answer is to ask back needs no lookup
    assert grade([], {"search": False}).passed


class _Client:
    """A chat client that answers every question with one lookup and one sentence."""

    def __init__(self, **_kwargs: Any) -> None:
        self.deleted: list[str] = []

    def create_conversation(self) -> str:
        return "conv"

    def send_message(self, conversation_id: str, question: str) -> ChatResult:
        return ChatResult.model_validate(
            {
                "textResponse": "ARPU is Net Sales divided by Active Customers.",
                "toolCallEvents": [{"functionName": "search_objects", "functionArguments": "{}", "result": "{}"}],
            }
        )

    def delete_conversation(self, conversation_id: str) -> None:
        self.deleted.append(conversation_id)

    def close(self) -> None:
        pass


@pytest.mark.parametrize(("verdict", "outcome"), [(True, "pass"), (False, "fail"), (None, "error")])
def test_the_item_passes_fails_or_errors_with_the_judge(
    monkeypatch: pytest.MonkeyPatch, verdict: bool | None, outcome: str
) -> None:
    monkeypatch.setattr(kind, "ChatClient", _Client)
    monkeypatch.setattr(kind, "make_judges", lambda model=None, needed=True: (_Judge(verdict), _Judge(False)))
    expected = {"must_include": ["Names the formula."]}
    if outcome == "pass":
        result = kind.evaluate_agentic_describe_object("h", "t", "ws", "Explain ARPU", expected, k=2)
        assert result.runs_passed == 2
        assert result.best_run_latency_s is not None
        return
    error_cls = kind.DescribeObjectAssertionError if outcome == "fail" else JudgeResponseError
    with pytest.raises(error_cls) as info:
        kind.evaluate_agentic_describe_object("h", "t", "ws", "Explain ARPU", expected, k=2)
    assert info.value.runs_passed == 0
    if outcome == "error":  # no run got a verdict: a harness error, not two failures
        assert info.value.harness_error is not None


def test_a_failed_request_ends_one_run_and_the_record_keeps_what_was_captured(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken(_Client):
        def send_message(self, conversation_id: str, question: str) -> ChatResult:
            raise httpx.ReadTimeout("slow")

    run = kind._run_once(cast(Any, _Broken()), "Explain ARPU", {}, None)
    assert run.result is None and "slow" in (run.error or "")
    answered = kind.DescribeRun("c", result=_Client().send_message("c", "q"))
    answered.result.response_id = "r1"
    (record,) = build_failed_runs([answered], passed=lambda _r: False, detail=lambda _r: {})
    assert (record["response_id"], record["tool_call_count"]) == ("r1", 1)


def test_an_unknown_describe_key_or_a_bad_k_fails_before_any_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kind, "ChatClient", lambda **_k: (_ for _ in ()).throw(AssertionError("no chat")))
    with pytest.raises(ValueError, match="invalid expected_output.*must_inlcude"):
        kind.evaluate_agentic_describe_object("h", "t", "ws", "Explain ARPU", {"must_inlcude": ["x"]})
    with pytest.raises(ValueError, match="k must be at least 1"):
        kind.evaluate_agentic_describe_object("h", "t", "ws", "Explain ARPU", {}, k=0)


@pytest.mark.parametrize(
    ("result", "counts"),
    [('{"results": []}', True), ("", False), ('{"error": "boom"}', False), ('{"success": false}', False)],
)
def test_only_a_lookup_that_returned_something_counts(result: str, counts: bool) -> None:
    assert kind.lookup_returned(result) is counts


def test_an_item_with_no_criteria_grades_without_a_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kind, "ChatClient", _Client)
    result = kind.evaluate_agentic_describe_object("h", "t", "ws", "Explain ARPU", {}, k=1)
    assert result.runs_passed == 1


def test_a_missing_describe_expectation_is_rejected_before_any_chat() -> None:
    with pytest.raises(ValueError, match="must be an object"):
        kind.evaluate_agentic_describe_object("h", "t", "ws", "Explain ARPU", cast(Any, None))
