# (C) 2026 GoodData Corporation
"""Keep a follow-up from carrying out a change in GoodData that you did not allow.

GoodData's agent can create alerts, metrics and dashboards. It does not do it in one step: it
answers with a proposal (an `alert-proposal` artifact holding the alert it would create, and the
question "Should I create this alert?") and waits. The next message of that conversation, a "yes",
carries the change out. `WritePolicy` remembers the proposal with the conversation and checks that
next message before anything is sent.

GoodData's agent reads that next message with a language model, so any wording can carry the
change out: "yes", "Create the alert" or "ja". The policy does not try to tell them apart. A
follow-up continues the conversation that holds the proposal only when the change is allowed;
otherwise it is refused, or sent as the first message of a new conversation, where there is no
proposal to carry out.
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
PROPOSAL = re.compile(r"^(?:(alert|dashboard|metric|visualization)[-_])?.*proposal$", re.IGNORECASE)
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
    """Return whether the follow-up plainly asks to go ahead: a short affirmative with no hedge.

    "yes", "OK, create it" and "go ahead" do; "no", "change the threshold to 2M" and longer
    messages do not. This only picks how a follow-up the policy does not allow is handled: one that
    plainly asks to go ahead is refused with `WriteRefused`, any other starts a new conversation.
    It never lets a follow-up through. Pass your own `is_execution` to `WritePolicy` for buttons or
    other languages.
    """
    words = re.sub(r"[^\w\s']", " ", question.lower()).split()
    if not words or len(words) > _MAX_WORDS or _NEGATIVE.intersection(words):
        return False
    return words[0] in _AFFIRMATIVE_START or " ".join(words) in _AFFIRMATIVE


@dataclass(frozen=True)
class WritePolicy:
    """Allow, ask about or refuse a follow-up that would carry out a proposed change.

    Any follow-up on a conversation with a proposal pending may carry the change out. With
    `read_only=True` the change is never allowed; otherwise `confirm(intent)` decides for each such
    follow-up (sync or async; True allows it). Without `confirm` the change is allowed, and the
    policy only tracks proposals for `detect_write_intent()`.

    When the change is not allowed, nothing is sent on that conversation: a follow-up that
    `is_execution` reads as "go ahead" raises `WriteRefused`, and any other is sent as the first
    message of a new conversation.

    Attributes:
        read_only: Never allow a proposed change.
        confirm: Called with the proposed change; returns whether to allow it.
        is_execution: Whether a follow-up that is not allowed plainly asks to go ahead, and so is
            refused instead of starting a new conversation.
    """

    read_only: bool = False
    confirm: Callable[[WriteIntent], bool | Awaitable[bool]] | None = None
    is_execution: Callable[[str, WriteIntent], bool] = default_is_execution

    async def allows(self, intent: WriteIntent) -> bool:
        """Return whether the proposed change may be carried out by the next follow-up."""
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
        if (match[1] or "").lower() == candidate:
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
