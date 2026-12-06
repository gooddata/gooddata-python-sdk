# (C) 2026 GoodData Corporation
"""Headers every request carries, so GoodData can tell which client sent it and match a turn."""

from __future__ import annotations

import secrets
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from gooddata_a2a_client._version import __version__

_PARENT_TRACE: ContextVar[str | None] = ContextVar("gooddata_a2a_parent_trace", default=None)

CLIENT_AGENT = f"gooddata-a2a-client/{__version__}"
"""This package's own part of the `User-Agent`; `setup jwk` hands it to `GoodDataSdk.create()`."""

# The same shape as the traffic of the SDK and its siblings, such as gooddata-pandas: the SDK
# first, then the package. The packages of this repository share one version.
USER_AGENT = f"gooddata-python-sdk/{__version__} {CLIENT_AGENT}"


def headers(authorization: str | None = None, *, accept: str | None = None) -> dict[str, str]:
    """Return the headers of one request: the client's `User-Agent`, and the credential if given.

    Args:
        authorization: The `Authorization` header value.
        accept: The `Accept` header value.

    Returns:
        The headers.
    """
    out = {"User-Agent": USER_AGENT}
    if authorization is not None:
        out["Authorization"] = authorization
    if accept is not None:
        out["Accept"] = accept
    return out


@contextmanager
def shared_trace(trace_id: str | None = None) -> Generator[str]:
    """Make every turn started inside the block, and in tasks it spawns, use one trace id.

    A federated question is one trace: each workspace's turn joins it with a span id of its own.

    Args:
        trace_id: The trace id to use; the enclosing shared trace's, or a new one, when None.

    Yields:
        The trace id.
    """
    previous = _PARENT_TRACE.get()
    trace_id = trace_id or previous or secrets.token_hex(16)
    _PARENT_TRACE.set(trace_id)
    try:
        yield trace_id
    finally:
        # Restored by value, not by token: a generator holding the block may be closed from
        # another context, where resetting a token would fail.
        _PARENT_TRACE.set(previous)


def new_trace(context: tuple[str, str] | None = None) -> tuple[str, str]:
    """Return the trace id of one turn and the `traceparent` header that sends it.

    GoodData's tracing can attach its spans to the trace, and the id in the client's log and in
    `Provenance.trace_id` then names the same turn on both sides.

    Args:
        context: The trace id and span id of the span the turn runs in, from OpenTelemetry. When
            None, the turn joins the enclosing `shared_trace()`, or starts a trace of its own.

    Returns:
        The 32-hex-digit trace id and the `traceparent` header value.
    """
    if context is not None:
        trace_id, span_id = context
    else:
        trace_id = _PARENT_TRACE.get() or secrets.token_hex(16)
        span_id = secrets.token_hex(8)
    return trace_id, f"00-{trace_id}-{span_id}-01"
