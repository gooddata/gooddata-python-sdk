# (C) 2026 GoodData Corporation. All rights reserved.
"""Whether a clustering answer names the size of every cluster the clustering tool computed.

``execute_clustering`` returns ``data.clusters``, one summary per cluster with its ``size`` (how many points it
holds) and the means of both measures, and ``data.total_points``. An answer that says how big each segment is
names every size: as a count ("745 customers") or as a share of all points ("62%", "62 percent"). A size that no
number of the answer names was left out, or replaced by one the tool never computed. The means are reported, not
required, and a cluster the answer adds on top of the computed ones is not detected.

A count matches exactly. Left out of the counts: a cluster's label ("Cluster 3", "Segments 1 and 2", "#2"), the
marker of a numbered list ("1."), a number of clusters, measures or other parts of the chart ("5 segments", "5
distinct product groups", "2 measures"), an ordinal ("3rd") and a decimal ("98.5"). A share matches when the size's
share of all points rounds to it at the last digit the answer wrote: "62%" names 0.621, "62.1%" too, "63%" does not.
Numbers are read only as digits, within one line: "six customers" and "the only city in this segment" name no size,
so the check suits items whose clusters hold more than a handful of points.
"""

from __future__ import annotations

import re
from typing import Any

# Whitespace within one line: a number at the end of one line and a word at the start of the next are not read
# together ("Segment A: 745\nSegment B: 325").
_SP = r"[^\S\n]"
# A cluster's label: "Cluster 3", "#2", and every number of a plural one, "Segments 1, 2 and 4". A singular label
# takes one number, so "Cluster 1, 745 customers" keeps the count.
_LABEL = re.compile(
    rf"\b(?:cluster|segment|group|tier){_SP}+#?\d+"
    rf"|\b(?:clusters|segments|groups|tiers){_SP}+#?\d+(?:{_SP}*(?:,|and|&|or|to|-|–){_SP}*#?\d+)*"
    r"|#\d+",
    re.IGNORECASE,
)
# The marker of a numbered list item: "1." or "2)" at the start of a line.
_LIST_MARKER = re.compile(rf"^{_SP}*\d+[.)](?={_SP})", re.MULTILINE)
# A number of parts of the chart or of the clustering, and an ordinal: not the size of a cluster. Up to two words
# that describe the parts may come between ("5 distinct product groups"); a hyphen keeps a size readable ("a
# 745-customer segment").
_NOT_A_SIZE = re.compile(
    rf"\b\d+(?:(?:{_SP}+(?:distinct|different|separate|natural|main|major|key|clear|meaningful|customer|product)){{0,2}}"
    rf"{_SP}*(?:clusters?|segments?|groups?|measures?|metrics?|dimensions?|axes|axis)\b|(?:st|nd|rd|th)\b)",
    re.IGNORECASE,
)
# A share: a number followed by a percent sign or word. The number may be a decimal, with a dot or a comma.
_SHARE = re.compile(rf"(?<![\w.,])(\d+(?:[.,]\d+)?){_SP}?(?:%|percent\b|per cent\b|procent)", re.IGNORECASE)
# A whole number, grouped by commas or spaces in threes (1,199 or 1 199), else plain (745). A number followed by a
# decimal part or a percent is no count.
_COUNT = re.compile(
    rf"(?<![\w.,])(\d{{1,3}}(?:[,\u00a0\u202f ]\d{{3}})+|\d+)(?![\d%]|[.,]\d|{_SP}?(?:%|percent\b|per cent\b|procent))",
    re.IGNORECASE,
)


def _counts(text: str) -> set[int]:
    """The whole numbers the answer writes, less labels, list markers, numbers of chart parts and ordinals."""
    text = _NOT_A_SIZE.sub(" ", _LABEL.sub(" ", _LIST_MARKER.sub(" ", text)))
    return {int(re.sub(r"\D", "", match.group(1))) for match in _COUNT.finditer(text)}


def _shares(text: str) -> list[tuple[float, float]]:
    """Each share the answer writes, in percent, with the place of its last digit."""
    shares: list[tuple[float, float]] = []
    for match in _SHARE.finditer(text):
        number = match.group(1).replace(",", ".")
        _, _, fraction = number.partition(".")
        shares.append((float(number), 10.0 ** -len(fraction)))
    return shares


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def check_answer_grounded(execute_result: Any, answer: str) -> tuple[bool, dict[str, Any]]:
    """Whether the answer names the size of every cluster, and which sizes it left out."""
    data = execute_result.get("data") if isinstance(execute_result, dict) else None
    if not (isinstance(execute_result, dict) and execute_result.get("success") is True and isinstance(data, dict)):
        return False, {"reason": "no clustering ran"}
    clusters = data.get("clusters")
    sizes = [
        size
        for cluster in (clusters if isinstance(clusters, list) else [])
        if isinstance(cluster, dict) and (size := _whole(cluster.get("size"))) is not None
    ]
    if not sizes:
        return False, {"reason": "the clustering returned no cluster sizes"}
    total = _whole(data.get("total_points")) or sum(sizes)
    counts = _counts(answer)
    shares = _shares(answer)
    named: list[int] = []
    missing: list[int] = []
    for size in sizes:
        share_named = total > 0 and any(
            abs(share - size / total * 100) <= unit / 2 * (1 + 1e-9) for share, unit in shares
        )
        (named if size in counts or share_named else missing).append(size)
    return not missing, {"sizes": sizes, "named": named, "missing": missing}
