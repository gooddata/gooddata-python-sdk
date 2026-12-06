# (C) 2026 GoodData Corporation
"""Keep a follow-up from carrying out a change in GoodData that you did not allow.

GoodData's agent can create alerts, metrics and dashboards. It does not do it in one step: it
answers with a proposal (an `alert-proposal` artifact holding the alert it would create, and the
question "Should I create this alert?") and waits. The next message of that conversation, a "yes",
carries the change out. `WritePolicy` remembers the proposal with the conversation and checks that
next message before anything is sent.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client.answer import Answer, WriteIntent

WriteKind = Literal["alert", "dashboard", "metric", "visualization", "other"]

# Seen from GoodData: `alert-proposal` (recorded 2026-12-06). Other skills that change the
# workspace are expected to name their proposals the same way; an unknown `*-proposal` counts as
# `other` rather than being let through.
PROPOSAL = re.compile(r"^(?:(alert|dashboard|metric|visualization)[-_])?.*proposal$")
SUMMARY_CHARS = 120

_AFFIRMATIVE_START = frozenset(
    {"yes", "yeah", "yep", "y", "ok", "okay", "sure", "confirm", "confirmed", "approve", "approved", "proceed"}
)
_AFFIRMATIVE = frozenset(
    {
        "create it",
        "create",
        "do it",
        "go ahead",
        "go for it",
        "please do",
        "please create it",
        "save it",
        "save",
        "sounds good",
        "looks good",
        "lgtm",
    }
)
_NEGATIVE = frozenset({"no", "not", "don't", "dont", "cancel", "stop", "wait", "change", "instead", "but"})
_MAX_WORDS = 6


def detect_write_intent(answer: Answer) -> WriteIntent | None:
    """Return the change the answer proposes, or None when it proposes none.

    Looks for proposal artifacts among the artifacts no reader handled and those your own readers
    handled, by name.
    """
    for unhandled in answer.unhandled:
        intent = _intent(unhandled.name, unhandled.parts)
        if intent is not None:
            return intent
    for extra in answer.extras:
        intent = _intent(extra.name, ())
        if intent is not None:
            return intent
    return None


def default_is_execution(question: str, intent: WriteIntent) -> bool:
    """Return whether the follow-up reads as "go ahead": a short affirmative with no hedge.

    "yes", "OK, create it" and "go ahead" carry the change out; "no", "change the threshold to 2M"
    and longer messages do not. Pass your own `is_execution` to `WritePolicy` for buttons or other
    languages.
    """
    words = re.sub(r"[^\w\s']", " ", question.lower()).split()
    if not words or len(words) > _MAX_WORDS or _NEGATIVE.intersection(words):
        return False
    return words[0] in _AFFIRMATIVE_START or " ".join(words) in _AFFIRMATIVE


@dataclass(frozen=True)
class WritePolicy:
    """Allow, ask about or refuse a follow-up that would carry out a proposed change.

    With `read_only=True` every such follow-up is refused with `WriteRefused` and nothing is sent.
    Otherwise `confirm(intent)` decides (sync or async; True sends the follow-up); without
    `confirm` the follow-up is sent, and the policy only tracks proposals for
    `detect_write_intent()`.

    Attributes:
        read_only: Refuse every follow-up that would carry out a change.
        confirm: Called with the proposed change; returns whether to send the follow-up.
        is_execution: Decides whether a follow-up carries the change out.
    """

    read_only: bool = False
    confirm: Callable[[WriteIntent], bool | Awaitable[bool]] | None = None
    is_execution: Callable[[str, WriteIntent], bool] = default_is_execution

    async def allows(self, question: str, intent: WriteIntent) -> bool:
        """Return whether `question`, sent on a conversation with `intent` pending, may be sent."""
        if not self.is_execution(question, intent):
            return True
        if self.read_only:
            return False
        if self.confirm is None:
            return True
        return bool(await settle(self.confirm(intent)))


def _intent(name: str, parts: tuple[JsonValue, ...]) -> WriteIntent | None:
    match = PROPOSAL.match(name)
    if match is None:
        return None
    kind: WriteKind = "other"
    for candidate in ("alert", "dashboard", "metric", "visualization"):
        if match[1] == candidate:
            kind = candidate
    return WriteIntent(kind=kind, artifact=name, summary=_summary(parts))


def _summary(parts: tuple[JsonValue, ...]) -> str:
    for part in parts:
        if isinstance(part, dict):
            data = part.get("data")
            if isinstance(data, dict):
                title = data.get("title")
                if isinstance(title, str) and title.strip():
                    text = " ".join(title.split())
                    return text if len(text) <= SUMMARY_CHARS else text[: SUMMARY_CHARS - 1].rstrip() + "…"
    return ""
