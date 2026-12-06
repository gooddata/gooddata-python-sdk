# (C) 2026 GoodData Corporation
"""Conversation state: which GoodData conversation a chat thread continues."""

from __future__ import annotations

import hashlib
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from gooddata_a2a_client.answer import WriteIntent
from gooddata_a2a_client.store.federation import FederationState

KEY_PREFIX = "gd-a2a:conv:v1:"
FEDERATION_KEY_PREFIX = "gd-a2a:fed:v1:"
DEFAULT_TTL_S = 86_400


class ConversationState(BaseModel):
    """What a thread needs to continue its GoodData conversation.

    The next question, including the answer to a clarifying question, is sent with the context id
    alone and GoodData continues the conversation in a new task; no task id is carried over.

    Attributes:
        context_id: GoodData's conversation id, sent with the next question.
        protocol_version: The A2A version the conversation was held in.
        updated_at: When the state was saved, in seconds since the epoch.
        input_rounds: How many turns in a row ended asking the user a question.
        pending_write: The change the last answer proposed, waiting for the user to confirm it.
    """

    model_config = ConfigDict(frozen=True)

    context_id: str
    protocol_version: Literal["1.0", "0.3"]
    updated_at: float
    input_rounds: int = 0
    pending_write: WriteIntent | None = None


class ConversationStore(Protocol):
    """Where conversation state is kept: in memory, in Redis, or your own store."""

    async def get(self, key: str) -> ConversationState | None:
        """Return the state saved under `key`, or None when there is none or it expired."""
        ...

    async def set(self, key: str, state: ConversationState, ttl_s: int) -> None:
        """Save `state` under `key` for `ttl_s` seconds."""
        ...

    async def delete(self, key: str) -> None:
        """Remove the state saved under `key`, if any."""
        ...


@runtime_checkable
class FederationStore(Protocol):
    """Where a federated agent keeps which workspaces a thread talked to; `InMemoryStore` and `RedisStore` do."""

    async def get_federation(self, key: str) -> FederationState | None:
        """Return the federation state saved under `key`, or None when there is none or it expired."""
        ...

    async def set_federation(self, key: str, state: FederationState, ttl_s: int) -> None:
        """Save `state` under `key` for `ttl_s` seconds."""
        ...

    async def delete_federation(self, key: str) -> None:
        """Remove the federation state saved under `key`, if any."""
        ...


def conversation_key(*, thread: str, workspace: str, agent: str | None, user_id: str | None) -> str:
    """Return the store key of one conversation.

    A conversation belongs to one thread, user, workspace and agent: two users on one thread never
    continue each other's conversation. The parts are hashed, so chat ids and user ids stay out of
    the key names.

    Args:
        thread: Your chat thread or session id.
        workspace: The workspace id.
        agent: The agent id; None for the workspace's default agent.
        user_id: The GoodData user id; None with a static token.

    Returns:
        `gd-a2a:conv:v1:` followed by a SHA-256 hex digest.
    """
    raw = "\x1f".join((workspace, agent or "-", user_id or "-", thread))
    return KEY_PREFIX + hashlib.sha256(raw.encode()).hexdigest()


def federation_key(*, set_id: str, user_key: str | None, thread: str) -> str:
    """Return the store key of one federated thread.

    Args:
        set_id: The workspace set's id, from `WorkspaceSet.set_id`.
        user_key: The user part of the conversation key, from `GoodDataAgent.conversation_user()`.
        thread: Your chat thread or session id.

    Returns:
        `gd-a2a:fed:v1:` followed by a SHA-256 hex digest.
    """
    raw = "\x1f".join((set_id, user_key or "-", thread))
    return FEDERATION_KEY_PREFIX + hashlib.sha256(raw.encode()).hexdigest()
