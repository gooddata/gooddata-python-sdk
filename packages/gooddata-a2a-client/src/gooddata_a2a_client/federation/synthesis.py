# (C) 2026 GoodData Corporation
"""Synthesizers: put each workspace's answer side by side, never combining numbers across workspaces."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Protocol

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.federation.llm import LlmCallable, LlmPrompt, call_llm
from gooddata_a2a_client.federation.models import Synthesis, WorkspaceAnswer
from gooddata_a2a_client.render.markdown import to_markdown

_logger = get_logger(__name__)

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


class Synthesizer(Protocol):
    """Combines the workspaces' answers into one text."""

    async def synthesize(self, question: str, results: Sequence[WorkspaceAnswer]) -> Synthesis:
        """Return the combined text of `results`, which are in route order."""
        ...


class TemplateSynthesizer:
    """The default: each workspace's answer under its title, in route order, with no LLM.

    It cannot invent a figure: every word comes from a workspace's answer or an error message.
    """

    async def synthesize(self, question: str, results: Sequence[WorkspaceAnswer]) -> Synthesis:
        """Return one section per asked workspace, then a coverage line when not every workspace answered."""
        return template_synthesis(results)


def template_synthesis(results: Sequence[WorkspaceAnswer]) -> Synthesis:
    """Assemble `results` without an LLM; see `TemplateSynthesizer`."""
    sections: list[str] = []
    for result in results:
        if result.status == "skipped":
            continue
        if result.status == "failed":
            message = result.error.user_message if result.error else "No answer."
            sections.append(f"**{result.title}**\n\n_{message}_")
            continue
        text = result.answer.text.strip() if result.answer and result.answer.text.strip() else "_No written answer._"
        sections.append(f"**{result.title}**\n\n{text}")
    answered = [r for r in results if r.status in ("answered", "needs_input")]
    failed = [r for r in results if r.status == "failed"]
    if failed and answered:
        sections.append(
            "_Answered by "
            + ", ".join(r.title for r in answered)
            + "; no answer from "
            + ", ".join(r.title for r in failed)
            + "._"
        )
    return Synthesis(text="\n\n".join(sections), sources=tuple(r.workspace_id for r in answered), kind="template")


SYNTHESIZER_SYSTEM = """You combine answers that separate analytics workspaces gave to one user question.
Each workspace has its own data model; its answer is only about its own data.
Rules:
- Never add, subtract, average, compare or join numbers from different workspaces. Report each
  workspace's figures next to each other, as given.
- Every statement names the workspace it comes from, by its title.
- Copy every number exactly as it appears in the answers; add no number of your own.
- Mention a workspace that failed in one sentence; do not guess what it would have said.
- Write short Markdown suitable for a chat reply."""


class LlmSynthesizer:
    """Writes the combined text with your LLM, checked before it is used.

    The text must name every workspace that answered and contain no number absent from the
    answers; otherwise the template text is used and `Synthesis.fell_back` is set.
    """

    def __init__(
        self,
        llm: LlmCallable,
        *,
        require_sources: bool = True,
        strict_numbers: bool = True,
        max_rows: int = 20,
    ) -> None:
        """Create the synthesizer.

        Args:
            llm: Your LLM; it sees the question and each workspace's answer with up to `max_rows` chart rows.
            require_sources: Fall back unless the text names every workspace that answered.
            strict_numbers: Fall back if the text holds a number that is in no answer.
            max_rows: Chart rows per chart shown to the LLM.
        """
        self._llm = llm
        self._require_sources = require_sources
        self._strict_numbers = strict_numbers
        self._max_rows = max_rows

    async def synthesize(self, question: str, results: Sequence[WorkspaceAnswer]) -> Synthesis:
        """Return the LLM's combined text, or the template text if it fails a check or only one workspace answered."""
        template = template_synthesis(results)
        answered = [r for r in results if r.status in ("answered", "needs_input") and r.answer is not None]
        if len(answered) < 2:
            return template
        material = "\n\n".join(self._section(r) for r in results if r.status != "skipped")
        prompt = LlmPrompt(
            system=SYNTHESIZER_SYSTEM, user=f"Question:\n{question}\n\nAnswers:\n\n{material}", purpose="synthesize"
        )
        try:
            text = (await call_llm(self._llm, prompt)).strip()
        except Exception as error:  # Any failure of the caller's LLM falls back to the template.
            _logger.warning("LLM synthesis failed (%s); using the template.", type(error).__name__)
            return template.model_copy(update={"fell_back": True})
        problem = self._check(text, material, answered)
        if problem:
            _logger.warning("LLM synthesis rejected (%s); using the template.", problem)
            return template.model_copy(update={"fell_back": True})
        return Synthesis(text=text, sources=template.sources, kind="llm")

    def _section(self, result: WorkspaceAnswer) -> str:
        header = f"## {result.title} (workspace {result.workspace_id})"
        if result.status == "failed":
            return f"{header}\nFailed: {result.error.user_message if result.error else 'no answer'}"
        if result.answer is None:
            return f"{header}\nNo answer."
        return f"{header}\n{to_markdown(result.answer, max_rows=self._max_rows)}"

    def _check(self, text: str, material: str, answered: Sequence[WorkspaceAnswer]) -> str | None:
        if not text:
            return "empty text"
        if self._require_sources:
            missing = [r.title for r in answered if r.title.casefold() not in text.casefold()]
            if missing:
                return f"{len(missing)} workspace(s) not named"
        if self._strict_numbers:
            known = {_plain(n) for n in _NUMBER.findall(material)}
            invented = [n for n in _NUMBER.findall(text) if _plain(n) not in known]
            if invented:
                return f"{len(invented)} number(s) not in the answers"
        return None


def _plain(number: str) -> str:
    return number.replace(",", "").rstrip(".")
