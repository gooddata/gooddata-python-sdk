# (C) 2026 GoodData Corporation. All rights reserved.
"""Whether a KDA answer, and the suggestions after it, name the drivers the analysis returned.

The execute tool returns ``data.significant_drivers``: one row per attribute value, with its own
``delta`` between the periods. The answer is read as text, so a driver counts as named when its
value appears as a whole word, plural allowed. Two kinds of value are skipped: a date, which the
answer writes as "July 19" where the driver says "2025-07-19", and a value shorter than three
characters, which matches ordinary words ("A", "No", "1").
"""

from __future__ import annotations

import re
from typing import Any

# How many of the largest drivers a failed check reports.
_TOP_DRIVERS = 5
_MIN_VALUE_CHARS = 3
_DATE_VALUE = re.compile(
    r"^\d{4}-\d{1,2}(-\d{1,2})?([ T]\d{1,2}(:\d{2}){0,2}(\.\d+)?(Z|[+-]\d{2}(:?\d{2})?)?)?$", re.IGNORECASE
)
# "10,769" is the same number as "10769". A plain space is not a separator: "2024 100 stores" is two numbers.
_THOUSANDS = re.compile(r"(?<=\d)[,  ](?=\d{3}(?!\d))")
_NUMBER = re.compile(r"\d+(\.\d+)?")


def _normalized(text: str) -> str:
    return " ".join(_THOUSANDS.sub("", text).casefold().split())


def _value_text(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    raw = str(value).strip()
    if _DATE_VALUE.match(raw):
        return None
    text = _normalized(raw)
    return text if len(text) >= _MIN_VALUE_CHARS else None


def _drivers(execute_result: Any) -> list[dict[str, Any]]:
    data = execute_result.get("data") if isinstance(execute_result, dict) else None
    drivers = data.get("significant_drivers") if isinstance(data, dict) else None
    return [d for d in drivers if isinstance(d, dict)] if isinstance(drivers, list) else []


def _delta(driver: dict[str, Any]) -> float:
    delta = driver.get("delta")
    if isinstance(delta, bool) or not isinstance(delta, int | float):
        return 0.0
    return abs(float(delta))


def _ran(execute_result: Any) -> bool:
    return isinstance(execute_result, dict) and execute_result.get("success") is True


def driver_values(execute_result: Any, limit: int | None = None) -> list[str]:
    """The driver values an answer can name, largest change first, without repeats."""
    ranked = sorted(_drivers(execute_result), key=_delta, reverse=True)
    values = list(dict.fromkeys(v for v in (_value_text(d.get("value")) for d in ranked) if v))
    return values if limit is None else values[:limit]


def _value_pattern(value: str) -> str:
    """A whole number never matches inside a decimal; a word matches its plural, "y" also as "ies"."""
    if _NUMBER.fullmatch(value):
        return rf"(?<![\w.]){re.escape(value)}(?!\w|[.,]\d)"
    if len(value) > 1 and value.endswith("y") and value[-2] not in "aeiou":
        return rf"(?<!\w){re.escape(value[:-1])}(?:y|ies)(?!\w)"
    return rf"(?<!\w){re.escape(value)}(?:e?s)?(?!\w)"


def named_values(text: str, values: list[str]) -> list[str]:
    """The values that appear in ``text`` as whole words, singular or plural."""
    haystack = _normalized(text)
    return [v for v in values if re.search(_value_pattern(v), haystack)]


def check_answer_grounded(execute_result: Any, answer: str) -> tuple[bool, dict[str, Any]]:
    """Whether the answer names a driver the analysis returned.

    Any driver counts, not only the largest: a question about regions is answered with the region
    drivers, which need not be the largest ones. An analysis that ran and returned no driver to
    name passes; a run with no analysis does not.
    """
    if not _ran(execute_result):
        return False, {"reason": "no analysis ran"}
    values = driver_values(execute_result)
    if not values:
        return True, {"top_drivers": []}
    named = named_values(answer, values)
    return bool(named), {"top_drivers": values[:_TOP_DRIVERS], "named": named}


def suggested_actions(suggestions: Any) -> list[dict[str, Any]]:
    """The suggested actions, [] when there are none.

    Raises:
        ValueError: The suggestions have a shape this check cannot read.
    """
    if suggestions is None:
        return []
    actions = suggestions.get("actions") if isinstance(suggestions, dict) else suggestions
    if actions is None:
        return []
    if not isinstance(actions, list) or not all(isinstance(a, dict) for a in actions):
        raise ValueError(f"unreadable suggestion actions {actions!r}")
    return actions


def check_suggestions_name_driver(execute_result: Any, answer: str, suggestions: Any) -> tuple[bool, dict[str, Any]]:
    """Whether the first suggested action names a driver the answer named.

    True when there are no actions, or the answer names no driver: the rule binds only an answer
    that highlights drivers by name. False when no analysis ran.

    Raises:
        ValueError: The suggestions have a shape this check cannot read.
    """
    actions = suggested_actions(suggestions)
    if not _ran(execute_result):
        return False, {"reason": "no analysis ran"}
    if not actions:
        return True, {"first_action": None}
    first = actions[0]
    in_answer = named_values(answer, driver_values(execute_result))
    if not in_answer:
        return True, {"first_action": first, "drivers_in_answer": []}
    action_text = f"{first.get('query') or ''} {first.get('label') or ''}"
    named = named_values(action_text, in_answer)
    return bool(named), {"first_action": first, "drivers_in_answer": in_answer, "named": named}


def suggestions_from_turn(items: list[dict[str, Any]], turn: int) -> Any:
    """The suggestions of the last turn from user turn ``turn`` (0-based) on, None when that turn has none.

    A later user message starts a new turn: the suggestions of an earlier turn are not the last turn's.
    """
    users = 0
    latest: Any = None
    for item in items:
        role = item.get("role") if isinstance(item, dict) else None
        if role == "user":
            users += 1
            latest = None
            continue
        if role != "assistant" or users <= turn:
            continue
        content = item.get("content")
        if isinstance(content, dict) and content.get("suggestions") is not None:
            latest = content["suggestions"]
    return latest
