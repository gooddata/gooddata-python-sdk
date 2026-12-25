# (C) 2026 GoodData Corporation
"""Find a measure's figures put under a label that names another measure.

A chart titled "Total Sales Over Time" may plot Gross Profit only. A summary that takes its words
from the title writes "**Sales momentum weakened:** Gross Profit fell from $2.6 M to $2.4 M", and
the reader takes a Gross Profit drop for a sales drop, although every value is right. A judge
misses this often (it reads the measure name right after the label and calls the figures named),
so the text is checked in code for the two forms summaries were seen to use:

- a heading (bold, or a markdown `#` line) that names a label, not the measure, with the measure in
  the first sentence after it, on the same line or, for a headline on a line of its own, the next
  one: "**Sales momentum weakened:** Gross Profit fell ...";
- a clause whose subject is a label, then a colon or a spaced dash, then the measure opening the
  next clause: "Revenue fell each month: Gross Profit declined ...".

Only those two forms are read. Text that names a label and never the measure ("Sales improved each
month, reaching $250.2 K") is not seen, and neither is a measure written in another language than
its name here ("Bruttogewinn" for "Gross Profit"): list each form the text may use as its own measure.

A label matches as a whole word ("sales" does not find "Salesperson"); one ending with `*` matches
at the start of a word ("Umsatz*" finds "Umsatzverlauf"). A label right after a capitalized word
other than an article, or right before a capitalized word, is part of a name ("Net Sales", "Sales
Over Time", "Sales KPI Dashboard") and does not count: a summary may name another measure or the
chart. That also skips a Title Case heading ("**Weakening Sales Momentum:**", "**Sales Momentum
Weakened:**", "**Rückläufiger Umsatzverlauf:**"), a miss kept over flagging "**Net Sales fell 2.1%:**
Gross Profit ..." or "The Sales Over Time chart shows: Gross Profit ...". A clause or heading holding
its own figure ("net sales slipped 2%: Gross Profit fell", "15.8 million") is about that figure and
does not count either, and neither does a clause with a figure or a semicolon between it and the
measure's ("Revenue: $15.8 M, costs: Gross Profit fell"), a miss kept for a mislabel written that way.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from gooddata_eval.core.evaluators._text_utils import split_sentences

_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)[\s#]*$")
# A colon, or a dash with a space on each side: "July–September" and "$15.8 M—down 2.1%—" are no break.
_CLAUSE_BREAK = re.compile(r"[:：]|\s(?:[–—]|-{1,2})\s")
_WORD_BEFORE = re.compile(r"([^\W\d_][\w&-]*)\s+$")
_WORD_AFTER = re.compile(r"\w*\s+([^\W\d_])")
# A list marker opening the line a clause ending with a colon goes on: "- ", "* ", "1. ".
_LIST_MARKER = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
# "$15.8 M", "2.1%", "250,2 K", "15,8 Mio.", "15.8 million": a figure the clause states for its own label.
_FIGURE = re.compile(
    r"[$€£]\s?\d|(?<![^\W\d_])\d[\d.,]*\s?(?:%|[KkMB]\b|(?i:mio|mrd|tsd)\.|(?i:thousand|million|billion)\b)"
)
# Opening "The Sales trend" or "Der Umsatz", an article is no part of a name.
_ARTICLES = frozenset({"the", "a", "an", "der", "die", "das", "den", "dem", "des"})
# How far after a heading the measure may start ("**Sales:** The Gross Profit ..."), how long the
# label's clause may run before its colon or dash ("Revenue fell each month:"), and how far after that
# break the measure may start ("Der im Zeitverlauf gezeigte Gross Profit"). They must still flag
# every captured mislabel and pass every clean captured summary in the tests' fixture.
_AFTER_HEADING = 25
_LABEL_CLAUSE = 60
_AFTER_BREAK = 30


def _label_pattern(label: str) -> re.Pattern[str]:
    stem, end = (label[:-1], "") if label.endswith("*") else (label, r"(?!\w)")
    return re.compile(rf"(?<![\w-]){re.escape(stem)}{end}", re.IGNORECASE)


def _measure_pattern(measure: str) -> re.Pattern[str]:
    # German writes the name into compounds: "Gross-Profit-Trend", "September-Gross-Profit".
    spaced = r"[\s-]+".join(re.escape(word) for word in measure.split())
    return re.compile(rf"(?<!\w){spaced}(?!\w)", re.IGNORECASE)


def _abbreviations_of(measure: str) -> set[str]:
    """Words of the measure name that end with a dot ("Avg. Order Value"), so its name splits no sentence."""
    return {word[:-1].lower() for word in measure.split() if word.endswith(".")}


def _labels_in(text: str, patterns: Sequence[re.Pattern[str]]) -> list[re.Match[str]]:
    """Label matches in `text` that are not part of a name, one per position ("sales", "sales momentum")."""
    found: dict[int, re.Match[str]] = {}
    for pattern in patterns:
        for match in pattern.finditer(text):
            before = _WORD_BEFORE.search(text[: match.start()])
            if before is not None and before.group(1)[0].isupper() and before.group(1).lower() not in _ARTICLES:
                continue
            after = _WORD_AFTER.match(text, match.end())
            if after is not None and after.group(1).isupper():
                continue
            found.setdefault(match.start(), match)
    return [found[start] for start in sorted(found)]


def _plain(text: str) -> str:
    return _BOLD.sub(lambda m: m.group(1) or m.group(2), text)


def _headed(line: str) -> str:
    """The line with a markdown heading written as bold, so both read as headings."""
    heading = _MARKDOWN_HEADING.match(line)
    return f"**{heading.group(1)}**" if heading else line


def _label_clause(heading: str, after: str, before_measure: str) -> str:
    """What the label's clause says after the bold: "**Sales** fell 2%: Gross Profit" -> " fell 2%".

    A heading ending with a colon or dash, or on a line of its own, is the whole clause: a figure after
    it ("**Sales momentum weakened:** At $2.4 M, Gross Profit") is the measure's.
    """
    if heading.rstrip().endswith((":", "：", "–", "—", "-")) or not after.strip(" :：–—-"):
        return ""
    end = _CLAUSE_BREAK.search(before_measure)
    return before_measure[: end.start()] if end else before_measure


def _mislabels_of(text: str, measure: str, labels: Sequence[str]) -> list[str]:
    named = _measure_pattern(measure)
    patterns = [_label_pattern(label) for label in labels]
    abbreviations = _abbreviations_of(measure)

    def breaks_sentence(span: str) -> bool:
        return len(split_sentences(span, abbreviations)) > 1

    found: list[str] = []
    lines = [_headed(line) for line in text.splitlines()]
    for index, line in enumerate(lines):
        unflagged = line
        following = next((later for later in lines[index + 1 :] if later.strip()), "")
        for bold in _BOLD.finditer(line):
            heading = bold.group(1) or bold.group(2)
            if named.search(heading) or _FIGURE.search(heading) or not _labels_in(heading, patterns):
                continue
            # a headline on a line of its own, its colon outside the bold or not, is read with the line under it
            after = line[bold.end() :]
            rest = after if after.strip(" :：–—-") else after.rstrip() + " " + following.strip()
            figures = named.search(rest)
            if (
                figures
                and figures.start() <= _AFTER_HEADING
                and not _labels_in(rest[: figures.start()], patterns)
                and not _FIGURE.search(_label_clause(heading, after, rest[: figures.start()]))
                # "**Sales:** weakened 2.1%; Gross Profit fell" puts the measure in a clause of its own
                and ";" not in rest[: figures.start()]
                # the measure's first letter in view, so a break before it counts as one
                and not breaks_sentence(rest[: figures.start() + 1].replace("**", "").replace("__", ""))
            ):
                found.append(f"**{heading}**{rest[: figures.end()]}")
                # blanked, so the clause check below does not report the same heading again
                unflagged = unflagged[: bold.start()] + " " * len(bold.group(0)) + unflagged[bold.end() :]
        plain = _plain(unflagged).rstrip()
        own = len(plain)
        if plain.endswith((":", "：")):
            # "Sales momentum weakened:" over "- Gross Profit fell." reads as one clause
            plain += " " + _LIST_MARKER.sub("", _plain(following)).strip()
        offset = 0
        for sentence in split_sentences(plain, abbreviations):
            start, offset = offset, offset + len(sentence)
            for label in _labels_in(sentence, patterns):
                if start + label.start() >= own:
                    # the next line's own label: its line reports it
                    break
                after = sentence[label.end() :]
                figures = named.search(after)
                if not figures:
                    continue
                between = after[: figures.start()]
                breaks = list(_CLAUSE_BREAK.finditer(between))
                if (
                    breaks
                    and breaks[0].start() <= _LABEL_CLAUSE
                    and figures.start() - breaks[-1].end() <= _AFTER_BREAK
                    # no figure on the way: the label's clause states none of its own, and no other clause
                    # ("Revenue: $15.8 M, costs: Gross Profit"), or semicolon after the colon, comes first
                    and not _FIGURE.search(between)
                    and ";" not in between[breaks[0].start() :]
                    and not _labels_in(between, patterns)
                ):
                    found.append(sentence[label.start() : label.end() + figures.end()])
    return found


def measure_mislabels(text: str, measure_labels: Mapping[str, Sequence[str]]) -> list[str]:
    """Each place in `text` where a measure's figures sit under one of its forbidden labels.

    Args:
        text: The summary.
        measure_labels: Measure name as the text writes it -> labels that must not stand for it,
            e.g. `{"Gross Profit": ["sales", "revenue", "Umsatz*"]}`.

    Returns:
        The quoted heading or clause per hit, per measure, in line order; empty when none.
    """
    return [hit for measure, labels in measure_labels.items() for hit in _mislabels_of(text, measure, labels)]


def validate_measure_labels(prefix: str, measure_labels: Any) -> None:
    """Reject a `measure_labels` value the check cannot read.

    Raises:
        ValueError: not an object of distinct measure names to non-empty lists of distinct labels, a name
            or label with blanks around it, a `*` anywhere but at the end of a label, or a label that is
            part of its own measure name ("sales" for "Net Sales" cannot tell the measure's own name from
            a label standing for it).
    """
    shape = (
        f"{prefix}: measure_labels must map distinct measure names to lists of distinct labels, "
        "each without blanks around it and with `*` only at its end"
    )
    if not isinstance(measure_labels, dict) or not measure_labels:
        raise ValueError(shape)
    if len({measure.lower() for measure in measure_labels}) < len(measure_labels):
        raise ValueError(shape)
    for measure, labels in measure_labels.items():
        if (
            not measure.strip()
            or measure != measure.strip()
            or not isinstance(labels, list)
            or not labels
            or any(
                not isinstance(label, str)
                or not label.rstrip("*").strip()
                or label != label.strip()
                or "*" in label.rstrip("*")
                or label.count("*") > 1
                for label in labels
            )
            or len({label.lower() for label in labels}) < len(labels)
        ):
            raise ValueError(shape)
        if inside := [label for label in labels if label.rstrip("*").lower() in measure.lower()]:
            raise ValueError(f"{prefix}: measure_labels {inside} are part of the measure name '{measure}'")
