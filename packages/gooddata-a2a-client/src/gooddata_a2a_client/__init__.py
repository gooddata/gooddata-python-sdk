# (C) 2026 GoodData Corporation
"""gooddata-a2a-client: put GoodData's AI agent into your own orchestrator over A2A.

The client signs in nobody. Your orchestrator has already logged its user in; this package
turns that user into a GoodData credential on every call, runs one A2A turn, and returns a
typed answer with its charts and rows.
"""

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
)
from gooddata_a2a_client.config import AgentConfig, Deadlines, normalize_host
from gooddata_a2a_client.enrich import TitleResolver
from gooddata_a2a_client.errors import (
    A2ANotEnabled,
    AgentNotFound,
    AuthError,
    AuthRejected,
    ConfigError,
    GoodDataAgentError,
    IdentityMissing,
    ProtocolError,
    StreamClosed,
    TransientError,
    TurnFailed,
    TurnTimeout,
    UserNotFound,
)
from gooddata_a2a_client.identity import (
    AuthProvider,
    Credential,
    EmailUserResolver,
    IdentityContext,
    MappingUserResolver,
    PerUserJwt,
    StaticToken,
    UserResolver,
)
from gooddata_a2a_client.readers import Reader, ReaderRegistry, read_task, register_reader
from gooddata_a2a_client.render import to_markdown
from gooddata_a2a_client.store import ConversationState, ConversationStore, InMemoryStore, RedisStore, conversation_key
from gooddata_a2a_client.sync import GoodDataAgentSync
from gooddata_a2a_client.turn import ArtifactUpdate, Final, Progress, StateChange, TurnEvent

__all__ = [
    "A2ANotEnabled",
    "AgentConfig",
    "AgentNotFound",
    "Answer",
    "ArtifactUpdate",
    "AuthError",
    "AuthProvider",
    "AuthRejected",
    "Chart",
    "ClarifyingQuestion",
    "Column",
    "ConfigError",
    "ConversationState",
    "ConversationStore",
    "Credential",
    "Deadlines",
    "EmailUserResolver",
    "ErrorInfo",
    "Final",
    "FoundObject",
    "GoodDataAgent",
    "GoodDataAgentError",
    "GoodDataAgentSync",
    "IdentityContext",
    "IdentityMissing",
    "InMemoryStore",
    "MappingUserResolver",
    "PerUserJwt",
    "Progress",
    "ProtocolError",
    "Provenance",
    "Reader",
    "ReaderRegistry",
    "ReaderResult",
    "RedisStore",
    "State",
    "StateChange",
    "StaticToken",
    "StreamClosed",
    "Suggestion",
    "TitleResolver",
    "TransientError",
    "TurnEvent",
    "TurnFailed",
    "TurnTimeout",
    "UnhandledArtifact",
    "UserNotFound",
    "UserResolver",
    "__version__",
    "conversation_key",
    "normalize_host",
    "read_task",
    "register_reader",
    "to_markdown",
]
