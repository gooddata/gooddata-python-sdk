# (C) 2026 GoodData Corporation
"""Show an `Answer` as GitHub-flavoured Markdown, for chat, a terminal or a notebook."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from pydantic import JsonValue

from gooddata_a2a_client.answer import Answer, Chart, FoundObject

if TYPE_CHECKING:
    # Not imported at run time: the federation package renders its prompts with this module.
    from gooddata_a2a_client.federation.models import FederatedAnswer

NO_TEXT = "GoodData finished without a written answer."
DESCRIPTION_CHARS = 150
_PLURAL = {
    "metric": "Metrics",
    "attribute": "Attributes",
    "fact": "Facts",
    "label": "Labels",
    "dataset": "Datasets",
    "visualization": "Visualizations",
    "dashboard": "Dashboards",
}


def to_markdown(answer: Answer | FederatedAnswer, *, max_rows: int = 50) -> str:
    """Render the answer: text, questions, chart tables, found objects, suggestions.

    Charts become tables of GoodData's formatted values. Found objects are shown only when the
    answer has no chart: a turn that drew a chart searched for its metrics on the way, and those
    results are the agent's working, not the answer.

    A federated answer renders its combined text, then each chart under the workspace it came
    from, then what the user is asked to choose or answer.

    Args:
        answer: The answer to render.
        max_rows: The most rows shown per chart.

    Returns:
        The Markdown text.
    """
    if not isinstance(answer, Answer):
        return _federated(answer, max_rows)
    blocks = [answer.text.strip() or (answer.error.user_message if answer.error else NO_TEXT)]
    if answer.questions:
        lines = []
        for number, question in enumerate(answer.questions, start=1):
            lines.append(f"{number}. {question.text}")
            lines += [f"   - {option}" for option in question.options]
        blocks.append("\n".join(lines))
    blocks += [_chart(chart, max_rows) for chart in answer.charts]
    if answer.objects and not answer.charts:
        blocks.append(_objects(answer.objects))
    if answer.suggestions:
        blocks.append("**You could also ask:**\n" + "\n".join(f"- {s.text}" for s in answer.suggestions))
    names = list(dict.fromkeys(u.name or "unnamed" for u in answer.unhandled))
    if names:
        blocks.append(f"_GoodData also returned results this view cannot show: {', '.join(names)}._")
    return "\n\n".join(blocks) + "\n"


def _federated(answer: FederatedAnswer, max_rows: int) -> str:
    blocks = [answer.merged_text.strip() or NO_TEXT]
    blocks += [f"_From {_escape(c.workspace_title)}:_\n\n{_chart(c.chart, max_rows)}" for c in answer.charts]
    pending = answer.pending
    if pending is not None and pending.kind == "choose_workspace":
        blocks.append("\n".join(f"- {_escape(choice.title)}" for choice in pending.choices))
    elif pending is not None:
        lines = []
        for number, question in enumerate(pending.questions, start=1):
            lines.append(f"{number}. {question.text}")
            lines += [f"   - {option}" for option in question.options]
        if lines:
            blocks.append("\n".join(lines))
    failed = [w.title for w in answer.workspaces if w.status == "failed"]
    if answer.synthesis.kind == "llm" and failed:
        blocks.append(f"_No answer from {', '.join(failed)}._")
    return "\n\n".join(b for b in blocks if b) + "\n"


def _chart(chart: Chart, max_rows: int) -> str:
    heading = f"**{_escape(chart.title)}**" if chart.title else f"**{chart.type}**"
    if chart.rows_error:
        return f"{heading}\n\n_{chart.rows_error}_"
    if not chart.columns:
        return heading
    header = [c.name for c in chart.attributes] + [c.name for c in chart.metrics]
    pairs = zip(chart.row_labels, chart.formatted_rows, strict=False)
    rows = [[*labels, *values] for labels, values in pairs][:max_rows]
    lines = [heading, "", _table(header, rows)]
    shown, total = len(rows), max(chart.row_count, len(chart.rows))
    if shown < total:
        lines += ["", f"_Showing {shown} of {total} rows._"]
    return "\n".join(lines)


def _objects(objects: Sequence[FoundObject]) -> str:
    types = list(dict.fromkeys(o.type for o in objects))
    mixed = len(types) > 1
    caption = _PLURAL.get(types[0], "Workspace objects") if not mixed else "Workspace objects"
    header = ["Name", *(["Type"] if mixed else []), "Description"]
    rows: list[list[JsonValue]] = [
        [o.title, *([o.type] if mixed else []), _clip(o.description) or "–"] for o in objects
    ]
    return f"**{caption}**\n\n{_table(header, rows)}"


def _table(header: Sequence[str], rows: Sequence[Sequence[JsonValue]]) -> str:
    lines = ["| " + " | ".join(_escape(h) for h in header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(_cell(value) for value in row) + " |" for row in rows]
    return "\n".join(lines)


def _cell(value: JsonValue) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return _escape(str(value))


def _escape(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= DESCRIPTION_CHARS else text[: DESCRIPTION_CHARS - 1].rstrip() + "…"
