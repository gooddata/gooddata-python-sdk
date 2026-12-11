# (C) 2026 GoodData Corporation
"""Routers: which workspaces of the set a question goes to."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.discovery.workspaces import WorkspaceProfile
from gooddata_a2a_client.federation.llm import LlmCallable, LlmPrompt, call_llm, extract_json
from gooddata_a2a_client.federation.models import RouteDecision
from gooddata_a2a_client.store.federation import WorkspaceRef

_logger = get_logger(__name__)


class Router(Protocol):
    """Chooses the workspaces a question goes to."""

    async def route(self, question: str, workspaces: Sequence[WorkspaceRef]) -> tuple[RouteDecision, ...]:
        """Return the chosen workspaces, most relevant first; empty means "ask the user to choose"."""
        ...


@dataclass(frozen=True)
class Rule:
    """A regular expression and the workspaces a matching question goes to.

    Attributes:
        pattern: Searched in the question, ignoring case.
        workspaces: The workspace ids it sends the question to.
    """

    pattern: str
    workspaces: tuple[str, ...]


class RuleRouter:
    """Routes by regular expressions, in order: predictable, for tests and fixed taxonomies."""

    def __init__(
        self,
        rules: Sequence[Rule | tuple[str, str | Sequence[str]]],
        *,
        mode: Literal["first", "all"] = "first",
        default: Sequence[str] = (),
    ) -> None:
        """Create the router.

        Args:
            rules: Rules, or `(pattern, workspace id or ids)` pairs.
            mode: `first` uses the first matching rule; `all` joins every matching rule's workspaces.
            default: The workspaces of a question no rule matches; empty asks the user to choose.
        """
        self._rules = tuple(
            (re.compile(r.pattern if isinstance(r, Rule) else r[0], re.IGNORECASE), _ids(r)) for r in rules
        )
        self._mode = mode
        self._default = tuple(default)

    async def route(self, question: str, workspaces: Sequence[WorkspaceRef]) -> tuple[RouteDecision, ...]:
        """Return the workspaces of the matching rules that are in the set."""
        chosen: list[str] = []
        for pattern, ids in self._rules:
            if pattern.search(question):
                chosen.extend(i for i in ids if i not in chosen)
                if self._mode == "first":
                    break
        known = {w.id for w in workspaces}
        reason = "rule" if chosen else "default"
        return tuple(RouteDecision(workspace_id=i, reason=reason) for i in chosen or self._default if i in known)


class KeywordRouter:
    """Routes to the workspaces whose keywords occur in the question, the most hits first."""

    def __init__(self, keywords: Mapping[str, Sequence[str]], *, max_workspaces: int | None = None) -> None:
        """Create the router.

        Args:
            keywords: Workspace id to words or phrases; matched as whole words, ignoring case.
            max_workspaces: Ask at most this many; every workspace with a hit when None.
        """
        self._keywords = {
            ws: tuple(re.compile(rf"\b{re.escape(k.casefold())}\b") for k in words if k.strip())
            for ws, words in keywords.items()
        }
        self._max = max_workspaces

    @classmethod
    def from_profiles(cls, profiles: Sequence[WorkspaceProfile], *, max_workspaces: int | None = None) -> KeywordRouter:
        """Use each workspace's title and the titles of its top datasets and metrics as keywords."""
        return cls(
            {p.id: (p.title, *(o.title for o in (*p.datasets, *p.metrics))) for p in profiles},
            max_workspaces=max_workspaces,
        )

    async def route(self, question: str, workspaces: Sequence[WorkspaceRef]) -> tuple[RouteDecision, ...]:
        """Return the workspaces with at least one keyword in the question."""
        text = question.casefold()
        hits = [
            (sum(1 for k in self._keywords.get(w.id, ()) if k.search(text)), index, w.id)
            for index, w in enumerate(workspaces)
        ]
        ranked = sorted((h for h in hits if h[0] > 0), key=lambda h: (-h[0], h[1]))
        if self._max is not None:
            ranked = ranked[: self._max]
        return tuple(RouteDecision(workspace_id=ws, reason=f"{count} keyword(s)") for count, _, ws in ranked)


ROUTER_SYSTEM = """You route a user's analytics question to the workspaces that can answer it.
Each workspace has its own data model; you only choose, you never answer.
Rules:
- Choose only from the listed workspace ids, at most {max_workspaces}, most relevant first.
- Choose a workspace only if its description shows it holds the data the question needs.
- If the question needs several workspaces, choose each; you may give each a "question" phrased for it.
- If no workspace fits, or the question is ambiguous between them, return an empty list.
Answer with JSON only: {{"workspaces": [{{"id": "<id>", "question": "<optional>", "reason": "<short>"}}]}}"""


class LlmRouter:
    """Routes with your LLM, reading each workspace's routing description."""

    def __init__(self, llm: LlmCallable, *, max_workspaces: int = 3, fallback: Router | None = None) -> None:
        """Create the router.

        Args:
            llm: Your LLM; it sees the question and each workspace's id, title and description.
            max_workspaces: Ask at most this many workspaces.
            fallback: Routes when the LLM fails or its answer cannot be read; asking the user to
                choose when None.
        """
        self._llm = llm
        self._max = max_workspaces
        self._fallback = fallback

    async def route(self, question: str, workspaces: Sequence[WorkspaceRef]) -> tuple[RouteDecision, ...]:
        """Return the workspaces the LLM chose, unknown ids dropped."""
        listing = json.dumps([{"id": w.id, "title": w.title, "covers": w.covers} for w in workspaces], indent=1)
        prompt = LlmPrompt(
            system=ROUTER_SYSTEM.format(max_workspaces=self._max),
            user=f"Workspaces:\n{listing}\n\nQuestion:\n{question}",
            purpose="route",
        )
        try:
            chosen = _decisions(extract_json(await call_llm(self._llm, prompt)), {w.id for w in workspaces})
        except Exception as error:  # Any failure of the caller's LLM falls back.
            _logger.warning(
                "LLM routing failed (%s); %s.",
                type(error).__name__,
                "using the fallback router" if self._fallback else "asking the user",
            )
            return await self._fallback.route(question, workspaces) if self._fallback else ()
        _logger.info("LLM routing chose %d of %d workspaces.", len(chosen[: self._max]), len(workspaces))
        return tuple(chosen[: self._max])


def _decisions(value: object, known: set[str]) -> list[RouteDecision]:
    items = value.get("workspaces") if isinstance(value, dict) else value
    if not isinstance(items, list):
        raise ValueError("The routing answer has no workspace list.")
    decisions: list[RouteDecision] = []
    for item in items:
        ws = item if isinstance(item, str) else item.get("id") if isinstance(item, dict) else None
        if not isinstance(ws, str) or ws not in known or any(d.workspace_id == ws for d in decisions):
            continue
        question = item.get("question") if isinstance(item, dict) else None
        reason = item.get("reason") if isinstance(item, dict) else None
        decisions.append(
            RouteDecision(
                workspace_id=ws,
                sub_question=question.strip() or None if isinstance(question, str) else None,
                reason=reason if isinstance(reason, str) else "llm",
            )
        )
    return decisions


def _ids(rule: Rule | tuple[str, str | Sequence[str]]) -> tuple[str, ...]:
    if isinstance(rule, Rule):
        return rule.workspaces
    target = rule[1]
    return (target,) if isinstance(target, str) else tuple(target)
