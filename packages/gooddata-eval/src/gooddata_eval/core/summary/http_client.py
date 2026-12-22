# (C) 2026 GoodData Corporation
"""HTTP client for the dedicated dashboard-summary endpoint.

Unlike the conversational chat skill, this endpoint executes the AFM for each
visualization server-side and returns a plain synchronous JSON summary — no SSE
stream and no client-side ``result_id`` wrangling. The response is adapted into
a ``ChatResult`` (summary text -> ``text_response``) so the existing
LLM-as-judge evaluators can score it unchanged; the whole response body is kept
on ``raw_response`` so the evaluator can read ``noData`` and ``contextOmitted``.

Endpoint (gen-ai service):
    POST /api/v1/ai/workspaces/{workspace_id}/summary

An unset optional field is omitted rather than sent as ``null``; an empty list is
sent, since ``filterContext: []`` (no dashboard filters) differs from no
``filterContext`` (the saved filters).

If the route is ever renamed (e.g. to ``/summarize``), change ``_PATH`` only.
"""

import time
from typing import Any

import httpx

from gooddata_eval.core._retry import is_retryable_request_error, retry_transient
from gooddata_eval.core.models import ChatResult, DatasetItem, SummaryInput
from gooddata_eval.core.timing import note_trace_latency

_PATH = "/api/v1/ai/workspaces/{workspace_id}/summary"

# The model wrote no text: the answer a user would get, so it is graded as a failed summary.
SUMMARY_FAILURE_CODES = frozenset({"EMPTY_ANSWER"})
# A 504 is the gateway giving up on the first byte (the dashboard route of gen-ai has no deadline of
# its own). Asking again would wait that long once more per attempt.
_GATEWAY_TIMEOUT = 504
# A 429 with this code is a used-up AI query quota, counted over hours: the backoff cannot clear it.
# It stays out of SUMMARY_FAILURE_CODES, so the run is left ungraded rather than failed.
_QUOTA_EXHAUSTED = "LIMIT_EXCEEDED"


def _error_code(exc: Exception) -> str | None:
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    try:
        body = exc.response.json()
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def summary_failure_code(exc: Exception) -> str | None:
    """The gen-ai code of a summary that failed, or None for any other error."""
    code = _error_code(exc)
    return code if code in SUMMARY_FAILURE_CODES else None


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == _GATEWAY_TIMEOUT:
        return False
    code = _error_code(exc)
    return is_retryable_request_error(exc) and code not in SUMMARY_FAILURE_CODES and code != _QUOTA_EXHAUSTED


def _request_body(si: SummaryInput) -> dict[str, Any]:
    optional: dict[str, Any] = {
        "visualizations": si.visualizations,
        "excludeVisualizations": si.exclude_visualizations,
        "filterContext": si.filter_context,
        "tabId": si.tab_id,
        "formatHint": si.format_hint,
        "agentId": si.agent_id,
    }
    return {"dashboardId": si.dashboard_id, **{key: value for key, value in optional.items() if value is not None}}


class SummaryClient:
    """Single-shot client for the dashboard-summary endpoint."""

    def __init__(self, host: str, token: str, workspace_id: str, *, timeout: float = 300.0):
        self._url = f"{host.rstrip('/')}{_PATH.format(workspace_id=workspace_id)}"
        self._auth = {"Authorization": f"Bearer {token}"}
        self._client = httpx.Client(timeout=timeout)

    def ask(self, item: DatasetItem) -> ChatResult:
        """Request a summary for one dataset item and adapt it to a ChatResult.

        Raises:
            ValueError: The item carries no `summary_input`.
            httpx.HTTPStatusError: The endpoint answered non-2xx; the message carries the
                status code and the response body. Transient statuses and connection
                failures are retried first, with the chat client's backoff and budget; a 504,
                `EMPTY_ANSWER` and `LIMIT_EXCEEDED` are not.
        """
        si = item.summary_input
        if si is None:
            raise ValueError(f"dashboard_summary item '{item.id}' is missing required 'summary_input'.")
        body = _request_body(si)

        attempt_started = [0.0]

        def _post() -> httpx.Response:
            attempt_started[0] = time.monotonic()
            resp = self._client.post(self._url, json=body, headers={**self._auth, "Content-Type": "application/json"})
            if not resp.is_success:
                raise httpx.HTTPStatusError(
                    f"Summary request failed with {resp.status_code} for {self._url}: {resp.text}",
                    request=resp.request,
                    response=resp,
                )
            return resp

        data = retry_transient(_post, is_retryable=_is_retryable).json()
        elapsed = time.monotonic() - attempt_started[0]
        result = ChatResult(text_response=data.get("summary") or "", raw_response=data)
        # The answered attempt is this item's one trace, timed like a chat turn (failed attempts and
        # backoff left out) so the single-shot latency covers dashboard_summary on the same footing.
        result.turn_wall_clock_sec = elapsed
        note_trace_latency(elapsed)
        return result

    def close(self) -> None:
        self._client.close()
