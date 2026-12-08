# (C) 2026 GoodData Corporation
"""The values a chart in an answer shows, as read for an evaluator."""

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class ChartValue:
    """One cell of a chart: its column title and value, and the number format the UI shows a raw number in.

    ``value`` is a raw number, a display string (an attribute value, or a number already formatted), or
    None for an empty cell. ``is_attribute`` tells an empty attribute value apart from a metric with no
    data.
    """

    title: str
    value: float | str | None
    format: str | None = None
    is_attribute: bool = False


@dataclass(frozen=True)
class ChartReading:
    """The rows a chart shows, or why they are not given.

    ``rows`` holds every row of the chart, or none when ``total_rows`` is more than were read. ``source``
    says who executed the chart: the agent during the conversation, or the eval for the judge.
    ``skipped`` is why the chart was not executed at all; ``error`` why its execution failed.
    """

    rows: list[list[ChartValue]] = field(default_factory=list)
    total_rows: int | None = None
    source: Literal["eval", "agent"] = "eval"
    skipped: str | None = None
    error: str | None = None
