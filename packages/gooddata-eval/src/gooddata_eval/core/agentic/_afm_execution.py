# (C) 2026 GoodData Corporation. All rights reserved.
"""Run an AFM execution and read its result, with the retry the platform clients share."""

from __future__ import annotations

from typing import Any

import httpx

from gooddata_eval.core._retry import is_retryable_request_error, retry_transient
from gooddata_eval.core.models import WidgetExecution


def execute_widget(client: httpx.Client, workspace_id: str, execution: WidgetExecution) -> str:
    """Run one execution and return the id of the result it produced; a 429/5xx is retried.

    Raises:
        httpx.HTTPError: The request failed, or the platform rejected it.
        ValueError: The response carried no result id.
    """
    return execute_with_response(client, workspace_id, execution)["links"]["executionResult"]


def execute_with_response(client: httpx.Client, workspace_id: str, execution: WidgetExecution) -> dict[str, Any]:
    """Run one execution and return its ``executionResponse`` (headers and the result link); a 429/5xx is retried.

    Raises:
        httpx.HTTPError: The request failed, or the platform rejected it.
        ValueError: The response carried no result id.
    """
    body: dict[str, Any] = {"execution": execution.afm, "resultSpec": execution.result_spec}

    def _post() -> httpx.Response:
        resp = client.post(f"/api/v1/actions/workspaces/{workspace_id}/execution/afm/execute", json=body)
        resp.raise_for_status()
        return resp

    payload = retry_transient(_post, is_retryable=is_retryable_request_error).json()
    response = payload.get("executionResponse") if isinstance(payload, dict) else None
    links = response.get("links") if isinstance(response, dict) else None
    result_id = links.get("executionResult") if isinstance(links, dict) else None
    if not isinstance(response, dict) or not isinstance(result_id, str) or not result_id:
        raise ValueError(f"execute returned no result id: {str(payload)[:200]}")
    return response


def fetch_result(
    client: httpx.Client, workspace_id: str, result_id: str, params: dict[str, str] | None = None
) -> dict[str, Any] | None:
    """The result body, or None when it holds no ``data`` (still computing); a 429/5xx is retried.

    ``params`` pages the result (``offset`` and ``limit``, one number per dimension).

    Raises:
        httpx.HTTPError: The request failed, or the platform rejected it.
        ValueError: The body is not JSON.
    """
    url = f"/api/v1/actions/workspaces/{workspace_id}/execution/afm/execute/result/{result_id}"

    def _get() -> httpx.Response:
        resp = client.get(url, params=params)
        resp.raise_for_status()
        return resp

    body = retry_transient(_get, is_retryable=is_retryable_request_error).json()
    # A body without `data` (e.g. still computing) is unreadable, unlike an empty `data` list.
    return body if isinstance(body, dict) and "data" in body else None
