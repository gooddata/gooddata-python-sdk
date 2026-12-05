# (C) 2026 GoodData Corporation
"""Conversation state: which GoodData conversation a chat thread continues."""

from __future__ import annotations

import hashlib
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

KEY_PREFIX = "gd-a2a:conv:v1:"
DEFAULT_TTL_S = 86_400


class ConversationState(BaseModel):
    """What a thread needs to continue its GoodData conversation.

    Attributes:
        context_id: GoodData's conversation id, sent with the next question.
        task_id: The last task id.
        pending_clarification: Whether the last turn ended with the agent asking a question.
        protocol_version: The A2A version the conversation was held in.
        updated_at: When the state was saved, in seconds since the epoch.
    """

    model_config = ConfigDict(frozen=True)

    context_id: str
    task_id: str | None = None
    pending_clarification: bool = False
    protocol_version: Literal["1.0", "0.3"]
    updated_at: float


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
