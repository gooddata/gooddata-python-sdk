# (C) 2026 GoodData Corporation
"""How many times in a row the agent may ask back, and an optional hook that answers for the user."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client.answer import Answer

AutoAnswer = Callable[[Answer], str | None | Awaitable[str | None]]
"""Return the reply to send for the user, or None to pass the question to the user."""


def single_option(answer: Answer) -> str | None:
    """Pick the only option when the agent asks one question that has exactly one option."""
    if len(answer.questions) == 1 and len(answer.questions[0].options) == 1:
        return answer.questions[0].options[0]
    return None


@dataclass(frozen=True)
class ClarificationPolicy:
    """Stop endless clarifying questions, and optionally answer the obvious ones.

    Rounds are counted per conversation: a turn that ends asking the user something is a round,
    any other ending resets the count. The turn that would go past `max_rounds` raises
    `ClarificationLimit`, and the conversation is forgotten so the next question starts fresh.

    An auto-answer is sent as the next turn of the same `ask()` call and counts as a round.

    Attributes:
        max_rounds: How many turns in a row may end asking the user something.
        auto_answer: Answers for the user, such as `single_option`; None leaves every question to the user.
    """

    max_rounds: int = 2
    auto_answer: AutoAnswer | None = None

    async def reply(self, answer: Answer) -> str | None:
        """Return the reply `auto_answer` sends for the user, or None."""
        if self.auto_answer is None:
            return None
        reply = await settle(self.auto_answer(answer))
        return reply.strip() or None if reply is not None else None
