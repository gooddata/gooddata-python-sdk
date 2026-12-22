# (C) 2026 GoodData Corporation
import inspect
import json
import re
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from gooddata_eval.core.agentic import _langfuse as agentic_langfuse
from gooddata_eval.core.agentic._trace_linker import run_trace_link_inline
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.evaluators.summary import DashboardSummaryEvaluator
from gooddata_eval.core.models import ChatResult, DatasetItem
from gooddata_eval.core.runner import _run_one_item
from gooddata_eval.core.summary.evaluate import SummaryAssertionError, evaluate_dashboard_summary

from tests._fake_langfuse import FakeLangfuse
from tests._summary_responses import summary_response

_SCORES = "/api/public/scores"


def _posted_scores(fake_langfuse: FakeLangfuse) -> list[dict]:
    bodies: list[dict] = []
    for call in fake_langfuse.calls("POST", _SCORES):
        body = call["json"]
        bodies.extend(body if isinstance(body, list) else [body])
    return bodies


def _dataset_item(**overrides: Any) -> dict:
    return {
        "id": "item-1",
        "question": "Summarize the dashboard as the agent",
        "expected_output": {"must_include": ["States the gross profit trend"], "context_omitted": []},
        "summary_input": {"dashboard_id": "dash1", "agent_id": "qa_summary_agent"},
        **overrides,
    }


def _chat(name: str = "with_agent", **changes: Any) -> ChatResult:
    body = {**summary_response(name), **changes}
    return ChatResult(text_response=body["summary"], raw_response=body)


def _client(*results: ChatResult | Exception) -> MagicMock:
    client = MagicMock()
    client.ask.side_effect = list(results)
    return client


def _evaluator(*, judge_error: bool = False) -> DashboardSummaryEvaluator:
    with patch("openai.OpenAI"), patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}):
        ev = DashboardSummaryEvaluator()
        for judge, verdict in ((ev._positive_judge, True), (ev._violation_judge, False)):
            judge.score = MagicMock(
                side_effect=JudgeResponseError("empty body twice") if judge_error else None,
                return_value=(verdict, "ok"),
            )
    return ev


def _evaluate(client: MagicMock | None, **kwargs: Any) -> Any:
    params: dict[str, Any] = {
        "host": "https://h",
        "token": "tok",
        "workspace_id": "ws",
        "dataset_item": _dataset_item(),
        "dataset_name": "dashboard_summary",
        "run_timestamp": "2026-12-17_00-00-00",
        "client": client,
        "evaluator": _evaluator(),
        "langfuse": MagicMock(),
        **kwargs,
    }
    return evaluate_dashboard_summary(**params)


def _http_error(status: int, body: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://h/api/v1/ai/workspaces/ws/summary")
    response = httpx.Response(status, request=request, text=body)
    return httpx.HTTPStatusError(f"Summary request failed with {status}: {body}", request=request, response=response)


def test_evaluate_builds_and_closes_its_own_client_when_none_is_given() -> None:
    client = _client(_chat())
    with patch("gooddata_eval.core.summary.evaluate.SummaryClient", return_value=client) as client_cls:
        outcome = _evaluate(None)

    client_cls.assert_called_once_with(host="https://h", token="tok", workspace_id="ws")
    client.close.assert_called_once_with()
    assert outcome.runs_passed == 1


def test_evaluate_passes_and_returns_the_outcome() -> None:
    outcome = _evaluate(_client(_chat(), _chat()), k=2)

    assert outcome.runs_passed == 2
    assert outcome.runs_effective == 2
    assert outcome.detail["diagnostics"]["dashboard_summary_context_omitted_diagnostic"] is True
    assert outcome.detail["agent_id"] == "qa_summary_agent"
    assert outcome.failed_runs == []


def test_evaluate_raises_naming_the_failed_check() -> None:
    with pytest.raises(SummaryAssertionError) as exc_info:
        _evaluate(_client(_chat(agentId="another_agent")))

    exc = exc_info.value
    assert "Failed checks: dashboard_summary_agent_correct." in str(exc)
    assert "Gate pass@1 failed: 0/1 runs passed" in str(exc)
    assert exc.detail["agent_id"] == "another_agent"
    assert exc.runs_passed == 0


def test_a_context_part_that_did_not_load_passes_and_is_published_as_a_diagnostic(
    fake_langfuse: FakeLangfuse,
) -> None:
    with patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"):
        outcome = _evaluate(
            _client(_chat(contextOmitted=["memory"])), langfuse=None, submit_trace_link=run_trace_link_inline
        )

    assert outcome.runs_passed == 1
    assert outcome.detail["context_omitted"] == ["memory"]
    scores = {score["name"]: score for score in _posted_scores(fake_langfuse)}
    assert scores["dashboard_summary_context_omitted_diagnostic"]["value"] == 0
    assert scores["quality_score"]["value"] == 1


def test_evaluate_power_gate_fails_on_one_bad_run() -> None:
    with pytest.raises(SummaryAssertionError, match="pass\\^2 failed: 1/2"):
        _evaluate(_client(_chat(), _chat(agentId="another_agent")), k=2, gate="power")

    outcome = _evaluate(_client(_chat(), _chat(agentId="another_agent")), k=2, gate="any")
    assert outcome.runs_passed == 1
    assert len(outcome.failed_runs) == 1


def test_every_run_ungraded_is_a_judge_error_not_a_failure() -> None:
    with pytest.raises(JudgeResponseError, match="no readable verdict") as exc_info:
        _evaluate(_client(_chat(), _chat()), k=2, evaluator=_evaluator(judge_error=True))

    assert exc_info.value.runs_effective == 2
    assert exc_info.value.detail["unscored_runs"] == 2


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"summary_input": None}, "'item-1'.*summary_input"),
        ({"summary_input": {"dashboard_id": "dash1", "agentId": "qa_summary_agent"}}, "agentId"),
        ({"expected_output": {"must_include": ["a"], "contextOmitted": []}}, "unknown expected_output key"),
    ],
)
def test_an_invalid_item_fails_before_any_request(overrides: dict[str, Any], message: str) -> None:
    client = _client(_chat())
    submit = MagicMock()

    with pytest.raises(ValueError, match=message):
        _evaluate(client, dataset_item=_dataset_item(**overrides), submit_trace_link=submit)

    client.ask.assert_not_called()
    submit.assert_not_called()


def test_an_unknown_agent_raises_on_the_first_run() -> None:
    client = _client(
        _http_error(404, '{"detail":"Agent does not exist or is not available to the user.","code":"AGENT_NOT_FOUND"}'),
        _chat(),
    )

    with pytest.raises(httpx.HTTPStatusError, match="AGENT_NOT_FOUND"):
        _evaluate(client, k=2)

    assert client.ask.call_count == 1


def test_a_transient_error_on_one_run_keeps_the_graded_runs() -> None:
    outcome = _evaluate(_client(_chat(), _http_error(502, "Visualizations failed to execute.")), k=2, gate="any")

    assert outcome.runs_passed == 1
    assert outcome.detail["unscored_runs"] == 1
    assert "502" in outcome.detail["request_errors"][0]


def test_a_transient_error_fails_the_power_gate() -> None:
    with pytest.raises(SummaryAssertionError, match="pass\\^2 failed: 1/2"):
        _evaluate(_client(_chat(), _http_error(503, "busy")), k=2, gate="power")


def test_an_empty_answer_is_a_failed_run_not_a_request_error() -> None:
    body = json.dumps({"detail": "The LLM returned no text.", "code": "EMPTY_ANSWER"})
    outcome = _evaluate(_client(_http_error(502, body), _chat()), k=2, gate="any")

    assert outcome.runs_passed == 1
    assert "request_errors" not in outcome.detail
    assert outcome.failed_runs[0]["detail"]["summary_failed"] == "EMPTY_ANSWER"
    with pytest.raises(SummaryAssertionError, match="pass@1 failed: 0/1.*Summary failed: EMPTY_ANSWER"):
        _evaluate(_client(_http_error(502, body)))


def test_an_empty_answer_gets_a_quality_score_of_zero(fake_langfuse: FakeLangfuse) -> None:
    body = json.dumps({"detail": "The LLM returned no text.", "code": "EMPTY_ANSWER"})

    with (
        patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"),
        pytest.raises(SummaryAssertionError, match="Failed checks: dashboard_summary_answered"),
    ):
        _evaluate(_client(_http_error(502, body)), langfuse=None, submit_trace_link=run_trace_link_inline)

    scores = {score["name"]: score for score in _posted_scores(fake_langfuse)}
    assert scores["dashboard_summary_answered"]["value"] == 0
    assert scores["quality_score"]["value"] == 0


def test_a_used_up_quota_is_an_ungraded_run_not_a_failed_summary() -> None:
    body = json.dumps(
        {
            "detail": "You have reached the limit of 30 interactions per 24 hours. Please try again later.",
            "code": "LIMIT_EXCEEDED",
        }
    )

    outcome = _evaluate(_client(_http_error(429, body), _chat()), k=2, gate="any")

    assert outcome.runs_passed == 1
    assert "LIMIT_EXCEEDED" in outcome.detail["request_errors"][0]
    assert all("summary_failed" not in run["detail"] for run in outcome.failed_runs)


def test_a_gateway_timeout_is_an_errored_run() -> None:
    outcome = _evaluate(_client(_http_error(504, "upstream request timeout"), _chat()), k=2, gate="any")

    assert outcome.runs_passed == 1
    assert "504" in outcome.detail["request_errors"][0]
    assert all("summary_failed" not in run["detail"] for run in outcome.failed_runs)


def test_the_item_cannot_relabel_its_kind() -> None:
    client = _client(_chat())

    _evaluate(client, dataset_item=_dataset_item(test_kind="general_question"))

    assert client.ask.call_args.args[0].test_kind == "dashboard_summary"


def test_a_transient_error_on_every_run_raises_it() -> None:
    with pytest.raises(httpx.HTTPStatusError, match="502"):
        _evaluate(_client(_http_error(502, "busy"), _http_error(502, "busy")), k=2)


def test_signature_accepts_what_the_tavern_shim_passes() -> None:
    params = inspect.signature(evaluate_dashboard_summary).parameters

    for name in (
        "host",
        "token",
        "workspace_id",
        "dataset_item",
        "dataset_name",
        "run_timestamp",
        "model_version_override",
        "reasoning_effort",
        "k",
        "gate",
        "run_metadata_extra",
    ):
        assert name in params, name


def test_each_run_writes_its_own_dashboard_summary_pass(fake_langfuse: FakeLangfuse) -> None:
    with patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"):
        _evaluate(
            _client(_chat(), _chat(agentId="another_agent")),
            k=2,
            gate="any",
            langfuse=None,
            submit_trace_link=run_trace_link_inline,
        )

    scores = _posted_scores(fake_langfuse)
    passes = [s for s in scores if s["name"] == "dashboard_summary_pass"]
    assert sorted(score["value"] for score in passes) == [0, 1]
    names = {score["name"] for score in scores}
    for name in (
        "gate_passed",
        "pass_at_k",
        "pass_power_k",
        "dashboard_summary_context_omitted_diagnostic",
        "dashboard_summary_agent_correct",
        "include_0",
        "quality_score",
    ):
        assert name in names, name
    assert "agent_id" not in names
    assert "context_omitted" not in names


def test_an_item_with_only_judge_errors_and_request_errors_names_both() -> None:
    client = _client(_chat(), _http_error(503, "busy"))

    with pytest.raises(
        JudgeResponseError, match="no run of 2 could be graded: judge returned .* request failed for 1 run"
    ):
        _evaluate(client, k=2, evaluator=_evaluator(judge_error=True))


def test_an_item_that_needs_the_judge_fails_before_any_request_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = _client(_chat())

    with pytest.raises(OSError, match="OPENAI_API_KEY"):
        _evaluate(client, evaluator=None)

    client.ask.assert_not_called()


def test_a_no_data_item_runs_without_judge_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = _client(_chat("no_data"))

    outcome = _evaluate(
        client,
        dataset_item=_dataset_item(expected_output={"no_data": True}, summary_input={"dashboard_id": "dash1"}),
        evaluator=None,
    )

    assert outcome.runs_passed == 1
    assert outcome.detail["dashboard_summary_no_data_correct"] is True


@pytest.mark.parametrize(
    ("expected_output", "error"),
    [
        ({"must_include": ["States the gross profit trend"]}, "OSError: OPENAI_API_KEY"),
        ("States the gross profit trend", "OSError: OPENAI_API_KEY"),
        ({"must_inlcude": ["x"]}, "ValueError: .*unknown expected_output key"),
    ],
)
def test_the_cli_runner_fails_an_item_before_asking_when_it_needs_the_judge_without_a_key(
    monkeypatch: pytest.MonkeyPatch, expected_output: Any, error: str
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    backend = MagicMock()
    item = DatasetItem.model_validate(
        {
            **_dataset_item(expected_output=expected_output, summary_input={"dashboard_id": "dash1"}),
            "test_kind": "dashboard_summary",
            "dataset_name": "dashboard_summary",
        }
    )

    report = _run_one_item(item, backend, runs=1)

    assert report.error is not None and re.search(error, report.error), report.error
    backend.ask.assert_not_called()
