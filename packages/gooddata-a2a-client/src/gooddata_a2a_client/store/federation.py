# (C) 2026 GoodData Corporation
"""What a federated thread remembers between questions: the workspaces it talked to and what it waits for.

The types live with the stores that save them; `gooddata_a2a_client.federation` exports them too.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from gooddata_a2a_client.answer import ClarifyingQuestion


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class WorkspaceRef(_Frozen):
    """One workspace a federated agent may ask.

    Attributes:
        id: The workspace id.
        title: The title shown to the user and used in combined answers.
        covers: What the workspace answers, for routing; your text wins over a generated one.
        agent: The agent id to ask there; None for the workspace's default agent.
    """

    id: str
    title: str
    covers: str = ""
    agent: str | None = None


class PendingInput(_Frozen):
    """A question the federated agent waits for the user to answer.

    Attributes:
        kind: `choose_workspace` when no workspace fitted the question; `workspace_question` when a
            workspace asked back.
        workspace_id: The workspace that asked back; None for `choose_workspace`.
        text: The question to show the user.
        questions: The workspace's clarifying questions.
        choices: The workspaces the user can choose from.
    """

    kind: Literal["choose_workspace", "workspace_question"]
    workspace_id: str | None = None
    text: str
    questions: tuple[ClarifyingQuestion, ...] = ()
    choices: tuple[WorkspaceRef, ...] = ()


class FederationState(_Frozen):
    """What a federated thread remembers.

    Attributes:
        last_workspaces: The workspaces that answered or asked back on the last turn; follow-ups go there.
        pending: The question the user is expected to answer, if any.
        queued: Questions other workspaces asked on the same turn, asked one after the other once
            the user answered `pending`.
        pending_question: The user's question while they choose a workspace, so the choice can be
            answered without asking again. Kept in your store with the conversation's lifetime; never logged.
        turns: How many federated turns the thread had.
        updated_at: When the state was saved, in seconds since the epoch.
    """

    last_workspaces: tuple[str, ...] = ()
    pending: PendingInput | None = None
    queued: tuple[PendingInput, ...] = ()
    pending_question: str | None = None
    turns: int = 0
    updated_at: float = 0.0
