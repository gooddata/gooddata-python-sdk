# (C) 2026 GoodData Corporation
import json
from collections.abc import Callable

import httpx
import pytest
from gooddata_eval.core import _retry as retry_mod
from gooddata_eval.core.models import DatasetItem, SemanticSearchInput
from gooddata_eval.core.semantic_search.http_client import SearchAnswerError, SemanticSearchClient

_URL = "https://h/api/v1/actions/workspaces/ws/ai/search"
_SYNCING = {
    "results": [],
    "relationships": [],
    "reasoning": "",
    "error": {"statusCode": 503, "reason": "METADATA_SYNC_IN_PROGRESS"},
}


def _item(search_input: SemanticSearchInput | None) -> DatasetItem:
    return DatasetItem(
        id="s1",
        dataset_name="d",
        test_kind="semantic_search",
        question="revenue",
        expected_output={"max_results": 0},
        semantic_search_input=search_input,
    )


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> SemanticSearchClient:
    client = SemanticSearchClient(host="https://h/", token="tok", workspace_id="ws")
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry_mod.time, "sleep", lambda _s: None)


def test_sends_the_request_a_catalog_sends_and_keeps_the_results() -> None:
    captured: list = []
    results = [{"id": "net_sales", "type": "metric", "title": "Net Sales", "score": 0.81}]
    body = {"results": results, "relationships": [], "reasoning": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {"url": str(request.url), "body": json.loads(request.content), "auth": request.headers["authorization"]}
        )
        return httpx.Response(200, json=body)

    search_input = SemanticSearchInput(object_types=["metric", "fact"], deep_search=True, limit=5)
    result = _client(handler).ask(_item(search_input))

    assert captured == [
        {
            "url": _URL,
            "body": {"question": "revenue", "objectTypes": ["metric", "fact"], "deepSearch": True, "limit": 5},
            "auth": "Bearer tok",
        }
    ]
    assert result.search_results == []
    assert result.raw_response == {**body, "request_retries": 0}
    assert result.text_response == 'metric/net_sales "Net Sales"'


def test_retries_while_the_index_is_syncing_then_reads_the_results() -> None:
    calls: list[int] = []
    ready = {"results": [], "relationships": [], "reasoning": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=_SYNCING if len(calls) < 3 else ready)

    result = _client(handler).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))

    assert len(calls) == 3
    assert result.raw_response == {**ready, "request_retries": 2}


def test_an_index_that_never_finishes_syncing_raises_a_transient_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_MAX_RETRIES", "1")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_SYNCING)

    with pytest.raises(httpx.HTTPStatusError) as raised:
        _client(handler).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))
    assert raised.value.response.status_code == 503
    assert retry_mod.is_transient(raised.value)


def test_a_client_error_is_raised_at_once() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(400, json={"detail": "bad"})

    with pytest.raises(httpx.HTTPStatusError, match="400"):
        _client(handler).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))
    assert len(calls) == 1


def test_an_item_without_its_input_is_refused_before_any_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    with pytest.raises(ValueError, match="semantic_search_input"):
        _client(handler).ask(_item(None))


def test_an_error_with_a_client_status_in_the_body_is_raised_at_once() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"results": [], "error": {"statusCode": 400, "reason": "BAD"}})

    with pytest.raises(httpx.HTTPStatusError) as raised:
        _client(handler).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))
    assert raised.value.response.status_code == 400
    assert len(calls) == 1


def test_a_syncing_index_without_a_numeric_status_is_retried_as_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_MAX_RETRIES", "1")
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"results": [], "error": {"reason": "METADATA_SYNC_IN_PROGRESS"}})

    with pytest.raises(httpx.HTTPStatusError) as raised:
        _client(handler).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))
    assert raised.value.response.status_code == 503
    assert len(calls) == 2


@pytest.mark.parametrize("body", [{"objects": []}, {"results": None}, {"results": {"id": "x"}}])
def test_an_answer_without_a_results_list_is_never_read_as_no_results(body: dict) -> None:
    with pytest.raises(ValueError, match="results"):
        _client(lambda request: httpx.Response(200, json=body)).ask(
            _item(SemanticSearchInput(object_types=["metric"], deep_search=False))
        )


@pytest.mark.parametrize(("include_hidden", "sent"), [(False, None), (True, True)])
def test_include_hidden_is_sent_only_when_the_item_asks_for_it(include_hidden: bool, sent: bool | None) -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"results": []})

    search_input = SemanticSearchInput(object_types=["visualization"], deep_search=True, include_hidden=include_hidden)
    _client(handler).ask(_item(search_input))
    assert bodies[0].get("includeHidden") == sent
    assert ("includeHidden" in bodies[0]) is include_hidden


def test_a_result_without_a_title_is_listed_by_its_ref_alone() -> None:
    body = {"results": [{"id": "a", "type": "metric"}, {"id": "b", "type": "metric", "title": "B"}]}
    result = _client(lambda request: httpx.Response(200, json=body)).ask(
        _item(SemanticSearchInput(object_types=["metric"], deep_search=False))
    )
    assert result.text_response == 'metric/a, metric/b "B"'


def test_a_result_without_a_type_or_id_is_listed_as_such() -> None:
    body = {"results": [{"id": "a", "title": "A"}, {"type": "metric", "title": "B"}, {"type": "metric", "id": "c"}]}
    result = _client(lambda request: httpx.Response(200, json=body)).ask(
        _item(SemanticSearchInput(object_types=["metric"], deep_search=False))
    )
    assert result.text_response == ('(result without a type or id) "A", (result without a type or id) "B", metric/c')


def test_an_answer_that_is_not_a_json_object_is_refused() -> None:
    with pytest.raises(ValueError, match="not a JSON object"):
        _client(lambda request: httpx.Response(200, json=[{"type": "metric", "id": "a"}])).ask(
            _item(SemanticSearchInput(object_types=["metric"], deep_search=False))
        )


@pytest.mark.parametrize("reason", ["METADATA_SYNC_REQUEST_ERROR", None])
def test_a_body_error_other_than_a_syncing_index_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, reason: str | None
) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_MAX_RETRIES", "3")
    calls: list[int] = []
    error = {"statusCode": 503, **({"reason": reason} if reason else {})}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"results": [], "error": error})

    with pytest.raises(httpx.HTTPStatusError) as raised:
        _client(handler).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))
    assert raised.value.response.status_code == 503
    assert retry_mod.is_transient(raised.value)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, text="<html>gateway</html>"), "not JSON"),
        (httpx.Response(200, json=[]), "not a JSON object"),
        (httpx.Response(200, json={"objects": []}), "without a results list"),
    ],
)
def test_an_answer_that_cannot_be_graded_raises_a_search_answer_error(response: httpx.Response, message: str) -> None:
    with pytest.raises(SearchAnswerError, match=message):
        _client(lambda request: response).ask(_item(SemanticSearchInput(object_types=["metric"], deep_search=False)))
