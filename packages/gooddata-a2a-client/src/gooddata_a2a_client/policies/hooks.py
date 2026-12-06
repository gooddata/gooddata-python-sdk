# (C) 2026 GoodData Corporation
"""Guardrail hooks: look at, rewrite or stop a question before it is sent, and adjust the answer."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from gooddata_a2a_client._awaitable import settle
from gooddata_a2a_client.answer import Answer


@dataclass(frozen=True)
class HookContext:
    """Where a question goes.

    Attributes:
        workspace: The workspace id.
        agent: The agent id; None for the workspace's default agent.
        user: The user as passed to `ask()`.
        thread: The thread as passed to `ask()`.
    """

    workspace: str
    agent: str | None
    user: str | None
    thread: str | None


BeforeSend = Callable[[str, HookContext], str | Awaitable[str]]
"""Return the question to send, rewritten or not; raise `GuardrailBlocked` to send nothing."""

AfterReceive = Callable[[Answer, HookContext], Answer | Awaitable[Answer]]
"""Return the answer the caller gets, such as one with a redacted text."""


@dataclass(frozen=True)
class Hooks:
    """Your own checks around each turn; plain functions or coroutine functions.

    `before_send` runs before the user's credential is made, so a blocked question costs no
    request. `after_receive` runs on the final answer after its conversation is remembered: what
    it changes reaches the caller, not GoodData's conversation. With `safe=True` it also runs on the
    failed answer that stands in for an error, which may hold a partial chart; it does not run
    when the turn failed before it knew its workspace. Progress lines are not passed through it.

    Example:
        ```python
        def no_salaries(question: str, context: HookContext) -> str:
            if "salary" in question.lower():
                raise GuardrailBlocked("I can't answer questions about salaries.")
            return question


        agent = GoodDataAgent(config, hooks=Hooks(before_send=no_salaries))
        ```

    Attributes:
        before_send: Called with the question and where it goes.
        after_receive: Called with the final answer and where it came from.
    """

    before_send: BeforeSend | None = None
    after_receive: AfterReceive | None = None

    async def prepare(self, question: str, context: HookContext) -> str:
        """Return the question to send.

        Raises:
            GuardrailBlocked: `before_send` stopped the question.
        """
        if self.before_send is None:
            return question
        return await settle(self.before_send(question, context))

    async def receive(self, answer: Answer, context: HookContext) -> Answer:
        """Return the answer the caller gets."""
        if self.after_receive is None:
            return answer
        return await settle(self.after_receive(answer, context))
