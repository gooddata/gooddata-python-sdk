# (C) 2026 GoodData Corporation
import inspect
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from gooddata_eval.core.agentic import _langfuse as agentic_langfuse
from gooddata_eval.core.agentic._trace_linker import run_trace_link_inline
from gooddata_eval.core.models import ChatResult
from gooddata_eval.core.semantic_search.evaluate import SemanticSearchAssertionError, evaluate_semantic_search
from gooddata_eval.core.semantic_search.http_client import SearchAnswerError, SearchBodyError

from tests._fake_langfuse import FakeLangfuse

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
        "question": "revenue",
        "expected_output": {"expected_objects": ["metric/net_sales"], "top_k": 3},
        "semantic_search_input": {"object_types": ["metric"], "deep_search": False, "limit": 10},
        **overrides,
    }


def _chat(*refs: str) -> ChatResult:
    results = [{"type": r.split("/", 1)[0], "id": r.split("/", 1)[1]} for r in refs]
    return ChatResult(
        text_response=", ".join(refs),
        raw_response={"results": results, "relationships": [], "request_retries": 0},
    )


_HIT = ("metric/total_sales", "metric/net_sales")
_MISS = ("metric/cogs", "metric/returns", "metric/arpu", "metric/net_sales")


def _client(*answers: tuple[str, ...]) -> MagicMock:
    client = MagicMock()
    client.ask.side_effect = [_chat(*a) for a in answers]
    return client


def _evaluate(client: MagicMock | None, **kwargs: Any) -> Any:
    params: dict[str, Any] = {
        "host": "https://h",
        "token": "tok",
        "workspace_id": "ws",
        "dataset_item": _dataset_item(),
        "dataset_name": "semantic_search",
        "run_timestamp": "2026-12-21_00-00-00",
        "client": client,
        "langfuse": MagicMock(),
        **kwargs,
    }
    return evaluate_semantic_search(**params)


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://h/api/v1/actions/workspaces/ws/ai/search")
    return httpx.HTTPStatusError(f"failed with {status}", request=request, response=httpx.Response(status))


def test_passes_and_returns_the_outcome() -> None:
    outcome = _evaluate(_client(_HIT, _HIT), k=2)

    assert outcome.runs_passed == 2
    assert outcome.runs_effective == 2
    assert outcome.detail["expected_ranks"] == {"metric/net_sales": 2}
    assert outcome.failed_runs == []


def test_raises_on_fail_with_the_ranks_and_the_results() -> None:
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(_client(_MISS))

    exc = exc_info.value
    assert "expected_found" in str(exc)
    assert "Expected within the top 3: metric/net_sales at rank 4." in str(exc)
    assert "Returned 4 result(s): metric/cogs" in str(exc)
    assert "None" not in str(exc)
    assert exc.detail["expected_ranks"] == {"metric/net_sales": 4}
    assert exc.runs_passed == 0
    assert len(exc.failed_runs) == 1


def test_power_gate_fails_on_one_bad_run() -> None:
    with pytest.raises(SemanticSearchAssertionError, match="pass\\^2 failed: 1/2"):
        _evaluate(_client(_HIT, _MISS), k=2, gate="power")

    assert _evaluate(_client(_HIT, _MISS), k=2, gate="any").runs_passed == 1


def test_builds_and_closes_its_own_client_when_none_is_given() -> None:
    client = _client(_HIT)
    with patch("gooddata_eval.core.semantic_search.evaluate.SemanticSearchClient", return_value=client) as cls:
        outcome = _evaluate(None)

    cls.assert_called_once_with(host="https://h", token="tok", workspace_id="ws")
    client.close.assert_called_once()
    assert outcome.runs_passed == 1


def test_leaves_an_injected_client_open() -> None:
    client = _client(_HIT)
    _evaluate(client)
    client.close.assert_not_called()


def test_an_invalid_item_fails_before_any_request() -> None:
    client = _client(_HIT)
    with pytest.raises(ValueError, match="expectd_ids"):
        _evaluate(client, dataset_item=_dataset_item(expected_output={"expectd_ids": ["metric/a"]}))
    item = _dataset_item()
    del item["semantic_search_input"]
    with pytest.raises(ValueError, match="'item-1'.*semantic_search_input"):
        _evaluate(client, dataset_item=item)
    client.ask.assert_not_called()


def test_a_transient_error_on_one_run_keeps_the_graded_runs() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), _http_error(503)]

    outcome = _evaluate(client, k=2, gate="any")

    assert outcome.runs_passed == 1
    assert "503" in outcome.detail["request_errors"][0]


def test_a_transient_error_on_every_run_raises_it() -> None:
    client = MagicMock()
    client.ask.side_effect = [_http_error(503)] * 2
    with pytest.raises(httpx.HTTPStatusError, match="503"):
        _evaluate(client, k=2)


def test_a_client_error_raises_on_the_first_run() -> None:
    client = MagicMock()
    client.ask.side_effect = [_http_error(403), _chat(*_HIT)]
    with pytest.raises(httpx.HTTPStatusError, match="403"):
        _evaluate(client, k=2)
    assert client.ask.call_count == 1


def test_signature_accepts_what_the_tavern_shim_passes() -> None:
    params = inspect.signature(evaluate_semantic_search).parameters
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


def test_scores_are_written_per_run(fake_langfuse: FakeLangfuse) -> None:
    with patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"):
        _evaluate(_client(_HIT, _MISS), k=2, gate="any", langfuse=None, submit_trace_link=run_trace_link_inline)

    scores = _posted_scores(fake_langfuse)
    passes = [s for s in scores if s["name"] == "semantic_search_pass"]
    assert sorted(s["value"] for s in passes) == [0, 1]
    names = {s["name"] for s in scores}
    for name in ("gate_passed", "pass_at_k", "expected_found", "result_count", "quality_score"):
        assert name in names, name


def test_a_missing_object_is_named_not_found() -> None:
    client = MagicMock()
    client.ask.return_value = ChatResult(text_response="", raw_response={"results": []})
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client)
    assert "metric/net_sales not found" in str(exc_info.value)
    assert "Returned 0 result(s): none." in str(exc_info.value)
    assert "None" not in str(exc_info.value)


def test_power_gate_fails_when_a_run_was_not_graded() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), _http_error(503)]
    with pytest.raises(SemanticSearchAssertionError, match="pass\\^2 failed: 1/2"):
        _evaluate(client, k=2, gate="power")


def test_no_score_is_written_for_a_run_that_was_not_graded(fake_langfuse: FakeLangfuse) -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), _http_error(503)]
    with patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"):
        _evaluate(client, k=2, gate="any", langfuse=None, submit_trace_link=run_trace_link_inline)

    passes = [s for s in _posted_scores(fake_langfuse) if s["name"] == "semantic_search_pass"]
    assert [s["value"] for s in passes] == [1]


def test_a_run_that_was_not_graded_is_recorded_as_an_error_not_a_search_fail() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), _http_error(503)]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="power")
    [record] = exc_info.value.failed_runs
    assert record["run_index"] == 2
    assert record["error"] is not None
    assert "503" in record["error"]
    assert record["outcome"]["status"] == "error"


def test_the_failure_message_names_the_found_object_by_its_title() -> None:
    client = MagicMock()
    results = [{"type": "metric", "id": f"m{i}", "title": f"M{i}"} for i in range(3)]
    results.append({"type": "metric", "id": "net_sales", "title": "Net Sales"})
    client.ask.return_value = ChatResult(text_response="", raw_response={"results": results})
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client)
    assert 'Expected within the top 3: metric/net_sales "Net Sales" at rank 4.' in str(exc_info.value)


def test_the_failure_message_names_the_hidden_and_forbidden_objects_by_their_titles() -> None:
    client = MagicMock()
    results = [
        {"type": "metric", "id": "net_sales", "title": "Net Sales"},
        {"type": "metric", "id": "cogs", "title": "COGS"},
        {"type": "metric", "id": "secret", "title": "Secret", "isHidden": True},
    ]
    client.ask.return_value = ChatResult(text_response="", raw_response={"results": results})
    item = _dataset_item(
        expected_output={"expected_objects": ["metric/net_sales"], "forbidden_objects": ["metric/cogs"]}
    )
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, dataset_item=item)
    message = str(exc_info.value)
    assert 'Forbidden objects returned: metric/cogs "COGS".' in message
    assert 'Hidden objects returned: metric/secret "Secret".' in message


def test_the_failure_message_of_an_item_without_expected_objects_has_no_expected_note() -> None:
    client = MagicMock()
    results = [{"type": "metric", "id": "cogs", "title": "COGS"}]
    client.ask.return_value = ChatResult(text_response="", raw_response={"results": results})
    item = _dataset_item(expected_output={"forbidden_objects": ["metric/cogs"]})
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, dataset_item=item)
    message = str(exc_info.value)
    assert "Expected within" not in message
    assert 'Forbidden objects returned: metric/cogs "COGS".' in message


def test_an_item_without_an_id_writes_no_score(fake_langfuse: FakeLangfuse) -> None:
    with patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"):
        _evaluate(
            _client(_HIT),
            dataset_item=_dataset_item(id=""),
            langfuse=None,
            submit_trace_link=run_trace_link_inline,
        )
    assert _posted_scores(fake_langfuse) == []


def _syncing_error() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://h/api/v1/actions/workspaces/ws/ai/search")
    body = {"results": [], "error": {"statusCode": 503, "reason": "METADATA_SYNC_IN_PROGRESS"}}
    return SearchBodyError(
        "index syncing", request=request, response=httpx.Response(503, json=body), reason="METADATA_SYNC_IN_PROGRESS"
    )


def test_the_power_gate_message_describes_the_failing_run_not_the_passing_one() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat("metric/cogs", "metric/net_sales"), _chat("metric/cogs", "metric/returns")]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="power")
    message = str(exc_info.value)
    assert "Failed checks: expected_found." in message
    assert "metric/net_sales not found" in message
    assert "at rank 2" not in message


def test_a_power_gate_failed_only_by_an_error_describes_no_passing_run() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), _http_error(503)]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="power")
    message = str(exc_info.value)
    assert "Request errors:" in message
    assert "Expected within" not in message
    assert "Returned" not in message


def test_an_answer_that_cannot_be_graded_is_an_errored_run_and_the_graded_runs_are_kept() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), SearchAnswerError("Search answered 200 with a body that is not JSON")]
    outcome = _evaluate(client, k=2, gate="any")
    assert outcome.runs_passed == 1
    [record] = outcome.failed_runs
    assert record["outcome"]["status"] == "error"
    assert "not JSON" in record["error"]


def test_runs_after_an_index_that_kept_syncing_are_not_sent() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat(*_HIT), _syncing_error(), _chat(*_HIT)]
    outcome = _evaluate(client, k=3, gate="any")
    assert client.ask.call_count == 2
    assert outcome.runs_effective == 3
    assert [r["outcome"]["status"] for r in outcome.failed_runs] == ["error", "error"]
    assert "not sent" in outcome.failed_runs[1]["error"]


def test_no_score_is_written_for_a_run_whose_search_returned_an_error(fake_langfuse: FakeLangfuse) -> None:
    client = MagicMock()
    syncing = ChatResult(
        raw_response={"results": [], "error": {"statusCode": 503, "reason": "METADATA_SYNC_IN_PROGRESS"}}
    )
    client.ask.side_effect = [_chat(*_HIT), syncing]
    with patch.object(agentic_langfuse, "get_model_version", return_value="gpt-5.2"):
        _evaluate(client, k=2, gate="any", langfuse=None, submit_trace_link=run_trace_link_inline)
    passes = [s for s in _posted_scores(fake_langfuse) if s["name"] == "semantic_search_pass"]
    assert [s["value"] for s in passes] == [1]
    counts = [s for s in _posted_scores(fake_langfuse) if s["name"] == "result_count"]
    assert len(counts) == 1


def test_runs_after_a_failed_sync_are_still_sent() -> None:
    request = httpx.Request("POST", "https://h/api/v1/actions/workspaces/ws/ai/search")
    failed_sync = SearchBodyError(
        "sync failed", request=request, response=httpx.Response(503), reason="METADATA_SYNC_REQUEST_ERROR"
    )
    client = MagicMock()
    client.ask.side_effect = [failed_sync, _chat(*_HIT)]
    outcome = _evaluate(client, k=2, gate="any")
    assert client.ask.call_count == 2
    assert outcome.runs_passed == 1


def test_the_failure_message_describes_the_best_failing_run() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat("metric/cogs", "metric/arpu"), _chat("metric/net_sales", "metric/cogs")]
    item = _dataset_item(
        expected_output={"expected_objects": ["metric/net_sales"], "top_k": 3, "forbidden_objects": ["metric/cogs"]}
    )
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="any", dataset_item=item)
    message = str(exc_info.value)
    assert "Failed checks: forbidden_absent." in message
    assert "metric/net_sales at rank 1" in message


def test_a_run_whose_search_returned_an_error_counts_as_ungraded_in_the_gate_note() -> None:
    client = MagicMock()
    syncing = ChatResult(
        raw_response={"results": [], "error": {"statusCode": 503, "reason": "METADATA_SYNC_IN_PROGRESS"}}
    )
    client.ask.side_effect = [_chat(*_HIT), syncing]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="power")
    message = str(exc_info.value)
    assert "1 ungraded" in message
    assert "unstable" not in message
    assert "Search errors: search returned an error instead of results: METADATA_SYNC_IN_PROGRESS." in message
    assert "Returned" not in message


def test_the_failure_detail_is_the_failing_run_s() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat("metric/net_sales"), _chat("metric/cogs")]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="power")
    assert exc_info.value.detail["expected_found"] is False


def test_the_request_errors_note_ends_with_a_period() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat("metric/cogs"), _http_error(503)]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="any")
    assert "503. Failed checks:" in str(exc_info.value)


def test_the_failure_detail_keeps_the_request_errors() -> None:
    client = MagicMock()
    client.ask.side_effect = [_chat("metric/cogs"), _http_error(503)]
    with pytest.raises(SemanticSearchAssertionError) as exc_info:
        _evaluate(client, k=2, gate="any")
    detail = exc_info.value.detail
    assert detail["expected_found"] is False
    assert len(detail["request_errors"]) == 1
