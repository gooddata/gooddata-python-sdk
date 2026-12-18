# (C) 2026 GoodData Corporation
"""Send one question over A2A with a2a-sdk and stream the events back in the canonical shape."""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx
from a2a.client import Client, ClientCallContext, ClientConfig, ClientFactory
from a2a.client.errors import A2AClientTimeoutError
from a2a.types import Message, Part, Role, SendMessageRequest
from a2a.utils.errors import A2AError, InternalError

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client._wire import WireEvent, from_stream_response
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.discovery import ResolvedAgent
from gooddata_a2a_client.errors import (
    A2ANotEnabled,
    AgentNotFound,
    AuthRejected,
    GoodDataAgentError,
    ProtocolError,
    TransientError,
    TurnTimeout,
)
from gooddata_a2a_client.identity import Credential

_logger = get_logger(__name__)

OnRetry = Callable[[int, GoodDataAgentError], None]

_DETAIL_CHARS = 300


class A2ATransport:
    """Runs A2A turns on one shared HTTP pool, with the credential sent per request.

    One a2a-sdk client is kept per endpoint and protocol version. The credential never touches the
    shared HTTP client: it travels in each request's own headers, so concurrent turns for different
    users cannot mix.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        """Create the transport.

        Args:
            http: The client's shared HTTP pool.
            retry: When a failed turn is sent again; the default policy when None.
            sleep: Awaitable sleep, injectable for tests.
            jitter: Random numbers in [0, 1) for retry jitter, injectable for tests.
        """
        self._factory = ClientFactory(ClientConfig(httpx_client=http, streaming=True))
        self._clients: dict[tuple[str, str], Client] = {}
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self._jitter = jitter

    async def stream(
        self,
        agent: ResolvedAgent,
        *,
        question: str,
        credential: Credential,
        context_id: str | None = None,
        on_retry: OnRetry | None = None,
        traceparent: str | None = None,
    ) -> AsyncIterator[WireEvent]:
        """Send `question` and yield the stream's events.

        Args:
            agent: The agent from `Discovery.resolve()`.
            question: The end user's question.
            credential: The credential this request runs with.
            context_id: GoodData's conversation id from an earlier turn; None starts a conversation.
            on_retry: Called with the retry number and the error before each retry.
            traceparent: The W3C `traceparent` header of the turn; retries send the same one.

        Yields:
            The events in the canonical shape.

        Raises:
            AuthRejected: GoodData refused the credential.
            A2ANotEnabled: A2A is switched off for the workspace.
            AgentNotFound: The agent does not exist for this user.
            TransientError: GoodData was unreachable or busy after the retries, or failed internally.
            TurnTimeout: No bytes arrived within the HTTP client's read timeout.
            ProtocolError: GoodData answered with something this client cannot read.
        """
        client = self._client(agent)
        message = Message(role=Role.ROLE_USER, message_id=uuid.uuid4().hex, parts=[Part(text=question)])
        if context_id:
            message.context_id = context_id
        request = SendMessageRequest(message=message)
        attempt = 0
        while True:
            parameters = request_headers(credential.authorization())
            if traceparent is not None:
                parameters["traceparent"] = traceparent
            # No call-context timeout: the SDK would pass it to httpx as one number that also replaces
            # the connect timeout. The HTTP client's timeouts apply, and TurnRunner keeps the deadlines.
            context = ClientCallContext(service_parameters=parameters)
            started = False
            try:
                async for response in client.send_message(request, context=context):
                    started = True
                    yield from_stream_response(response)
                return
            except A2AError as error:
                mapped = map_a2a_error(error)
                if started or not self._retryable(error, attempt):
                    raise mapped from error
                attempt += 1
                delay = self._retry.delay(attempt, retry_after_s=_retry_after(error), jitter=self._jitter())
                # Not `mapped.detail`: it holds GoodData's response, which can quote the question.
                _logger.info("Retrying the turn in %.1f s (retry %d) after %s", delay, attempt, type(mapped).__name__)
                if on_retry is not None:
                    on_retry(attempt, mapped)
                await self._sleep(delay)

    def _client(self, agent: ResolvedAgent) -> Client:
        key = (agent.endpoint, agent.protocol_version)
        client = self._clients.get(key)
        if client is None:
            client = self._factory.create(agent.card)
            self._clients[key] = client
        return client

    def _retryable(self, error: A2AError, attempt: int) -> bool:
        if not self._retry.enabled or attempt >= self._retry.max_retries:
            return False
        cause = error.__cause__
        if isinstance(cause, httpx.HTTPStatusError):
            return cause.response.status_code in self._retry.retry_statuses
        # A refused connection never reached GoodData; a read timeout may have, so it is not retried.
        return isinstance(cause, httpx.ConnectError | httpx.ConnectTimeout)


def map_a2a_error(error: A2AError) -> GoodDataAgentError:
    """Translate an a2a-sdk exception into this package's errors.

    Args:
        error: What a2a-sdk raised: an HTTP or network failure, a timeout, or a JSON-RPC error.

    Returns:
        The matching typed error, with a user message and a redacted detail.
    """
    cause = error.__cause__
    if isinstance(error, A2AClientTimeoutError):
        return TurnTimeout(detail="No data from GoodData within the read timeout.")
    if isinstance(cause, httpx.HTTPStatusError):
        return _from_status(cause.response)
    if isinstance(cause, httpx.TransportError):
        return TransientError(detail=f"Network error talking to GoodData: {type(cause).__name__}")
    message = getattr(error, "message", None) or str(error)
    if len(message) > _DETAIL_CHARS:
        message = message[:_DETAIL_CHARS] + "..."
    detail = f"GoodData answered with an A2A error ({type(error).__name__}): {message}"
    if isinstance(error, InternalError):
        # A failure inside GoodData (seen live: a database deadlock), not a message this client
        # misread. It is not retried, because GoodData may already have acted on the question.
        return TransientError(detail=detail)
    return ProtocolError(detail=detail)


def _from_status(response: httpx.Response) -> GoodDataAgentError:
    status = response.status_code
    detail = f"A2A request returned HTTP {status}."
    if status in (401, 403):
        return AuthRejected(detail=detail)
    if status == 404:
        return AgentNotFound(detail=detail)
    if status == 400 and "feature flag" in _body(response).lower():
        return A2ANotEnabled(detail=f"{detail} The A2A feature flag is not enabled.")
    if status == 429 or status >= 500:
        return TransientError(detail=detail)
    return ProtocolError(detail=f"{detail} {_body(response)[:_DETAIL_CHARS]}".strip())


def _body(response: httpx.Response) -> str:
    try:
        return response.text
    except httpx.ResponseNotRead:
        return ""


def _retry_after(error: A2AError) -> float | None:
    cause = error.__cause__
    if not isinstance(cause, httpx.HTTPStatusError):
        return None
    value = cause.response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None
