# (C) 2026 GoodData Corporation
"""HTTP client for the catalog search endpoint.

Endpoint (afm-exec-api, served by gen-ai):
    POST /api/v1/actions/workspaces/{workspace_id}/ai/search

The body is the one the search boxes send: ``question``, ``objectTypes``, ``deepSearch`` and
``limit``; every other option keeps its server default (hidden objects excluded, no hybrid
search, the default relevance threshold). ``includeHidden`` is sent only for an item that asks
for hidden objects, which no search box does. The whole body is kept on ``raw_response``, with
``request_retries`` (the transient failures retried before it) added; ``text_response`` lists the
returned objects as ``type/id "title"``, so a visualization known by a generated id can be read.
``ChatResult.search_results`` stays empty: it holds the chat's search parts, a different shape.

While the workspace's metadata index is syncing, the endpoint answers 200 with no results and an
``error`` (``statusCode`` 503, ``reason`` ``METADATA_SYNC_IN_PROGRESS``). That answer is retried
like a 503 and raised as a `SearchBodyError` when it outlasts the retries, so an empty list from an
index that is not ready is never graded. Any other ``error`` in a 200 body (``METADATA_SYNC_REQUEST_ERROR``:
the sync itself failed) is raised at once with its status: waiting would not fix it. A 200 answer
that is not JSON, not an object or has no ``results`` list raises `SearchAnswerError`.
"""

from typing import Any

import httpx

from gooddata_eval.core._retry import is_retryable_request_error, retry_transient
from gooddata_eval.core.evaluators.semantic_search import NO_REF, result_ref
from gooddata_eval.core.models import ChatResult, DatasetItem, SemanticSearchInput

_PATH = "/api/v1/actions/workspaces/{workspace_id}/ai/search"


SYNC_IN_PROGRESS = "METADATA_SYNC_IN_PROGRESS"


class SearchBodyError(httpx.HTTPStatusError):
    """A 200 answer whose body carries an ``error``, raised with the status that error states."""

    def __init__(self, message: str, *, request: httpx.Request, response: httpx.Response, reason: str | None) -> None:
        super().__init__(message, request=request, response=response)
        self.reason = reason


class SearchAnswerError(ValueError):
    """A 200 answer that cannot be graded: not JSON, not a JSON object, or without a ``results`` list."""


def _body_error(data: Any) -> tuple[int, str | None] | None:
    """The status (503 when none is stated) and reason of an ``error`` in a 200 body, or None."""
    if not isinstance(data, dict) or not data.get("error"):
        return None
    error = data["error"]
    status = error.get("statusCode") if isinstance(error, dict) else None
    reason = error.get("reason") if isinstance(error, dict) else None
    return (
        status if isinstance(status, int) and not isinstance(status, bool) else 503,
        reason if isinstance(reason, str) else None,
    )


def is_retryable_search_error(exc: Exception) -> bool:
    """A retryable request error, except a body error other than a syncing index."""
    if isinstance(exc, SearchBodyError) and exc.reason != SYNC_IN_PROGRESS:
        return False
    return is_retryable_request_error(exc)


def listed(result: dict[str, Any]) -> str:
    """One result as ``type/id "title"``, or ``type/id`` when it has no title."""
    title = result.get("title")
    ref = result_ref(result) or NO_REF
    return f'{ref} "{title}"' if isinstance(title, str) and title else ref


class SemanticSearchClient:
    """Single-shot client for the catalog search endpoint."""

    def __init__(self, host: str, token: str, workspace_id: str, *, timeout: float = 60.0):
        self._base = host.rstrip("/")
        self._workspace_id = workspace_id
        self._auth = {"Authorization": f"Bearer {token}"}
        self._client = httpx.Client(timeout=timeout)

    def ask(self, item: DatasetItem) -> ChatResult:
        """Run the search an item describes and adapt the answer to a ChatResult.

        Raises:
            ValueError: The item carries no `semantic_search_input`.
            httpx.HTTPStatusError: As `request`, `SearchBodyError` included.
            SearchAnswerError: As `request`.
        """
        if item.semantic_search_input is None:
            raise ValueError(f"semantic_search item '{item.id}' is missing required 'semantic_search_input'.")
        return self.request(item.question, item.semantic_search_input)

    def request(self, question: str, search_input: SemanticSearchInput) -> ChatResult:
        """Run one search and adapt the answer to a ChatResult.

        Raises:
            httpx.HTTPStatusError: The endpoint answered non-2xx after the transient retries.
            SearchBodyError: A 200 answer carried an ``error``: at once, or for a syncing index
                after the transient retries.
            SearchAnswerError: The answer is not JSON, not a JSON object or has no ``results``
                list, which would otherwise read as a search that found nothing.
        """
        url = f"{self._base}{_PATH.format(workspace_id=self._workspace_id)}"
        body = {
            "question": question,
            "objectTypes": list(search_input.object_types),
            "deepSearch": search_input.deep_search,
            "limit": search_input.limit,
            **({"includeHidden": True} if search_input.include_hidden else {}),
        }
        attempts = 0

        def _post() -> dict[str, Any]:
            nonlocal attempts
            attempts += 1
            resp = self._client.post(url, json=body, headers={**self._auth, "Content-Type": "application/json"})
            if not resp.is_success:
                raise httpx.HTTPStatusError(
                    f"Search request failed with {resp.status_code} for {url}: {resp.text}",
                    request=resp.request,
                    response=resp,
                )
            try:
                data = resp.json()
            except ValueError as e:
                raise SearchAnswerError(f"Search answered 200 with a body that is not JSON for {url}") from e
            body_error = _body_error(data)
            if body_error is not None:
                status, reason = body_error
                raise SearchBodyError(
                    f"Search answered with an error ({status}) for {url}: {data['error']}",
                    request=resp.request,
                    response=httpx.Response(status, json=data, request=resp.request),
                    reason=reason,
                )
            if not isinstance(data, dict):
                raise SearchAnswerError(f"Search answered with {type(data).__name__}, not a JSON object, for {url}")
            return data

        data = retry_transient(_post, is_retryable=is_retryable_search_error)
        results = data.get("results")
        if not isinstance(results, list):
            raise SearchAnswerError(f"Search answered without a results list for {url}: {sorted(data)}")
        listed_results = [listed(r) for r in results if isinstance(r, dict)]
        return ChatResult(
            text_response=", ".join(listed_results), raw_response={**data, "request_retries": attempts - 1}
        )

    def close(self) -> None:
        self._client.close()
