# (C) 2026 GoodData Corporation
"""Checks of an item's raw `expected_output` that the `validate_item` of several kinds share."""

import math
from typing import Any

from gooddata_eval.core.models import DatasetItem

_CRITERIA_KEYS = ("must_include", "must_not_include", "rubric")


def require_expectation(item: DatasetItem, *, envelope: str | None = None) -> Any:
    """The item's `expected_output`, for a kind whose judge reads it as text whatever its type.

    Args:
        item: The item to check.
        envelope: The input field the Langfuse loader also reads from `expected_output`; it states no check.

    Raises:
        ValueError: It is null, a blank string, or an empty object or list: the judge would grade
            the answer against the word "None", or the item states nothing to check in it.
    """
    expected = item.expected_output
    # `test_kind` only routes the item (langfuse_source).
    stated = (
        {k: v for k, v in expected.items() if k not in ("test_kind", envelope)}
        if isinstance(expected, dict)
        else expected
    )
    if stated is None or stated in ({}, []) or (isinstance(stated, str) and not stated.strip()):
        raise ValueError(f"expected_output is empty ({expected!r}): it states nothing to check in the answer")
    return expected


def require_object(item: DatasetItem) -> dict[str, Any]:
    """The item's `expected_output`, for a kind that reads named keys from it.

    Null and `{}` get the same answer on purpose: a Langfuse item stored with `{}` loads as null.

    Raises:
        ValueError: It is empty, or not an object, which a run would replace with an empty one.
    """
    require_expectation(item)
    return require_object_type(item)


def require_criteria(expected: dict[str, Any], *, flags: tuple[str, ...], envelope: str, no_judge_flag: str) -> None:
    """Check the rubric keys of an expectation whose judge scores each criterion on its own.

    Args:
        expected: The item's `expected_output`.
        flags: The keys that hold true or false.
        envelope: The input field the Langfuse loader also reads from `expected_output`.
        no_judge_flag: The flag that, when true, settles the item before the judge and the format checks.

    Raises:
        ValueError: An unknown key, criteria that are not a list of non-blank strings, a flag that is
            neither a boolean nor null, or criteria or a format next to a `no_judge_flag` that is true.
    """
    known = {*_CRITERIA_KEYS, *flags, "format"}
    if unknown := sorted(set(expected) - known - {"test_kind", envelope}):
        raise ValueError(f"unknown expected_output key(s) {unknown}; known: {sorted(known)}")
    for key in _CRITERIA_KEYS:
        criteria = expected.get(key, [])
        if not isinstance(criteria, list) or not all(isinstance(c, str) and c.strip() for c in criteria):
            raise ValueError(f"{key} must be a JSON array of non-blank strings, got {criteria!r}")
    for key in flags:
        # A run reads any other value as unset; only null can mean that.
        if expected.get(key) is not None and not isinstance(expected[key], bool):
            raise ValueError(f"{key} must be true or false, got {expected[key]!r}")
    if expected.get(no_judge_flag) is True and (
        stated := [key for key in (*_CRITERIA_KEYS, "format") if expected.get(key)]
    ):
        raise ValueError(f"{no_judge_flag}: true settles the item on its own, so {stated} would never be checked")


def refuse_blank_criteria(expected: dict[str, Any], where: str = "expected_output") -> None:
    """Refuse a blank criterion of a kind that takes a string or a list, and drops a blank one.

    Raises:
        ValueError: A criterion is blank.
    """
    for key in _CRITERIA_KEYS:
        criteria = expected.get(key) if expected.get(key) is not None else []
        if any(not str(c).strip() for c in (criteria if isinstance(criteria, list) else [criteria])):
            raise ValueError(f"{where}: {key} holds a blank criterion, which would never be checked")


def refuse_padded_keys(expected: dict[str, Any]) -> None:
    """Refuse a key with a space before or after its name: a run never finds it.

    Raises:
        ValueError: Such a key holds a value; a null one states nothing.
    """
    for key, value in expected.items():
        if value is not None and str(key) != str(key).strip():
            raise ValueError(f"nothing reads the key {key!r}: it has a space before or after its name")


def is_number(value: object) -> bool:
    """Whether a threshold of an item can be compared: a finite number, or a string that holds one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        return math.isfinite(float(value))
    except (ValueError, OverflowError):
        return False


def require_object_type(item: DatasetItem) -> dict[str, Any]:
    """The item's `expected_output`, which may be `{}` for a kind that has default checks.

    Raises:
        ValueError: It is not an object.
    """
    expected = item.expected_output
    if not isinstance(expected, dict):
        raise ValueError(f"expected_output must be an object, got {type(expected).__name__}")
    return expected
