# (C) 2026 GoodData Corporation. All rights reserved.
"""Whether a forecast answer names a value the forecast predicted.

``execute_forecast`` returns parallel lists in ``data``: ``attribute`` names the period, ``origin``
holds the actual values and ``prediction`` the forecast. The forecast line starts from the last
actual value: a row that repeats the last actual period, with that value as its prediction and
both bounds. The periods after it carry a prediction only, and those are the values a grounded
answer names. ``data.points`` holds the same rows but keeps only the oldest ``max_points`` of them,
so a long history can leave every prediction out of it.

The answer is read as text. A number counts as a value when the value rounds to it at the last
digit the answer wrote: ``5.54M`` names 5,541,967.50, ``5.5 million`` too, ``5.55M`` does not,
and ``6M`` names nothing because one digit agrees with too many values. Both the English and the Czech way of writing a
number are read (``1,234.5`` and ``1 234,5``), and a percentage also matches a ratio
(``48.1%`` names 0.481).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

# A number of one digit agrees with too many values to name one.
_MIN_DIGITS = 2
# How many predicted values a detail lists.
_LISTED = 5
_SCALES = {
    "k": 1e3,
    "thousand": 1e3,
    "thousands": 1e3,
    "tis": 1e3,
    "tisíc": 1e3,
    "tisíce": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "mil": 1e6,
    "mln": 1e6,
    "million": 1e6,
    "millions": 1e6,
    "milion": 1e6,
    "milionu": 1e6,
    "miliony": 1e6,
    "milionů": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
    "billions": 1e9,
    "bln": 1e9,
    "mld": 1e9,
    "miliard": 1e9,
    "miliarda": 1e9,
    "miliardu": 1e9,
    "miliardy": 1e9,
}
_GROUP_SPACES = "   "
# A grouped number (5,541,967.50 or 5 541 967,50), else a plain one (193, 5.54, 1,5).
_NUMBER = re.compile(
    rf"(?<![\w.,])(?P<num>\d{{1,3}}(?:[,.{_GROUP_SPACES}]\d{{3}})+(?:[.,]\d+)?(?!\d)|\d+(?:[.,]\d+)?(?!\d))"
    r"(?:\s?(?P<pct>%)|\s?(?P<word>[^\W\d_]+))?"
)
# A date or a timestamp: 2025-10, 2025-10-17, 2025-10-17T14:30:00Z, 2025-10-17 14:30+02:00.
_ISO_DATE = re.compile(
    r"\b\d{4}-\d{2}(?:-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?)?(?![\d:])"
)
_MONTHS = (
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august"
    r"|september|october|november|december|ledna|února|března|dubna|května|června|července|srpna|září|října"
    r"|listopadu|prosince|leden|únor|březen|duben|květen|červen|červenec|srpen|říjen|listopad|prosinec)"
)
# A date written with a month name: "October 17, 2025", "17. října 2025", "October 2025". Its day and
# year are not values, whatever follows them.
_WRITTEN_DATE = re.compile(
    # A day is one or two digits that no group or decimal follows: "October 5,541,967.50" is a value.
    rf"\b{_MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b(?![.,]\d)(?:,?\s+\d{{4}}\b)?"
    rf"|(?<![\d.,])\d{{1,2}}\.?\s+{_MONTHS}\b(?:\s+\d{{4}}\b)?"
    rf"|\b{_MONTHS}\.?\s+\d{{4}}\b",
    re.IGNORECASE,
)
_YEAR = re.compile(r"(?:19|20)\d\d")
# A bare year is a date only after one of these words: "2045 orders" is a value, "October 2025" is not.
# Words that may follow a year in a date ("in 2025 Q4", "2025 rok"), which leave it a date.
_DATE_WORD = re.compile(r"q[1-4]|h[12]|fy|year|years|rok|roku|roce|and|a|to|do", re.IGNORECASE)
# A year followed by one of these is a period, whatever precedes it. The word reader stops at a digit,
# so "2025 Q4" gives "q".
_PERIOD_AFTER_YEAR = re.compile(r"q|h|q[1-4]|h[12]|fy", re.IGNORECASE)
_BEFORE_YEAR = re.compile(
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august"
    r"|september|october|november|december|q[1-4]|h[12]|fy|in|of|year|since|until|through|to|from|by|and"
    r"|ledna|února|března|dubna|května|června|července|srpna|září|října|listopadu|prosince|leden|únor|březen"
    r"|duben|květen|červen|červenec|srpen|říjen|listopad|prosinec|v|roce|rok|roku|od|do|a)\.?,?\s*$",
    re.IGNORECASE,
)
# A date written in numbers: 17. 10. 2025, 17. 10., 17.10.2025, 10/17/2025. Without the space or the
# year, "48.1." would be a value at the end of a sentence.
_NUMERIC_DATE = re.compile(
    r"(?<![\d.,])(?:\d{1,2}\.\s\d{1,2}\.(?:\s?\d{4}\b)?|\d{1,2}\.\d{1,2}\.\d{4}\b)|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
)
# A number followed by one of these counts periods, as in "the next 14 days": the horizon, not a value.
_SPAN_WORD = re.compile(
    r"days?|weeks?|months?|quarters?|years?|periods?|den|dny|dní|dnů|týden|týdny|týdnů|měsíc|měsíce|měsíců"
    r"|čtvrtletí|roky|let|období",
    re.IGNORECASE,
)
# What follows a confidence level: "95% confidence", "95 % CI", "interval spolehlivosti 95 %" is not.
_CONFIDENCE_AFTER = re.compile(r"\s?%?\s*(?:confidence|ci\b|prediction interval|spolehlivost)", re.IGNORECASE)
# English: comma or space groups, dot decimals. Czech: dot or space groups, comma decimals.
_READINGS = (
    (re.compile(rf"\d{{1,3}}(?:[,{_GROUP_SPACES}]\d{{3}})*(?:\.\d+)?|\d+(?:\.\d+)?"), f",{_GROUP_SPACES}", "."),
    (re.compile(rf"\d{{1,3}}(?:[.{_GROUP_SPACES}]\d{{3}})*(?:,\d+)?|\d+(?:,\d+)?"), f".{_GROUP_SPACES}", ","),
)


@dataclass(frozen=True)
class _Number:
    text: str
    value: float
    # The place of the last digit written, scaled: 0.01 for "5.54", 10,000 for "5.54M".
    unit: float
    percent: bool


def _readings(token: str) -> list[tuple[float, float, int]]:
    """(value, unit of the last significant digit, significant digits) for each way the token can be read.

    The zeros that end a whole number are rounding: "5,540,000" is written to the ten thousand, so
    its unit is 10,000 and it has three significant digits.
    """
    out: list[tuple[float, float, int]] = []
    for pattern, groups, decimal in _READINGS:
        if not pattern.fullmatch(token):
            continue
        plain = token.translate({ord(c): None for c in groups}).replace(decimal, ".")
        whole, _, fraction = plain.partition(".")
        if fraction:
            unit = 10.0 ** -len(fraction)
            significant = len((whole + fraction).lstrip("0"))
        else:
            trailing = len(whole) - len(whole.rstrip("0"))
            unit = 10.0**trailing
            significant = len(whole.strip("0"))
        reading = (float(plain), unit, significant)
        if reading not in out:
            out.append(reading)
    return out


def answer_numbers(text: str) -> list[_Number]:
    """The numbers an answer writes, each in every reading it allows.

    Left out: dates (2025-10, October 17, 17. 10. 2025, October 2025, a year after a preposition such
    as "in 2025"), a span of time ("the next 14 days"), a confidence level ("95% confidence") and
    numbers of one significant digit.
    """
    numbers: list[_Number] = []
    text = _NUMERIC_DATE.sub(" ", _WRITTEN_DATE.sub(" ", _ISO_DATE.sub(" ", text)))
    for match in _NUMBER.finditer(text):
        token = match.group("num")
        word = (match.group("word") or "").casefold()
        scale = _SCALES.get(word, 1.0)
        percent = match.group("pct") is not None
        before = text[max(0, match.start() - 16) : match.start()]
        # "rise to 2045 orders" names a count: a year-like number followed by a noun is a value.
        counted = bool(word) and not _DATE_WORD.fullmatch(word)
        dated = bool(_PERIOD_AFTER_YEAR.fullmatch(word)) or (bool(_BEFORE_YEAR.search(before)) and not counted)
        if scale == 1.0 and not percent and _YEAR.fullmatch(token) and dated:
            continue
        if scale == 1.0 and not percent and _SPAN_WORD.fullmatch(word):
            continue
        if _CONFIDENCE_AFTER.match(text, match.end("pct") if percent else match.end("num")):
            continue
        written = match.group(0).strip() if scale != 1.0 or percent else token
        numbers.extend(
            _Number(written, value * scale, unit * scale, percent)
            for value, unit, significant in _readings(token)
            if significant >= _MIN_DIGITS
        )
    return numbers


def _agrees(number: _Number, value: float) -> bool:
    """Whether the number is the value rounded to the number's last digit (signs aside)."""
    targets = (abs(value), abs(value) * 100) if number.percent else (abs(value),)
    return any(abs(number.value - t) <= number.unit / 2 * (1 + 1e-9) for t in targets)


def _numbers_of(data: dict[str, Any], key: str) -> list[Any]:
    values = data.get(key)
    return values if isinstance(values, list) else []


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:  # an int too large for a float
        return None
    return number if math.isfinite(number) else None


def forecast_values(execute_result: Any) -> dict[str, list[float]]:
    """The predicted values after the last actual period, their bounds, and the starting point.

    ``predicted`` and ``bounds`` are the periods the forecast adds; ``anchor`` is the prediction
    the last actual period carries, which the line starts from and which is not a forecast.
    """
    data = execute_result.get("data") if isinstance(execute_result, dict) else None
    if not isinstance(data, dict):
        return {"predicted": [], "bounds": [], "anchor": []}
    attribute = _numbers_of(data, "attribute")
    origin = _numbers_of(data, "origin")
    prediction = _numbers_of(data, "prediction")
    lower = _numbers_of(data, "lower_bound")
    upper = _numbers_of(data, "upper_bound")

    def at(values: list[Any], index: int) -> Any:
        return values[index] if index < len(values) else None

    actual_periods = {
        period
        for index, period in enumerate(attribute)
        if isinstance(period, str) and _finite(at(origin, index)) is not None
    }
    predicted: list[float] = []
    bounds: list[float] = []
    anchor: list[float] = []
    for index, raw in enumerate(prediction):
        value = _finite(raw)
        if value is None:
            continue
        # The starting point repeats the last actual period, as a row of its own or on the actual
        # row. Without periods to compare, it is the first predicted row when its interval has no
        # width: a flat series has rows of no width after it too, and those are forecasts.
        period = at(attribute, index)
        starts_line = (
            _finite(at(origin, index)) is not None
            or (isinstance(period, str) and period in actual_periods)
            or (
                not actual_periods
                and not predicted
                and not anchor
                and _finite(at(lower, index)) == value == _finite(at(upper, index))
            )
        )
        if starts_line:
            anchor.append(value)
            continue
        predicted.append(value)
        for side in (lower, upper):
            bound = _finite(at(side, index))
            if bound is not None:
                bounds.append(bound)
    return {"predicted": predicted, "bounds": bounds, "anchor": anchor}


def _named(numbers: list[_Number], values: list[float]) -> list[str]:
    return list(dict.fromkeys(n.text for n in numbers if any(_agrees(n, v) for v in values)))


def check_answer_grounded(execute_result: Any, answer: str) -> tuple[bool, dict[str, Any]]:
    """Whether the answer names a value the forecast predicted for a period after the actuals.

    The bounds and the starting point are reported but not required: an answer may leave the
    interval out, and may mention the last actual value as context.
    """
    if not (isinstance(execute_result, dict) and execute_result.get("success") is True):
        return False, {"reason": "no forecast ran"}
    values = forecast_values(execute_result)
    if not values["predicted"]:
        return False, {"reason": "the forecast returned no predicted value"}
    numbers = answer_numbers(answer)
    named = _named(numbers, values["predicted"])
    return bool(named), {
        "predicted": values["predicted"][:_LISTED],
        "named": named,
        "bounds_named": _named(numbers, values["bounds"]),
        "anchor_named": _named(numbers, values["anchor"]),
    }
