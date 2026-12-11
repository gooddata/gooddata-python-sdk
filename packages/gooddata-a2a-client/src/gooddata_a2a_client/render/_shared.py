# (C) 2026 GoodData Corporation
"""What every renderer shows the same way: the empty-answer text and the found-objects table."""

from __future__ import annotations

from collections.abc import Sequence

from gooddata_a2a_client.answer import FoundObject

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


def object_table(objects: Sequence[FoundObject]) -> tuple[str, list[str], list[list[str]]]:
    """Return found objects as a caption, a header and rows.

    A Type column appears only when the objects are of more than one type, and descriptions are
    clipped: a table cell is no place for a paragraph.
    """
    types = list(dict.fromkeys(o.type for o in objects))
    mixed = len(types) > 1
    caption = "Workspace objects" if mixed or not types else _PLURAL.get(types[0], "Workspace objects")
    header = ["Name", *(["Type"] if mixed else []), "Description"]
    rows = [[o.title, *([o.type] if mixed else []), clip(o.description) or "–"] for o in objects]
    return caption, header, rows


def clip(text: str) -> str:
    """Return the text on one line, cut to `DESCRIPTION_CHARS` with an ellipsis."""
    text = " ".join(text.split())
    return text if len(text) <= DESCRIPTION_CHARS else text[: DESCRIPTION_CHARS - 1].rstrip() + "…"
