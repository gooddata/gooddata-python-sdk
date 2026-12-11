# (C) 2026 GoodData Corporation
"""Typed errors.

Every error carries two texts: `user_message`, safe to show the end user as a chat reply,
and `detail`, for diagnosis. Both are scrubbed of credentials when the error is built.
`detail`, and so the error's own text, can hold GoodData's response, which can quote the
question or the answer: the client never logs either, and logs the error's type and ids instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from gooddata_a2a_client._redact import redact

if TYPE_CHECKING:
    from gooddata_a2a_client.answer import Answer


class GoodDataAgentError(Exception):
    """Base class of every error this package raises.

    Attributes:
        user_message: Text safe to show the end user.
        detail: Diagnostic text, or None. It can hold GoodData's response, which can quote the
            conversation: log it only where the conversation itself may be kept.
        answer: What arrived before the turn failed, such as a chart from a task that then ended
            `failed`; None when nothing did.
    """

    default_message = "GoodData could not answer this time. Please try again."
    answer: Answer | None = None

    def __init__(self, user_message: str | None = None, *, detail: str | None = None) -> None:
        """Create the error.

        Args:
            user_message: Text safe to show the end user; the class default when None.
            detail: Diagnostic text, such as the HTTP status and body.
        """
        self.user_message = redact(user_message or self.default_message)
        self.detail = redact(detail) if detail else None
        super().__init__(self.user_message if self.detail is None else f"{self.user_message} ({self.detail})")

    def add_note_to_detail(self, note: str) -> None:
        """Append `note`, such as the task and trace ids, to `detail` and to the error's text."""
        self.detail = redact(f"{self.detail} {note}" if self.detail else note)
        self.args = (f"{self.user_message} ({self.detail})",)


class ConfigError(GoodDataAgentError):
    """The client is configured wrongly: a missing host or credential, or conflicting settings."""

    default_message = "The GoodData connection is not configured correctly."


class AuthError(GoodDataAgentError):
    """The end user could not be turned into a GoodData credential, or GoodData refused it."""

    default_message = "I could not sign you in to GoodData."


class IdentityMissing(AuthError):
    """The orchestrator sent no identity for the end user."""

    default_message = "I could not tell who you are, so I cannot ask GoodData for you."


class UserNotFound(AuthError):
    """No GoodData user matches the end user's identity."""

    default_message = "You do not have a GoodData account yet. Ask your administrator for access."


class AuthRejected(AuthError):
    """GoodData answered 401 or 403 to the credential."""

    default_message = "GoodData refused the request: you may not have access to this workspace."


class A2ANotEnabled(GoodDataAgentError):
    """The A2A endpoint is switched off for the workspace or the organization."""

    default_message = "GoodData's agent is not enabled for this workspace yet."


class AgentNotFound(GoodDataAgentError):
    """The requested agent does not exist or the user cannot use it."""

    default_message = "The GoodData agent you asked for is not available to you."


class TurnTimeout(GoodDataAgentError):
    """The turn did not finish within its deadline."""

    default_message = "GoodData is taking too long to answer. Try a narrower question."


class StreamClosed(GoodDataAgentError):
    """The stream ended before the task reached a final state."""

    default_message = "The connection to GoodData dropped before the answer was complete."


class TurnFailed(GoodDataAgentError):
    """The task ended in the failed state."""

    default_message = "GoodData could not answer this question."


class TransientError(GoodDataAgentError):
    """A failure worth retrying: HTTP 429 or 5xx, or a connection error."""

    default_message = "GoodData is busy right now. Please try again in a moment."


class ProtocolError(GoodDataAgentError):
    """The server sent something this client cannot read."""

    default_message = "GoodData sent an answer this client could not read."


class ClarificationLimit(GoodDataAgentError):
    """The agent asked back more times in a row than `ClarificationPolicy.max_rounds` allows.

    The conversation is forgotten, so the user's next question starts a new one. `answer` holds the
    last question the agent asked.
    """

    default_message = "I could not work out what you need. Please ask again with more detail."


class WriteRefused(GoodDataAgentError):
    """The follow-up would carry out a change in GoodData that `WritePolicy` did not allow."""

    default_message = "I can only read data here; I did not make that change in GoodData."


class ToolArgumentError(GoodDataAgentError):
    """A tool call's arguments do not match the tool's schema, such as a missing question."""

    default_message = "The tool was called with arguments it does not take."


class IdentityArgumentRejected(ToolArgumentError):
    """A tool call named the user itself; the user always comes from the session, never from the model."""

    default_message = "The user is taken from the session, not from the request."


class GuardrailBlocked(GoodDataAgentError):
    """A `before_send` hook stopped the question before it was sent."""

    default_message = "I can't help with that request."
