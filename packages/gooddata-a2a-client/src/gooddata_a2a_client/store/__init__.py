# (C) 2026 GoodData Corporation
"""Conversation stores: which GoodData conversation each chat thread continues.

`SqlStore` is imported on first use, so the package imports without the `sql` extra.
"""

import importlib
from typing import TYPE_CHECKING

from gooddata_a2a_client._extras import requires_extra
from gooddata_a2a_client.store.base import (
    DEFAULT_TTL_S,
    ConversationState,
    ConversationStore,
    FederationStore,
    conversation_key,
    federation_key,
)
from gooddata_a2a_client.store.memory import InMemoryStore
from gooddata_a2a_client.store.redis import RedisStore

if TYPE_CHECKING:
    # The alias re-exports it for type checkers. It stays out of `__all__`, so `import *` works
    # without the `sql` extra.
    from gooddata_a2a_client.store.sql import SqlStore as SqlStore

__all__ = [
    "DEFAULT_TTL_S",
    "ConversationState",
    "ConversationStore",
    "FederationStore",
    "InMemoryStore",
    "RedisStore",
    "conversation_key",
    "federation_key",
]


def __getattr__(name: str) -> object:
    """Import `SqlStore` when it is first asked for.

    Raises:
        ConfigError: The `sql` extra is not installed.
        AttributeError: Anything else.
    """
    if name == "SqlStore":
        with requires_extra("sql", what="SqlStore"):
            return importlib.import_module("gooddata_a2a_client.store.sql").SqlStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
