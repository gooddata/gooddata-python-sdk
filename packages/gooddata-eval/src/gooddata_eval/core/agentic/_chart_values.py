# (C) 2026 GoodData Corporation. All rights reserved.
"""The rows of a chart in an answer, for a judge that reads text only.

A chart part carries only its definition; the UI executes it to show the numbers. A judge that reads
text only would see a reply such as "the value is shown below" and no value. So the rows of each chart
are read from one of two sources, in this order:

1. ``agent_reading``: the agent's own ``execute_visualization`` of that chart in the turn. Its cells are
   display strings formatted by gen-ai. A chart part carries no ref, so the chart is matched to the
   ``create_adhoc_visualization`` call that built the same type and query, and through that call's ref
   to its execution.
2. ``ChartValues.read``: the eval executes the chart. The AAC query is converted to an AFM execution
   with ``gooddata-code-convertors``, the package gen-ai executes charts with (pinned here by hand, so
   the version may trail gen-ai's), and sent to ``afm/execute``. Only in a workspace with AI on data on:
   where it is off the agent never reads data, and the eval reads none for it either.

Rows are given only when every row of the chart was read (at most ``MAX_ROWS``); a longer chart is
given as its row count, because a judge shown part of a chart cannot tell a missing row from a wrong
answer. The eval executes only a layout it reads back as plain rows: one row per attribute value, one
column per metric. The convertor executes every field of the query, also one the chart only filters or
sorts by: such a metric is left out of the columns, and a chart with such an attribute, which splits
the rows, is not executed. A chart that cannot be read is reported with the reason and never raises,
so the judge still grades the rest of the answer.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import httpx
from gooddata_code_convertors import build_afm_execution
from pydantic import ValidationError

from gooddata_eval.core._retry import is_retryable_request_error, retry_transient
from gooddata_eval.core.agentic._afm_execution import execute_with_response, fetch_result
from gooddata_eval.core.chat.chart_reading import ChartReading, ChartValue
from gooddata_eval.core.granularity import fix_convertor_granularity
from gooddata_eval.core.models import AacQueryField, CreatedVisualization, ToolCallEvent, WidgetExecution

_log = logging.getLogger(__name__)

# Rows of one chart the judge is shown: a top-N answer or a year by month, short enough for the prompt.
MAX_ROWS = 20
# Measures read per row; a chart has a handful, so this only bounds a malformed one.
_MAX_MEASURES = 100
_AI_ON_DATA_OFF = "AI on data is off for this workspace"
_AI_ON_DATA_UNKNOWN = "the AI on data setting of this workspace could not be read"
# Characters of a failure's message given to the judge.
_MAX_REASON_CHARS = 200


def _raw_number(cell: Any) -> float | None:
    """A cell as a finite number, or None for an empty cell or one that is not a number."""
    number: float | None = None
    if isinstance(cell, (int, float)) and not isinstance(cell, bool):
        number = float(cell)
    elif isinstance(cell, str):
        try:
            number = float(cell)
        except ValueError:
            return None
    return number if number is not None and math.isfinite(number) else None


def _reason(exc: Exception) -> str:
    """A failed request as one short line: the status for a rejection, which carries no URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    message = " ".join(str(exc).split())
    message = message if len(message) <= _MAX_REASON_CHARS else message[:_MAX_REASON_CHARS] + "…"
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _unread_layout(viz: CreatedVisualization) -> str | None:
    """Why the eval does not execute ``viz``, or None for a layout it reads back as plain rows."""
    if viz.type == "repeater_chart":
        return "a repeater chart"
    for name, items in (("segment by", viz.segment_by), ("columns", viz.columns), ("size by", viz.size_by)):
        if items:
            return f"a chart with {name}"
    if viz.from_ is not None or viz.to is not None:
        return "a chart with from/to"
    for query_field in viz.query.fields.values():
        if isinstance(query_field, str):
            continue
        if query_field.type:
            return f"a {query_field.type} metric"
        if query_field.filter_by:
            return "a metric with its own filter"
    return None


def _hidden_fields(viz: CreatedVisualization) -> set[str]:
    """The query fields of ``viz`` no bucket shows: the ones it only filters or sorts by."""
    items = [*viz.metrics, *viz.view_by, *viz.segment_by, *viz.rows, *viz.columns, *viz.size_by, viz.from_, viz.to]
    shown = {item if isinstance(item, str) else item.field for item in items if item is not None}
    return set(viz.query.fields) - shown


def _measure_title(viz: CreatedVisualization, header: dict) -> str:
    """A measure's column title: the field's own title, which the chart shows, else the metric's name."""
    local_identifier = header.get("localIdentifier")
    query_field = viz.query.fields.get(local_identifier) if isinstance(local_identifier, str) else None
    if isinstance(query_field, AacQueryField) and query_field.title:
        return query_field.title
    return str(header.get("name") or local_identifier or "?")


def _execution_headers(execution_response: Any) -> tuple[list[dict], list[dict]]:
    """The attribute headers of the first dimension and the measure headers, in result order."""
    dimensions = execution_response.get("dimensions") if isinstance(execution_response, dict) else None
    attributes: list[dict] = []
    measures: list[dict] = []
    for index, dimension in enumerate(dimensions if isinstance(dimensions, list) else []):
        headers = dimension.get("headers") if isinstance(dimension, dict) else None
        for header in headers if isinstance(headers, list) else []:
            if not isinstance(header, dict):
                continue
            attribute = header.get("attributeHeader")
            if isinstance(attribute, dict) and index == 0:
                attributes.append(attribute)
            group = header.get("measureGroupHeaders")
            measures += [h for h in group or [] if isinstance(h, dict)]
    return attributes, measures


def _attribute_values(result: dict, attribute_count: int) -> list[list[str | None]]:
    """The label values of each row's attributes, one list per row."""
    dimension_headers = result.get("dimensionHeaders")
    first = dimension_headers[0] if isinstance(dimension_headers, list) and dimension_headers else {}
    groups = first.get("headerGroups") if isinstance(first, dict) else None
    groups = groups if isinstance(groups, list) else []
    columns: list[list[str | None]] = []
    for group in groups[:attribute_count]:
        headers = group.get("headers") if isinstance(group, dict) else None
        column: list[str | None] = []
        for header in headers if isinstance(headers, list) else []:
            value = (header.get("attributeHeader") or {}).get("labelValue") if isinstance(header, dict) else None
            column.append(value if isinstance(value, str) else None)
        columns.append(column)
    row_count = max((len(c) for c in columns), default=0)
    return [[c[i] if i < len(c) else None for c in columns] for i in range(row_count)]


def _total_rows(result: dict, fallback: int) -> int:
    paging = result.get("paging")
    total = paging.get("total") if isinstance(paging, dict) else None
    first = total[0] if isinstance(total, list) and total else None
    return first if isinstance(first, int) and not isinstance(first, bool) else fallback


class ChartValues:
    """Executes the charts of one workspace for their rows, when the workspace has AI on data on."""

    def __init__(
        self,
        host: str,
        token: str,
        workspace_id: str,
        *,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._host = host.rstrip("/")
        self._auth = {"Authorization": f"Bearer {token}"}
        self._workspace_id = workspace_id
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.Client | None = None
        self._ai_on_data: bool | None = None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                base_url=self._host, headers=self._auth, timeout=self._timeout, transport=self._transport
            )
        return self._client

    def ai_on_data(self) -> bool | None:
        """Whether the workspace lets the agent read data, as the platform resolves it for this token.

        False when the setting is off or unset, None when it cannot be read. An answer is kept for the
        reader's life; a failed lookup is tried again on the next chart.
        """
        if self._ai_on_data is None:
            self._ai_on_data = self._resolve_ai_on_data()
        return self._ai_on_data

    def _resolve_ai_on_data(self) -> bool | None:
        client = self._http()

        def _post() -> httpx.Response:
            resp = client.post(
                f"/api/v1/actions/workspaces/{self._workspace_id}/resolveSettings",
                json={"settings": ["ENABLE_AI_ON_DATA"]},
            )
            resp.raise_for_status()
            return resp

        try:
            settings = retry_transient(_post, is_retryable=is_retryable_request_error).json()
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning("Could not resolve AI on data for workspace %r: %s", self._workspace_id, _reason(exc))
            return None
        if not isinstance(settings, list):
            _log.warning("Could not resolve AI on data for workspace %r: not a list of settings", self._workspace_id)
            return None
        for setting in settings:
            if isinstance(setting, dict) and setting.get("type") == "ENABLE_AI_ON_DATA":
                content = setting.get("content")
                return isinstance(content, dict) and content.get("value") is True
        return False

    def read(self, viz: CreatedVisualization) -> ChartReading:
        """Every row ``viz`` shows, its row count alone when it has more than ``MAX_ROWS``, or why neither."""
        unread = _unread_layout(viz)
        if unread is not None:
            return ChartReading(skipped=f"the eval does not execute {unread}")
        # Data the agent was never meant to read is not executed, nor on the strength of a failed lookup.
        ai_on_data = self.ai_on_data()
        if ai_on_data is None:
            return ChartReading(skipped=_AI_ON_DATA_UNKNOWN)
        if not ai_on_data:
            return ChartReading(skipped=_AI_ON_DATA_OFF)
        query = fix_convertor_granularity(viz.query.model_dump(mode="json", by_alias=True, exclude_none=True))
        try:
            body = build_afm_execution([], query)["execution"]
            execution = WidgetExecution(afm=body["execution"], result_spec=body["resultSpec"])
        except Exception as exc:  # the convertor raises its own and plain errors alike
            return self._failed(viz, f"the chart could not be converted to an execution: {_reason(exc)}")
        # The convertor puts every attribute field in the rows, also one the chart only filters by.
        hidden = _hidden_fields(viz)
        if any(a.get("localIdentifier") in hidden for a in execution.afm.get("attributes") or []):
            return ChartReading(skipped="the eval does not execute a chart with an attribute it does not show")
        client = self._http()
        try:
            response = execute_with_response(client, self._workspace_id, execution)
            attributes, measures = _execution_headers(response)
            # One row past MAX_ROWS, so a chart of exactly MAX_ROWS rows is told apart from a longer one.
            limit = f"{MAX_ROWS + 1},{max(1, min(len(measures), _MAX_MEASURES))}"
            result = fetch_result(
                client,
                self._workspace_id,
                response["links"]["executionResult"],
                params={"offset": "0,0", "limit": limit},
            )
        except (httpx.HTTPError, ValueError) as exc:
            return self._failed(viz, _reason(exc))
        if result is None or not isinstance(result.get("data"), list):
            return self._failed(viz, "result: no data list")
        return self._rows(viz, result, attributes, measures)

    def _rows(
        self, viz: CreatedVisualization, result: dict, attributes: list[dict], measures: list[dict]
    ) -> ChartReading:
        data: list = result["data"]
        labels = _attribute_values(result, len(attributes)) if attributes else []
        # Without attributes the result is one row of measures; without measures, rows of labels only.
        row_count = len(labels) if attributes else (1 if measures and data else 0)
        total = max(_total_rows(result, row_count), row_count) if attributes else row_count
        if total > MAX_ROWS:
            return ChartReading(total_rows=total)
        if any(len(values) != len(attributes) for values in labels):
            return self._failed(viz, f"unexpected result: label values for fewer than {len(attributes)} attribute(s)")
        measure_rows = data if attributes else data[:1]
        if measures and len(measure_rows) != row_count:
            return self._failed(viz, f"unexpected result: {len(measure_rows)} data row(s) for {row_count} row(s)")
        hidden = _hidden_fields(viz)
        rows: list[list[ChartValue]] = []
        for i in range(row_count):
            row = [
                ChartValue(
                    title=str(a.get("labelName") or a.get("localIdentifier") or "?"),
                    value=labels[i][j],
                    is_attribute=True,
                )
                for j, a in enumerate(attributes)
            ]
            cells = measure_rows[i] if measures else []
            cells = cells if isinstance(cells, list) else [cells]
            if len(cells) != len(measures):
                return self._failed(viz, f"unexpected result: {len(cells)} value(s) for {len(measures)} measure(s)")
            row += [
                ChartValue(
                    title=_measure_title(viz, m),
                    value=_raw_number(cell),
                    format=m.get("format") if isinstance(m.get("format"), str) else None,
                )
                for m, cell in zip(measures, cells, strict=True)
                if m.get("localIdentifier") not in hidden
            ]
            rows.append(row)
        return ChartReading(rows=rows, total_rows=total)

    @staticmethod
    def _failed(viz: CreatedVisualization, reason: str) -> ChartReading:
        _log.warning("Could not read the values of chart %r: %s", viz.title, reason)
        return ChartReading(error=reason)


def _without_nulls(value: Any) -> Any:
    """``value`` with every null-valued key dropped, at any depth."""
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_nulls(v) for v in value]
    return value


def _definition(viz: CreatedVisualization) -> Any:
    """The type and query a chart computes, as compared between a tool call and the chart part.

    The stored chart drops the keys the agent sent as null (a ranking filter's ``strict_limit_of_rows``),
    so nulls are left out on both sides.
    """
    return viz.type, _without_nulls(viz.query.model_dump(mode="json", by_alias=True))


def _built_refs(viz: CreatedVisualization, tool_call_events: list[ToolCallEvent]) -> set[str]:
    """The refs of the successful ``create_adhoc_visualization`` calls that built ``viz``'s type and query."""
    shown = _definition(viz)
    refs: set[str] = set()
    for tc in tool_call_events:
        if tc.function_name != "create_adhoc_visualization":
            continue
        result = tc.parsed_result()
        ref = result.get("ref") if isinstance(result, dict) and result.get("status", "success") == "success" else None
        arguments = tc.parsed_arguments()
        built = arguments.get("visualization") if isinstance(arguments, dict) else None
        if not isinstance(ref, str) or not isinstance(built, dict):
            continue
        try:
            candidate = CreatedVisualization.model_validate(built)
        except ValidationError:
            continue
        if _definition(candidate) == shown:
            refs.add(ref)
    return refs


def _agent_cell(title: str, raw: Any, shown: Any, *, is_attribute: bool) -> ChartValue | None:
    """A cell as the user sees it, or None for a metric value the agent got no display string for.

    The agent's result carries no number format, so a raw number alone would reach the judge unformatted.
    """
    if isinstance(shown, str):
        return ChartValue(title=title, value=shown, is_attribute=is_attribute)
    if isinstance(raw, str):
        return ChartValue(title=title, value=raw, is_attribute=is_attribute)
    if raw is None:
        return ChartValue(title=title, value=None, is_attribute=is_attribute)
    return None


def _attribute_titles(rows: list[dict]) -> set[str]:
    """The columns whose raw cells are text: attribute values, where a metric's raw cell is a number."""
    return {str(title) for row in rows for title, raw in row.items() if isinstance(raw, str)}


def agent_reading(viz: CreatedVisualization, tool_call_events: list[ToolCallEvent]) -> ChartReading | None:
    """The rows of ``viz`` from the agent's last execution of it, or None when the turn holds none to use.

    None also when that execution read part of a chart of at most ``MAX_ROWS`` rows (``max_rows: 1``, or
    a result marked ``truncated``), or holds a metric value with no display string, so the eval's own
    execution lists them instead. None for a chart with a field it only filters or sorts by: the agent
    executes every query field, so its rows carry such a metric as a column and are split by such an
    attribute, and its columns are keyed by title, not by field, so they cannot be dropped here.
    """
    if _hidden_fields(viz):
        return None
    refs = _built_refs(viz, tool_call_events)
    executed = False
    data: dict | None = None
    for tc in tool_call_events:
        if tc.function_name != "execute_visualization":
            continue
        executed = True
        arguments = tc.parsed_arguments()
        ref = arguments.get("visualization_ref") if isinstance(arguments, dict) else None
        if not isinstance(ref, str) or ref not in refs:
            continue
        result = tc.parsed_result()
        if isinstance(result, dict) and result.get("success") is True and isinstance(result.get("data"), dict):
            data = result["data"]
    if data is None:
        if executed:
            _log.info("The agent executed a chart this turn, but none matches chart %r", viz.title)
        return None
    rows = data.get("rows")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None
    shown = data.get("formatted_rows")
    shown_rows = shown if isinstance(shown, list) and len(shown) == len(rows) else [{} for _ in rows]
    row_count = data.get("row_count")
    counted = isinstance(row_count, int) and not isinstance(row_count, bool) and row_count >= len(rows)
    # A truncated result without its row count does not tell how many rows the chart has.
    if data.get("truncated") is True and not counted:
        return None
    total = row_count if counted else len(rows)
    if total > MAX_ROWS:
        return ChartReading(total_rows=total, source="agent")
    if len(rows) < total or data.get("truncated") is True:
        return None
    attributes = _attribute_titles(rows)
    read: list[list[ChartValue]] = []
    for row, s in zip(rows, shown_rows, strict=True):
        cells = [
            _agent_cell(
                str(title), raw, (s if isinstance(s, dict) else {}).get(title), is_attribute=str(title) in attributes
            )
            for title, raw in row.items()
        ]
        if any(cell is None for cell in cells):
            return None
        read.append([cell for cell in cells if cell is not None])
    return ChartReading(rows=read, total_rows=total, source="agent")
