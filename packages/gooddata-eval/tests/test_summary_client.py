# (C) 2026 GoodData Corporation
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from gooddata_eval.core import _retry as retry_mod
from gooddata_eval.core.models import DatasetItem, SummaryInput
from gooddata_eval.core.summary.http_client import SummaryClient
from gooddata_eval.core.timing import TraceRecorder
from pydantic import ValidationError

from tests._summary_responses import summary_response


def _item() -> DatasetItem:
    return DatasetItem(
        id="s1",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="Summarize the dashboard",
        expected_output={},
        summary_input=SummaryInput(
            dashboard_id="dash1",
            visualizations=["v1", "v2"],
            format_hint="3 bullets",
        ),
    )


def test_summary_client_posts_request_and_maps_summary():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"summary": "Revenue grew QoQ.", "filterContext": []})

    client = SummaryClient(host="https://h", token="tok", workspace_id="ws")
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    recorder = TraceRecorder()
    result = client.ask(_item())
    traces = recorder.stop()

    assert result.text_response == "Revenue grew QoQ."
    # The summary request is this item's one trace, timed on the same footing as a chat turn.
    assert result.turn_wall_clock_sec is not None and result.turn_wall_clock_sec >= 0
    assert traces == [result.turn_wall_clock_sec]
    assert captured["url"] == "https://h/api/v1/ai/workspaces/ws/summary"
    assert captured["auth"] == "Bearer tok"
    assert captured["body"] == {
        "dashboardId": "dash1",
        "visualizations": ["v1", "v2"],
        "formatHint": "3 bullets",
    }


def test_summary_client_omits_unset_optional_fields():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"summary": "ok"})

    client = SummaryClient(host="https://h", token="tok", workspace_id="ws")
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    item = DatasetItem(
        id="s2",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="q",
        expected_output={},
        summary_input=SummaryInput(dashboard_id="only-dashboard"),
    )
    client.ask(item)
    assert captured["body"] == {"dashboardId": "only-dashboard"}


def test_summary_client_raises_without_summary_input():
    client = SummaryClient(host="https://h", token="tok", workspace_id="ws")
    item = DatasetItem(id="s3", dataset_name="d", test_kind="dashboard_summary", question="q", expected_output={})
    with pytest.raises(ValueError, match="summary_input"):
        client.ask(item)


def test_summary_client_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "dashboard not found"})

    client = SummaryClient(host="https://h", token="tok", workspace_id="ws")
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError):
        client.ask(_item())


def _item_with(**summary_input: Any) -> DatasetItem:
    return DatasetItem(
        id="s4",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="q",
        expected_output={},
        summary_input=SummaryInput.model_validate({"dashboard_id": "dash1", **summary_input}),
    )


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> SummaryClient:
    client = SummaryClient(host="https://h", token="tok", workspace_id="ws")
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    return client


def test_summary_client_sends_agent_and_excluded_visualizations_and_keeps_the_response() -> None:
    recorded = summary_response("with_agent")
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=recorded)

    result = _client(handler).ask(
        _item_with(
            agent_id="qa_agent",
            exclude_visualizations=["v2"],
            tab_id="tab_1",
            filter_context=[{"dateFilter": {"type": "relative", "granularity": "GDC.time.year", "from": -1, "to": -1}}],
        )
    )

    assert captured["body"] == {
        "dashboardId": "dash1",
        "excludeVisualizations": ["v2"],
        "filterContext": [{"dateFilter": {"type": "relative", "granularity": "GDC.time.year", "from": -1, "to": -1}}],
        "tabId": "tab_1",
        "agentId": "qa_agent",
    }
    assert result.text_response == recorded["summary"]
    assert result.raw_response == recorded


def test_summary_client_sends_an_empty_filter_context() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=summary_response("with_agent"))

    _client(handler).ask(_item_with(filter_context=[], exclude_visualizations=[]))

    # [] asks for no dashboard filters; a missing filterContext would apply the saved ones.
    assert captured["body"] == {"dashboardId": "dash1", "filterContext": [], "excludeVisualizations": []}


@pytest.mark.parametrize(
    "first",
    [
        httpx.ConnectError("refused"),
        httpx.Response(502, json={"detail": "Visualizations failed to execute.", "code": "VISUALIZATIONS_FAILED"}),
        httpx.Response(502, json={"detail": "Bad gateway.", "code": []}),
    ],
)
def test_summary_client_retries_a_connection_failure_and_a_failed_execution(
    first: httpx.Response | Exception, sleeps: list[float]
) -> None:
    responses = iter([first, httpx.Response(200, json=summary_response("with_agent"))])

    def handler(request: httpx.Request) -> httpx.Response:
        nxt = next(responses)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    result = _client(handler).ask(_item())

    assert result.raw_response == summary_response("with_agent")
    assert sleeps == [5.0]


def test_summary_input_rejects_an_unknown_key() -> None:
    with pytest.raises(ValidationError, match="agentId"):
        SummaryInput.model_validate({"dashboard_id": "dash1", "agentId": "qa_agent"})


def test_summary_input_rejects_a_blank_agent() -> None:
    with pytest.raises(ValidationError, match="agent_id"):
        SummaryInput.model_validate({"dashboard_id": "dash1", "agent_id": ""})


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_summary_client_retries_a_transient_status(status: int, sleeps: list[float]) -> None:
    responses = iter([httpx.Response(status, text="busy"), httpx.Response(200, json=summary_response("no_data"))])
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return next(responses)

    result = _client(handler).ask(_item())

    assert result.raw_response is not None and result.raw_response["noData"] is True
    assert len(calls) == 2
    assert sleeps == [5.0]


def test_summary_client_times_only_the_answered_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(retry_mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(retry_mod.time, "monotonic", lambda: clock[0])
    responses = iter([httpx.Response(503, text="busy"), httpx.Response(200, json=summary_response("no_data"))])

    def handler(request: httpx.Request) -> httpx.Response:
        clock[0] += 2.0
        return next(responses)

    result = _client(handler).ask(_item())

    assert clock[0] > 105.0
    assert result.turn_wall_clock_sec == 2.0


@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (502, {"detail": "The LLM returned no text.", "code": "EMPTY_ANSWER"}, "EMPTY_ANSWER"),
        (504, "upstream request timeout", "504"),
        (
            429,
            {
                "detail": "You have reached the limit of 30 interactions per 24 hours. Please try again later.",
                "code": "LIMIT_EXCEEDED",
            },
            "LIMIT_EXCEEDED",
        ),
    ],
)
def test_summary_client_does_not_retry_an_answer_that_retrying_cannot_change(
    status: int, body: dict | str, match: str, sleeps: list[float]
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    with pytest.raises(httpx.HTTPStatusError, match=match):
        _client(handler).ask(_item())

    assert len(calls) == 1
    assert sleeps == []


def test_summary_client_does_not_retry_an_unknown_agent(sleeps: list[float]) -> None:
    calls: list[int] = []
    body = {"detail": "Agent 'qa_agent' does not exist or is not available to the user.", "code": "AGENT_NOT_FOUND"}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, json=body)

    with pytest.raises(httpx.HTTPStatusError, match="404.*AGENT_NOT_FOUND"):
        _client(handler).ask(_item_with(agent_id="qa_agent"))

    assert len(calls) == 1
    assert sleeps == []
