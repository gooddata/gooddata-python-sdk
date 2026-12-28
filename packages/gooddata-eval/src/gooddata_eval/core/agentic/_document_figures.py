# (C) 2026 GoodData Corporation. All rights reserved.
"""``reply_figures_in_scope``: the figures of an answer about the open document are the document's own.

The open document shows each chart under its filters and its period. An answer that quotes a chart's
value computed without them (all time, or every value of a filtered attribute) reads right and is wrong
for that document. The values are executed once per item, before the chat:

- in scope: every chart of a visible content page, with the document's attribute filters and its
  period on the chart's own date dataset (none for a chart that ignores the period), as totals and as
  the rows the chart splits into
- out of scope: the same charts without the filters, without the period, and without either

Each figure is compared with the nearest value of both pools. A figure is in scope when its nearest
in-scope value is within the reader's tolerance (at most 10% for a whole amount) and either rounds to it
as written or is no farther than the nearest out-of-scope one; a value in both pools is in scope. It is out of scope only when it is written with at least
``_ATTRIBUTABLE_DIGITS`` significant digits (``_ATTRIBUTABLE_PERCENT_DIGITS`` for a percentage) and an out-of-scope value lies within half of its last
written digit: a figure written to fewer digits matches some value of a long split by chance, so it is
unmatched, as is any figure in neither pool (a difference, an average). A bound ("over $10.2M") is never
in scope, and out of scope on the same terms. A bare whole number under 1000 (no currency sign, unit
symbol, separator or decimals) is a count, a day or a position, and a year is a year: neither is
compared. A percentage is compared with shares (a fraction times 100). The check fails on any
out-of-scope figure, and on an answer with no in-scope figure at all, which would pass it without
quoting the document.

Limits: a derived figure written to three or more digits can still land on a value of a long unfiltered
split by chance and fail: on the captured "Texas Sales 2025" values, a quarter to a third of the
differences, averages and sums of two in-scope amounts written as "$X.XK", and about one whole
percentage in fourteen. A chart's own saved filters are
not applied, on either side, so a figure such a chart shows reads as
unmatched, and an answer quoting only such charts fails for quoting no in-scope value. Another period than
the document's is not executed: a figure of it is unmatched unless a split by date returned it. Only
charts whose measures are metrics can be executed; a fact with an aggregation, a measure filter or a
derived measure stops the item before the chat. The values are the admin's, so an item cannot also run as
another user, who may see other data. Long splits are read up to ``_ROW_LIMIT`` rows each. A chart widget names its
chart by id, as aac-v2 writes it; one written as ``{"identifier": ...}`` is no chart here.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from gooddata_eval.core._retry import is_retryable_request_error, retry_transient
from gooddata_eval.core.agentic._afm_execution import execute_with_response, fetch_result
from gooddata_eval.core.agentic._filters import selection_of
from gooddata_eval.core.evaluators.chat_summary_figures import extract_figures
from gooddata_eval.core.models import WidgetExecution

EXPECTATION_KEY = "reply_figures_in_scope"
SCORE_NAME = "document_reply_figures_in_scope"

# A saved chart's measure definition -> the AFM key it executes under. A derived measure (arithmetic,
# period over period) is stored in another shape than the execution takes, so it is not executed.
_AFM_MEASURE_KEYS = {"measureDefinition": "measure", "inlineDefinition": "inline"}
# AaC names WEEK_US what the execution names WEEK; every other granularity keeps its name. The same pair as
# ``CONVERTOR_GRANULARITY_FIXES``, kept apart: that one works around a convertor bug and goes when it is fixed,
# while a document period is AaC written by the user, translated here, so this one stays.
_AFM_GRANULARITY = {"WEEK_US": "WEEK"}
# The relative granularities a document period writes that the execution takes as they are (fiscal ones need the
# workspace's fiscal settings, which the check does not read).
_RELATIVE_GRANULARITIES = frozenset({"DAY", "WEEK_US", "MONTH", "QUARTER", "YEAR"})
# A bare whole number below this is a count, a day of the month or a position, not a value of the data.
_COUNT_LIMIT = 1000
# Fewer significant digits than this cannot tell an out-of-scope value from a chance match in a long split.
# Shares lie between 0 and 1, so few of them are near a percentage: two digits are enough there.
_ATTRIBUTABLE_DIGITS = 3
_ATTRIBUTABLE_PERCENT_DIGITS = 2
_NUMBER = re.compile(r"\d[\d,.\s\u2019']*\d|\d")
_DECIMAL_COMMA_TAIL = re.compile(r"\d,\d{1,2}$")
_PERCENT_UNIT = re.compile(r"%|\bper\s*cent\b|\bpp\b|\bpercentage\s+points?\b", re.IGNORECASE)
_LABEL_PREFIX = "label/"
_ROW_LIMIT = 1000
_MEASURE_LIMIT = 50
_HTTP_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class _Chart:
    visualization_id: str
    # The date dataset the document's period applies on; None for a chart that ignores the period.
    date: str | None


@dataclass
class DocumentValues:
    """The values the open document shows (in scope) and the same charts' values outside its scope."""

    in_scope: list[float] = field(default_factory=list)
    out_of_scope: list[float] = field(default_factory=list)
    # Every row label the splits returned: a label with digits ("2025-03") is no figure of the answer.
    labels: list[str] = field(default_factory=list)


def _visible_charts(definition: dict) -> list[_Chart]:
    """Each chart widget of a visible content page that names its chart by id, in document order; a chart placed twice
    is kept once per date."""
    content = definition.get("content")
    container = content if isinstance(content, dict) else definition
    pages = container.get("pages")
    charts: list[_Chart] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            visualization = node.get("visualization")
            if node.get("type") == "visualization" and isinstance(visualization, str):
                date = None if node.get("ignore_document_period") is True else node.get("date")
                charts.append(_Chart(visualization, date if isinstance(date, str) else None))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for page in pages if isinstance(pages, list) else []:
        if isinstance(page, dict) and page.get("visible") is not False and (page.get("kind") or "content") == "content":
            walk(page.get("layout"))
    return list(dict.fromkeys(charts))


def _attribute_filters(definition: dict) -> list[dict]:
    """The document's attribute filters as AFM filters; one that selects everything adds none."""
    content = definition.get("content")
    filters = (content if isinstance(content, dict) else definition).get("filters") or {}
    afm: list[dict] = []
    for entry in filters.values():
        selection = selection_of(entry)
        label = {"identifier": {"id": entry["using"].removeprefix(_LABEL_PREFIX), "type": "label"}}
        if selection is not None and selection[0] == "include":
            afm.append({"positiveAttributeFilter": {"label": label, "in": {"values": selection[1]}}})
        elif selection is not None:
            afm.append({"negativeAttributeFilter": {"label": label, "notIn": {"values": selection[1]}}})
    return afm


def _period_filter(period: dict, date: str) -> dict:
    dataset = {"identifier": {"id": date, "type": "dataset"}}
    if "granularity" in period:
        granularity = _AFM_GRANULARITY.get(period["granularity"], period["granularity"])
        return {
            "relativeDateFilter": {
                "dataset": dataset,
                "granularity": granularity,
                "from": period["from"],
                "to": period["to"],
            }
        }
    return {"absoluteDateFilter": {"dataset": dataset, "from": period["from"], "to": period["to"]}}


def validate_reply_figures_key(expected_output: dict) -> None:
    """Reject a ``reply_figures_in_scope`` that is not ``true`` or sits on an item that drafts.

    Raises:
        ValueError: the key is not ``true``, or the item does not expect the turn to make no draft.
    """
    if expected_output[EXPECTATION_KEY] is not True:
        raise ValueError(f"{EXPECTATION_KEY} must be true when stated, got {expected_output[EXPECTATION_KEY]!r}")
    if expected_output.get("expects_no_draft") is not True:
        raise ValueError(f"{EXPECTATION_KEY} grades an answer about the open document, so it needs expects_no_draft")
    if "run_as" in expected_output:
        raise ValueError(
            f"{EXPECTATION_KEY} values are executed as the admin; a run_as user may see other data, so the two "
            "cannot be combined"
        )


def validate_reply_figures_document(user_context: dict | None) -> None:
    """Reject an open document the check could not execute, or whose values could not fall out of its scope.

    Raises:
        ValueError: the open document is missing, not aac-v2, or shows no chart; it has neither a
            filter nor a period; or it holds a filter or period the check cannot execute.
    """
    view = (user_context or {}).get("view")
    document = view.get("document") if isinstance(view, dict) else None
    definition = document.get("definition") if isinstance(document, dict) else None
    if not isinstance(definition, dict) or definition.get("version") != "2":
        raise ValueError(f"{EXPECTATION_KEY} needs the open document's aac-v2 definition in user_context")
    if not _visible_charts(definition):
        raise ValueError(
            f"{EXPECTATION_KEY} needs an open document with a chart on a visible content page, named by its id as "
            "aac-v2 writes it"
        )
    content = definition.get("content")
    filters = (content if isinstance(content, dict) else definition).get("filters")
    filters = {} if filters is None else filters
    if not isinstance(filters, dict):
        raise ValueError(f"{EXPECTATION_KEY} reads the open document's filters as an object, got {filters!r}")
    for filter_id, entry in filters.items():
        using = entry.get("using") if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict)
            or entry.get("type") != "attribute_filter"
            or not isinstance(using, str)
            or not using.startswith(_LABEL_PREFIX)
        ):
            raise ValueError(
                f"{EXPECTATION_KEY} executes attribute filters on a label only; filter {filter_id!r} is {entry!r}"
            )
        state = entry.get("state")
        # Any other key would read as "every value" and drop the filter from both sides.
        if state is not None and (
            not isinstance(state, dict)
            or not set(state) <= {"include", "exclude"}
            or not all(isinstance(values, list) for values in state.values())
        ):
            raise ValueError(
                f"{EXPECTATION_KEY} reads a filter state of 'include' or 'exclude' lists; filter {filter_id!r} has {state!r}"
            )
    period = definition.get("period")
    if period is not None and not _executable_period(period):
        raise ValueError(
            f"{EXPECTATION_KEY} executes an absolute period or a relative one of {sorted(_RELATIVE_GRANULARITIES)} "
            f"with whole-number offsets, got {period!r}"
        )
    if not _attribute_filters(definition) and not isinstance(period, dict):
        raise ValueError(
            f"{EXPECTATION_KEY} needs an open document with a filter or a period: without either, "
            "no value is out of its scope"
        )


def _executable_period(period: Any) -> bool:
    if not isinstance(period, dict):
        return False
    if "granularity" in period:
        return (
            period["granularity"] in _RELATIVE_GRANULARITIES
            and set(period) == {"granularity", "from", "to"}
            and all(isinstance(period[b], int) and not isinstance(period[b], bool) for b in ("from", "to"))
        )
    return set(period) == {"from", "to"} and all(isinstance(period[b], str) and period[b] for b in ("from", "to"))


def _chart_execution(client: httpx.Client, workspace_id: str, visualization_id: str) -> tuple[list[dict], list[dict]]:
    """The chart's measures and attributes as AFM, read from the saved chart.

    Raises:
        httpx.HTTPError: the chart could not be read.
        ValueError: it holds a measure kind the check cannot execute.
    """

    def _get() -> httpx.Response:
        response = client.get(f"/api/v1/entities/workspaces/{workspace_id}/visualizationObjects/{visualization_id}")
        response.raise_for_status()
        return response

    buckets = retry_transient(_get, is_retryable=is_retryable_request_error).json()["data"]["attributes"]["content"][
        "buckets"
    ]
    measures: list[dict] = []
    attributes: list[dict] = []
    for bucket in buckets:
        for item in bucket.get("items") or []:
            if "measure" in item:
                ((kind, body),) = item["measure"]["definition"].items()
                if kind not in _AFM_MEASURE_KEYS:
                    raise ValueError(f"chart {visualization_id!r} has a measure of kind {kind!r}, not executable here")
                unsupported = _unsupported_measure(body) if kind == "measureDefinition" else None
                if unsupported:
                    raise ValueError(
                        f"chart {visualization_id!r} has a measure with {unsupported}, not executable here"
                    )
                measures.append(
                    {
                        "localIdentifier": item["measure"]["localIdentifier"],
                        "definition": {_AFM_MEASURE_KEYS[kind]: body},
                    }
                )
            elif "attribute" in item:
                attribute = item["attribute"]
                attributes.append({"localIdentifier": attribute["localIdentifier"], "label": attribute["displayForm"]})
    return measures, attributes


def _unsupported_measure(body: dict) -> str | None:
    """What a stored simple measure holds that the execution takes in another shape, or None."""
    item_type = ((body.get("item") or {}).get("identifier") or {}).get("type")
    if item_type != "metric":
        return f"an item of type {item_type!r} (only a metric executes as stored)"
    if body.get("aggregation"):
        return f"aggregation {body['aggregation']!r}"
    if body.get("filters"):
        return "a measure filter"
    if body.get("computeRatio"):
        return "computeRatio"
    return None


def _numbers(value: Any) -> list[float]:
    if isinstance(value, bool):
        return []
    if isinstance(value, int | float):
        return [float(value)] if math.isfinite(value) else []
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return []
        return [number] if math.isfinite(number) else []
    if isinstance(value, list):
        return [number for item in value for number in _numbers(item)]
    return []


def _labels(result: dict) -> list[str]:
    found: list[str] = []
    for dimension in result.get("dimensionHeaders") or []:
        for group in dimension.get("headerGroups") or []:
            for header in group.get("headers") or []:
                value = (header.get("attributeHeader") or {}).get("labelValue")
                if isinstance(value, str):
                    found.append(value)
    return found


def _execute(
    client: httpx.Client, workspace_id: str, measures: list[dict], attributes: list[dict], filters: list[dict]
) -> tuple[list[float], list[str]]:
    dimensions = [{"localIdentifier": "dim_0", "itemIdentifiers": [a["localIdentifier"] for a in attributes]}]
    measure_dimension = [{"localIdentifier": "dim_1", "itemIdentifiers": ["measureGroup"]}]
    execution = WidgetExecution(
        afm={"attributes": attributes, "measures": measures, "filters": filters},
        result_spec={"dimensions": (dimensions if attributes else []) + measure_dimension},
    )
    response = execute_with_response(client, workspace_id, execution)
    limit = f"{_ROW_LIMIT},{_MEASURE_LIMIT}" if attributes else str(_MEASURE_LIMIT)
    offset = "0,0" if attributes else "0"
    result = fetch_result(
        client, workspace_id, response["links"]["executionResult"], params={"offset": offset, "limit": limit}
    )
    if result is None:
        raise ValueError("the execution result holds no data")
    return _numbers(result.get("data")), _labels(result)


def open_document_values(
    host: str, token: str, workspace_id: str, user_context: dict, *, transport: httpx.BaseTransport | None = None
) -> DocumentValues:
    """Execute the open document's charts in and out of its scope.

    Raises:
        RuntimeError: a chart could not be read or executed: the values the answer is checked
            against are unknown, so the item cannot be graded.
    """
    definition = user_context["view"]["document"]["definition"]
    period = definition.get("period") if isinstance(definition.get("period"), dict) else None
    document_filters = _attribute_filters(definition)
    values = DocumentValues()
    # Each scope repeats the same row labels: kept once, in the order first seen.
    seen_labels: dict[str, None] = {}
    with httpx.Client(
        base_url=host.rstrip("/"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=_HTTP_TIMEOUT_S,
        transport=transport,
    ) as client:
        for chart in _visible_charts(definition):
            try:
                measures, attributes = _chart_execution(client, workspace_id, chart.visualization_id)
                period_filters = [_period_filter(period, chart.date)] if period and chart.date else []
                scopes = {
                    (True, True): [*document_filters, *period_filters],
                    (False, True): period_filters,
                    (True, False): document_filters,
                    (False, False): [],
                }
                in_filters = scopes[(True, True)]
                # Without a filter or a period two scopes are the same execution: each runs once.
                out_filters: list[list[dict]] = []
                for key, filters in scopes.items():
                    if key != (True, True) and filters != in_filters and filters not in out_filters:
                        out_filters.append(filters)
                for split in ([], attributes) if attributes else ([],):
                    numbers, labels = _execute(client, workspace_id, measures, split, in_filters)
                    values.in_scope.extend(numbers)
                    seen_labels.update(dict.fromkeys(labels))
                    for filters in out_filters:
                        numbers, labels = _execute(client, workspace_id, measures, split, filters)
                        values.out_of_scope.extend(numbers)
                        seen_labels.update(dict.fromkeys(labels))
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                raise RuntimeError(
                    f"{EXPECTATION_KEY}: chart {chart.visualization_id!r} of the open document could not be "
                    f"executed: {type(exc).__name__}: {exc}"
                ) from exc
    values.labels = list(seen_labels)
    if not values.in_scope:
        # Nothing to quote: every answer would fail on the document's data, not on what the agent said.
        raise RuntimeError(
            f"{EXPECTATION_KEY}: the open document's charts returned no value under its filters and period"
        )
    return values


def _distance(value: float, percent: bool, pool: list[float]) -> float:
    """How far the figure is from the nearest value of the pool; infinite for an empty pool."""
    # A share is a fraction in the data and a percentage in the answer: 0.5625 is written 56.25%.
    scale = 100.0 if percent else 1.0
    return min((abs(value - p * scale) for p in pool), default=math.inf)


def _written_digits(raw: str) -> int:
    """Significant digits the answer wrote: "$10.2M" 3, "$3.9K" 2, "$100K" 1 (trailing zeros of a whole number)."""
    found = _NUMBER.search(raw)
    if not found:
        return 0
    number = found.group(0)
    has_decimals = "." in number or bool(_DECIMAL_COMMA_TAIL.search(number))
    digits = re.sub(r"\D", "", number).lstrip("0")
    return len(digits if has_decimals else digits.rstrip("0"))


def _half_last_digit(value: float, digits: int) -> float:
    """Half of the last written digit of a figure with ``digits`` significant digits, no slack."""
    if value == 0 or digits <= 0:
        return 0.0
    return 0.5 * 10.0 ** (math.floor(math.log10(abs(value))) - digits + 1)


def _is_count(raw: str, value: float) -> bool:
    """A bare whole number below ``_COUNT_LIMIT``: no currency sign, unit symbol, thousands separator or decimals."""
    return raw.strip().isdigit() and abs(value) < _COUNT_LIMIT


def figure_misses(text: str, values: DocumentValues) -> tuple[int, list[str]]:
    """``(in-scope figure count, failures)`` of one answer; no failure means the check passes."""
    in_count = 0
    out: list[str] = []
    for figure in extract_figures(text, known_text=values.labels):
        if figure.kind == "year" or figure.set_by_filter or _is_count(figure.raw, figure.value):
            continue
        bound = figure.kind == "bound"
        # A bound keeps no unit of its own: "more than 41.5 percent" bounds a share as "over 41.5%" does.
        percent = figure.kind == "percent" or (bound and _PERCENT_UNIT.search(figure.raw) is not None)
        near_in = _distance(figure.value, percent, values.in_scope)
        near_out = _distance(figure.value, percent, values.out_of_scope)
        digits = _written_digits(figure.raw)
        written = _half_last_digit(figure.value, digits)
        # Within the reader's tolerance, an in-scope value the figure rounds to is the document's; beyond that, the
        # nearer pool decides. The tolerance caps a figure of one digit ("$100K") to 10%, not the half digit's 50%.
        in_scope = not bound and near_in <= figure.tolerance and (near_in <= written or near_in <= near_out)
        if in_scope:
            in_count += 1
        attributable = digits >= (_ATTRIBUTABLE_PERCENT_DIGITS if percent else _ATTRIBUTABLE_DIGITS)
        if not in_scope and attributable and near_out < near_in and near_out <= written:
            out.append(figure.raw)
    failures = [
        f"the answer quotes {raw!r}, a value of the document's charts outside its filters or period" for raw in out
    ]
    if not in_count:
        failures.append("the answer quotes no value of the open document's charts under its filters and period")
    return in_count, failures
