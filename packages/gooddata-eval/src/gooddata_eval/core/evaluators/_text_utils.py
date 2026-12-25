# (C) 2026 GoodData Corporation
"""Shared text helpers for text-answer evaluators: answer extraction, word and sentence counts."""

import re
from collections.abc import Collection

from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.models import ChatResult


def extract_text(chat_result: ChatResult) -> str:
    """Extract the agent's answer: prose plus any content-bearing non-text part."""
    return render_answer_text(chat_result)


# Scale words after a number, for the evaluators that read figures: "15.8 million", "2,1 Mrd.", "15 tis.".
SCALE_NAMES = r"thousand|million|billion|trillion|mn|bn|tisíc|tausend|millionen|milliarden|milion[uůy]?|miliard[ay]"
SCALE_ABBREVIATIONS = r"tis|tsd|mil|mio|mld|mrd"

# A terminator, any closing quotes or brackets, then whitespace before the next sentence.
_SENTENCE_BREAK = re.compile(r"[.!?]+[\"'”’»)\]]*\s+(?=\S)")
_SENTENCE_OPENERS = "\"'“‘„«(["


def count_words(text: str) -> int:
    """Words in `text`: whitespace-separated tokens holding a letter or digit, bold markers ignored."""
    return sum(1 for token in text.replace("**", " ").split() if any(ch.isalnum() for ch in token))


def count_sentences(text: str, abbreviations: Collection[str]) -> int:
    """Sentences in `text`; a break needs the next sentence to open with a capital, digit or quote.

    That keeps "vs. last" or "např. v" from splitting one sentence in two. A terminator right
    after a token in `abbreviations` (lowercase, without its final dot: "vs", "e.g") is no
    break either. Each evaluator passes its own list, so tuning one cannot move another's verdicts.
    """
    plain = text.replace("**", "").strip()
    return len(split_sentences(plain, abbreviations)) if plain else 0


def split_sentences(text: str, abbreviations: Collection[str]) -> list[str]:
    """`text` cut at the sentence breaks `count_sentences` counts; the pieces keep their own spacing."""
    pieces = []
    start = 0
    for match in _SENTENCE_BREAK.finditer(text):
        nxt = text[match.end()]
        token = (text[: match.start()].rsplit(maxsplit=1) or [""])[-1].lstrip("\"'“‘„«([").lower()
        if token in abbreviations:
            continue
        if nxt.isupper() or nxt.isdigit() or nxt in _SENTENCE_OPENERS:
            pieces.append(text[start : match.end()])
            start = match.end()
    return [*pieces, text[start:]]
