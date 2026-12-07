# (C) 2026 GoodData Corporation
"""gooddata-a2a-client: put GoodData's AI agent into your own orchestrator over A2A.

The client signs in nobody. Your orchestrator has already logged its user in; this package
turns that user into a GoodData credential on every call, runs one A2A turn, and returns a
typed answer with its charts and rows.
"""

import importlib
from typing import TYPE_CHECKING

from gooddata_a2a_client import _a2a_sdk as _a2a_sdk  # first: loads the A2A SDK quietly
from gooddata_a2a_client._extras import requires_extra
from gooddata_a2a_client._version import __version__
from gooddata_a2a_client.agent import GoodDataAgent
from gooddata_a2a_client.answer import (
    Answer,
    Chart,
    ClarifyingQuestion,
    Column,
    ErrorInfo,
    FoundObject,
    Provenance,
    ReaderResult,
    State,
    Suggestion,
    UnhandledArtifact,
    WriteIntent,
)
from gooddata_a2a_client.config import AgentConfig, Deadlines
from gooddata_a2a_client.discovery import WorkspaceDirectory
from gooddata_a2a_client.errors import (
    A2ANotEnabled,
    AgentNotFound,
    AuthError,
    AuthRejected,
    ClarificationLimit,
    ConfigError,
    GoodDataAgentError,
    GuardrailBlocked,
    IdentityArgumentRejected,
    IdentityMissing,
    ProtocolError,
    StreamClosed,
    ToolArgumentError,
    TransientError,
    TurnFailed,
    TurnTimeout,
    UserNotFound,
    WriteRefused,
)
from gooddata_a2a_client.federation import FederatedAgent, FederatedAnswer, WorkspaceRef, WorkspaceSet
from gooddata_a2a_client.identity import (
    AuthProvider,
    BearerPassthrough,
    Credential,
    EmailUserResolver,
    IdentityContext,
    MappingUserResolver,
    PerUserJwt,
    ProfileLookup,
    StaticToken,
    UserResolver,
)
from gooddata_a2a_client.observability import Instrumentation, OtelInstrumentation
from gooddata_a2a_client.policies import ClarificationPolicy, Hooks, WritePolicy, detect_write_intent
from gooddata_a2a_client.readers import Reader
from gooddata_a2a_client.render import (
    AdaptiveCard,
    SlackMessage,
    VegaLiteSpec,
    to_adaptive_card,
    to_markdown,
    to_slack_blocks,
    to_slack_mrkdwn,
    to_vega_lite,
)
from gooddata_a2a_client.store import ConversationState, ConversationStore, InMemoryStore, RedisStore
from gooddata_a2a_client.surfaces import BackgroundTurns, Heartbeat, ProgressThrottle
from gooddata_a2a_client.sync import FederatedAgentSync, GoodDataAgentSync, WorkspaceDirectorySync
from gooddata_a2a_client.turn import ArtifactUpdate, Final, Progress, StateChange, TurnEvent

if TYPE_CHECKING:
    # The alias re-exports it for type checkers. It stays out of `__all__`, so `import *` works
    # without the `sql` extra.
    from gooddata_a2a_client.store.sql import SqlStore as SqlStore

__all__ = [
    "A2ANotEnabled",
    "AdaptiveCard",
    "AgentConfig",
    "AgentNotFound",
    "Answer",
    "ArtifactUpdate",
    "AuthError",
    "AuthProvider",
    "AuthRejected",
    "BackgroundTurns",
    "BearerPassthrough",
    "Chart",
    "ClarificationLimit",
    "ClarificationPolicy",
    "ClarifyingQuestion",
    "Column",
    "ConfigError",
    "ConversationState",
    "ConversationStore",
    "Credential",
    "Deadlines",
    "EmailUserResolver",
    "ErrorInfo",
    "FederatedAgent",
    "FederatedAgentSync",
    "FederatedAnswer",
    "Final",
    "FoundObject",
    "GoodDataAgent",
    "GoodDataAgentError",
    "GoodDataAgentSync",
    "GuardrailBlocked",
    "Heartbeat",
    "Hooks",
    "IdentityArgumentRejected",
    "IdentityContext",
    "IdentityMissing",
    "InMemoryStore",
    "Instrumentation",
    "MappingUserResolver",
    "OtelInstrumentation",
    "PerUserJwt",
    "ProfileLookup",
    "Progress",
    "ProgressThrottle",
    "ProtocolError",
    "Provenance",
    "Reader",
    "ReaderResult",
    "RedisStore",
    "SlackMessage",
    "State",
    "StateChange",
    "StaticToken",
    "StreamClosed",
    "Suggestion",
    "ToolArgumentError",
    "TransientError",
    "TurnEvent",
    "TurnFailed",
    "TurnTimeout",
    "UnhandledArtifact",
    "UserNotFound",
    "UserResolver",
    "VegaLiteSpec",
    "WorkspaceDirectory",
    "WorkspaceDirectorySync",
    "WorkspaceRef",
    "WorkspaceSet",
    "WriteIntent",
    "WritePolicy",
    "WriteRefused",
    "__version__",
    "to_adaptive_card",
    "to_markdown",
    "to_slack_blocks",
    "to_slack_mrkdwn",
    "detect_write_intent",
    "to_vega_lite",
]


def __getattr__(name: str) -> object:
    """Import `SqlStore` when it is first asked for, so the package imports without the `sql` extra.

    Raises:
        ConfigError: The `sql` extra is not installed.
        AttributeError: Anything else.
    """
    if name == "SqlStore":
        with requires_extra("sql", what="SqlStore"):
            return importlib.import_module("gooddata_a2a_client.store.sql").SqlStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
