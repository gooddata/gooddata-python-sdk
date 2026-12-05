# (C) 2026 GoodData Corporation
"""gooddata-a2a-client: put GoodData's AI agent into your own orchestrator over A2A.

The client signs in nobody. Your orchestrator has already logged its user in; this package
turns that user into a GoodData credential on every call, runs one A2A turn, and returns a
typed answer with its charts and rows.
"""

from gooddata_a2a_client._version import __version__
from gooddata_a2a_client.errors import (
    A2ANotEnabled,
    AgentNotFound,
    AuthError,
    AuthRejected,
    GoodDataAgentError,
    IdentityMissing,
    ProtocolError,
    StreamClosed,
    TransientError,
    TurnFailed,
    TurnTimeout,
    UserNotFound,
)

__all__ = [
    "A2ANotEnabled",
    "AgentNotFound",
    "AuthError",
    "AuthRejected",
    "GoodDataAgentError",
    "IdentityMissing",
    "ProtocolError",
    "StreamClosed",
    "TransientError",
    "TurnFailed",
    "TurnTimeout",
    "UserNotFound",
    "__version__",
]
