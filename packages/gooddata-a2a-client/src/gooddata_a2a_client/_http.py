# (C) 2026 GoodData Corporation
"""Headers every request carries, so GoodData can tell which client sent it and match a turn."""

from __future__ import annotations

import secrets

from gooddata_a2a_client._version import __version__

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


def new_trace() -> tuple[str, str]:
    """Return a new W3C trace id and the `traceparent` header that starts a trace with it.

    One trace per turn: GoodData's tracing can attach its spans to it, and the id in the client's
    log and in `Provenance.trace_id` then names the same turn on both sides.

    Returns:
        The 32-hex-digit trace id and the `traceparent` header value.
    """
    trace_id = secrets.token_hex(16)
    return trace_id, f"00-{trace_id}-{secrets.token_hex(8)}-01"
