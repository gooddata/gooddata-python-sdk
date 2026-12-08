# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import json
from collections.abc import Callable

import httpx
import pytest
from gooddata_eval.core.agentic._chart_values import MAX_ROWS, ChartValues, agent_reading
from gooddata_eval.core.models import CreatedVisualization, ToolCallEvent

_EXECUTE = "/api/v1/actions/workspaces/ws1/execution/afm/execute"
_SETTINGS = "/api/v1/actions/workspaces/ws1/resolveSettings"


def _ai_on_data(value: object) -> list[dict]:
    return [{"id": "enableAiOnData", "type": "ENABLE_AI_ON_DATA", "content": {"value": value}}]


def _headline(query: dict | None = None, metrics: list[str] | None = None) -> CreatedVisualization:
    return CreatedVisualization.model_validate(
        {
            "id": "viz-1",
            "title": "Current Discount Rate",
            "type": "headline_chart",
            "query": query or {"fields": {"m0": {"using": "metric/discount_rate"}}},
            "metrics": metrics or ["m0"],
        }
    )


def _execution(headers: list[dict], result_id: str = "res-1") -> dict:
    """An afm/execute response, trimmed: a headline has an empty first dimension and the measures in the second."""
    return {
        "executionResponse": {
            "dimensions": [
                {"localIdentifier": "dim_0", "headers": []},
                {"localIdentifier": "dim_1", "headers": [{"measureGroupHeaders": headers}]},
            ],
            "links": {"executionResult": result_id},
        }
    }


_DISCOUNT = {"localIdentifier": "m0", "format": "#,##0.0%", "name": "Discount Rate"}


def _reader(
    execute: Callable[[httpx.Request], httpx.Response],
    result: Callable[[httpx.Request], httpx.Response] | None = None,
    settings: Callable[[httpx.Request], httpx.Response] | None = None,
) -> tuple[ChartValues, list[httpx.Request]]:
    """A reader whose requests are answered by the callbacks; ``seen`` holds every request but the settings."""
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer tok"
        if request.url.path == _SETTINGS:
            return settings(request) if settings else httpx.Response(200, json=_ai_on_data(True))
        seen.append(request)
        if request.url.path == _EXECUTE:
            return execute(request)
        assert request.url.path == f"{_EXECUTE}/result/res-1"
        return result(request) if result else httpx.Response(200, json={"data": [[0.00912]]})

    return ChartValues("http://host/", "tok", "ws1", transport=httpx.MockTransport(_handler)), seen


def test_a_headline_is_read_with_its_title_value_and_format() -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    reading = reader.read(_headline())
    assert reading.error is None
    assert [(v.title, v.value, v.format) for v in reading.rows[0]] == [("Discount Rate", 0.00912, "#,##0.0%")]
    body = json.loads(seen[0].content)
    measure = body["execution"]["measures"][0]["definition"]["measure"]["item"]["identifier"]
    assert measure == {"type": "metric", "id": "discount_rate"}


def test_every_measure_of_a_headline_is_read_in_order() -> None:
    headers = [_DISCOUNT, {"localIdentifier": "m1", "format": "#,##0", "name": "Order Count"}]
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution(headers)),
        lambda _r: httpx.Response(200, json={"data": [[0.00912, 1520]]}),
    )
    query = {"fields": {"m0": {"using": "metric/discount_rate"}, "m1": {"using": "metric/order_count"}}}
    reading = reader.read(_headline(query, metrics=["m0", "m1"]))
    assert [(v.title, v.value) for v in reading.rows[0]] == [("Discount Rate", 0.00912), ("Order Count", 1520.0)]


def test_a_metric_the_chart_only_filters_by_is_not_a_column() -> None:
    headers = [_DISCOUNT, {"localIdentifier": "m1", "format": "#,##0", "name": "Order Count"}]
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution(headers)),
        lambda _r: httpx.Response(200, json={"data": [[0.00912, 1520]]}),
    )
    fields = {"m0": {"using": "metric/discount_rate"}, "m1": {"using": "metric/order_count"}}
    query = {"fields": fields, "filter_by": {"f": {"type": "metric_value_filter", "using": "m1", "condition": "GT"}}}
    reading = reader.read(_headline(query))
    assert [(v.title, v.value) for v in reading.rows[0]] == [("Discount Rate", 0.00912)]


def test_a_measure_column_is_titled_with_the_title_of_its_field() -> None:
    price = {"localIdentifier": "m0", "format": "#,##0"}
    reader, _ = _reader(lambda _r: httpx.Response(200, json=_execution([price])))
    titled = {"fields": {"m0": {"using": "fact/price", "aggregation": "SUM", "title": "Total price"}}}
    assert reader.read(_headline(titled)).rows[0][0].title == "Total price"
    reader, _ = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    untitled = {"fields": {"m0": {"using": "metric/discount_rate"}}}
    assert reader.read(_headline(untitled)).rows[0][0].title == "Discount Rate"


def test_an_empty_cell_reads_as_no_data() -> None:
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        lambda _r: httpx.Response(200, json={"data": [[None]]}),
    )
    assert reader.read(_headline()).rows[0][0].value is None


def test_a_field_written_as_a_bare_reference_is_executed() -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    reading = reader.read(_headline({"fields": {"m0": "metric/discount_rate"}}))
    assert reading.skipped is None
    assert reading.rows[0][0].value == 0.00912
    assert len(seen) == 2


def test_a_header_that_is_not_an_object_is_skipped() -> None:
    execution = _execution([_DISCOUNT])
    execution["executionResponse"]["dimensions"][1]["headers"].insert(0, "noise")
    reader, _ = _reader(lambda _r: httpx.Response(200, json=execution))
    assert [(v.title, v.value) for v in reader.read(_headline()).rows[0]] == [("Discount Rate", 0.00912)]


def test_a_result_still_computing_is_reported() -> None:
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        lambda _r: httpx.Response(200, json={"paging": {"total": [1, 1]}}),
    )
    assert reader.read(_headline()).error == "result: no data list"


def test_a_week_us_granularity_is_sent_as_the_platform_enum() -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    date_filter = {"type": "date_filter", "using": "dataset/date", "granularity": "WEEK_US", "from": -1, "to": -1}
    reader.read(_headline({"fields": {"m0": {"using": "metric/discount_rate"}}, "filter_by": {"f0": date_filter}}))
    sent = json.loads(seen[0].content)["execution"]["filters"][0]["relativeDateFilter"]
    assert sent["granularity"] == "WEEK"


def test_a_rejected_execution_is_reported_not_raised() -> None:
    reader, _ = _reader(lambda _r: httpx.Response(400, json={"detail": "bad metric"}))
    reading = reader.read(_headline())
    assert reading.rows == []
    assert reading.error == "HTTP 400"


def test_a_result_that_cannot_be_read_is_reported() -> None:
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        lambda _r: httpx.Response(404),
    )
    assert reader.read(_headline()).error == "HTTP 404"


def test_a_result_with_more_values_than_measures_is_reported() -> None:
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        lambda _r: httpx.Response(200, json={"data": [[1.0, 2.0]]}),
    )
    assert reader.read(_headline()).error == "unexpected result: 2 value(s) for 1 measure(s)"


def test_a_response_without_a_result_link_is_reported() -> None:
    reader, _ = _reader(lambda _r: httpx.Response(200, json={"executionResponse": {"dimensions": []}}))
    error = reader.read(_headline()).error
    assert error is not None
    assert error.startswith("ValueError: execute returned no result id")


def test_a_platform_that_cannot_be_reached_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_MAX_RETRIES", "0")

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    reader, _ = _reader(_down)
    assert reader.read(_headline()).error == "ConnectError: down"


def test_a_transient_status_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_INITIAL_BACKOFF_S", "0")
    answers = [httpx.Response(503), httpx.Response(200, json=_execution([_DISCOUNT]))]
    reader, _ = _reader(lambda _r: answers.pop(0))
    assert reader.read(_headline()).rows[0][0].value == 0.00912


def test_a_transient_status_of_the_result_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_INITIAL_BACKOFF_S", "0")
    answers = [httpx.Response(502), httpx.Response(200, json={"data": [[0.00912]]})]
    reader, _ = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])), lambda _r: answers.pop(0))
    assert reader.read(_headline()).rows[0][0].value == 0.00912


def test_one_connection_serves_every_chart_and_is_closed() -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    reader.read(_headline())
    client = reader._client
    reader.read(_headline())
    assert client is not None
    assert reader._client is client
    assert len(seen) == 4
    reader.close()
    assert client.is_closed
    assert reader._client is None


# --- AI on data ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda _r: httpx.Response(200, json=_ai_on_data(False)), id="off"),
        pytest.param(lambda _r: httpx.Response(200, json=[]), id="unset"),
        pytest.param(lambda _r: httpx.Response(200, json=_ai_on_data("true")), id="not-a-boolean"),
    ],
)
def test_no_chart_is_executed_unless_the_workspace_has_ai_on_data_on(
    answer: Callable[[httpx.Request], httpx.Response],
) -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])), settings=answer)
    reading = reader.read(_headline())
    assert reading.skipped == "AI on data is off for this workspace"
    assert reading.rows == []
    assert seen == []


def test_a_setting_that_cannot_be_read_is_reported_as_such_and_asked_again() -> None:
    answers = [httpx.Response(403), httpx.Response(200, json=_ai_on_data(True))]
    reader, seen = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])), settings=lambda _r: answers.pop(0)
    )
    first = reader.read(_headline())
    assert first.skipped == "the AI on data setting of this workspace could not be read"
    assert seen == []
    assert reader.read(_headline()).rows[0][0].value == 0.00912


@pytest.mark.parametrize("body", [{}, None, "on"])
def test_a_settings_answer_that_is_not_a_list_counts_as_unreadable(body: object) -> None:
    reader, seen = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        settings=lambda _r: httpx.Response(200, json=body),
    )
    assert reader.read(_headline()).skipped == "the AI on data setting of this workspace could not be read"
    assert seen == []
    assert reader._ai_on_data is None


def test_the_setting_is_resolved_once_per_reader() -> None:
    asked: list[httpx.Request] = []

    def _settings(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=_ai_on_data(True))

    reader, _ = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])), settings=_settings)
    reader.read(_headline())
    reader.read(_headline())
    assert len(asked) == 1
    assert json.loads(asked[0].content) == {"settings": ["ENABLE_AI_ON_DATA"]}


# --- layouts the eval does not execute -----------------------------------------------------


@pytest.mark.parametrize(
    ("update", "reason"),
    [
        ({"segment_by": ["d0"]}, "a chart with segment by"),
        ({"columns": ["d0"]}, "a chart with columns"),
        ({"size_by": ["m0"]}, "a chart with size by"),
        ({"from": "d0", "to": "d0"}, "a chart with from/to"),
        ({"type": "repeater_chart"}, "a repeater chart"),
    ],
)
def test_a_layout_not_read_back_as_plain_rows_is_not_executed(update: dict, reason: str) -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    spec = {**_bar().model_dump(mode="json", by_alias=True, exclude_none=True), **update}
    reading = reader.read(CreatedVisualization.model_validate(spec))
    assert reading.skipped == f"the eval does not execute {reason}"
    assert seen == []


@pytest.mark.parametrize(
    ("field", "reason"),
    [
        ({"using": "metric/revenue", "type": "previous_period"}, "a previous_period metric"),
        (
            {"using": "metric/revenue", "filter_by": {"f": {"type": "attribute_filter", "using": "label/region"}}},
            "a metric with its own filter",
        ),
    ],
)
def test_a_derived_or_filtered_metric_is_not_executed(field: dict, reason: str) -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    assert reader.read(_headline({"fields": {"m0": field}})).skipped == f"the eval does not execute {reason}"
    assert seen == []


def test_a_query_the_convertor_rejects_is_reported_without_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def _reject(*_args: object) -> dict:
        raise ValueError("unsupported field")

    monkeypatch.setattr("gooddata_eval.core.agentic._chart_values.build_afm_execution", _reject)
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])))
    reading = reader.read(_headline())
    assert reading.error == "the chart could not be converted to an execution: ValueError: unsupported field"
    assert seen == []


def test_a_headline_with_no_data_has_no_rows() -> None:
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        lambda _r: httpx.Response(200, json={"data": []}),
    )
    reading = reader.read(_headline())
    assert reading.error is None
    assert reading.rows == []


# --- a chart with a breakdown ------------------------------------------------------------

_REVENUE = {"localIdentifier": "m0", "format": "#,##0", "name": "Revenue"}
_STORE = {"localIdentifier": "d0", "labelName": "Store name", "attributeName": "Store"}


@pytest.mark.parametrize(
    ("hidden", "using"),
    [
        ({"m1": {"using": "metric/order_count"}}, ("m1", "m0")),
        ({"d0": {"using": "label/region"}}, ("d0", "label/region")),
    ],
)
def test_a_chart_with_a_field_it_only_filters_by_has_no_agent_reading(hidden: dict, using: tuple[str, str]) -> None:
    def chart(fields: dict, ref: str) -> CreatedVisualization:
        kind = "metric_value_filter" if ref.startswith("m") else "attribute_filter"
        condition = {"condition": "GT"} if kind == "metric_value_filter" else {"include": ["East"]}
        return _headline({"fields": fields, "filter_by": {"f": {"type": kind, "using": ref, **condition}}})

    viz = chart({"m0": {"using": "metric/discount_rate"}, **hidden}, using[0])
    assert agent_reading(viz, [_built(viz), _executed(_AGENT_DATA)]) is None
    shown = chart({"m0": {"using": "metric/discount_rate"}}, using[1])
    assert agent_reading(shown, [_built(shown), _executed(_AGENT_DATA)]) is not None


def _bar() -> CreatedVisualization:
    return CreatedVisualization.model_validate(
        {
            "id": "viz-2",
            "title": "Revenue by Store",
            "type": "bar_chart",
            "query": {"fields": {"m0": {"using": "metric/revenue"}, "d0": {"using": "label/store.name"}}},
            "metrics": ["m0"],
            "view_by": ["d0"],
        }
    )


def _breakdown_execution() -> dict:
    return {
        "executionResponse": {
            "dimensions": [
                {"localIdentifier": "dim_0", "headers": [{"attributeHeader": _STORE}]},
                {"localIdentifier": "dim_1", "headers": [{"measureGroupHeaders": [_REVENUE]}]},
            ],
            "links": {"executionResult": "res-1"},
        }
    }


def _breakdown_result(stores: list[str | None], total: int) -> dict:
    return {
        "data": [[1000.0 * (i + 1)] for i in range(len(stores))],
        "dimensionHeaders": [
            {"headerGroups": [{"headers": [{"attributeHeader": {"labelValue": s}} for s in stores]}]},
            {"headerGroups": [{"headers": [{"measureHeader": {"measureIndex": 0}}]}]},
        ],
        "paging": {"total": [total, 1], "count": [len(stores), 1], "offset": [0, 0]},
    }


def test_every_row_of_a_short_chart_is_read_with_its_attribute_values() -> None:
    reader, seen = _reader(
        lambda _r: httpx.Response(200, json=_breakdown_execution()),
        lambda _r: httpx.Response(200, json=_breakdown_result(["Boston", "Austin"], total=2)),
    )
    reading = reader.read(_bar())
    assert reading.error is None
    assert reading.total_rows == 2
    assert [[(c.title, c.value, c.format, c.is_attribute) for c in row] for row in reading.rows] == [
        [("Store name", "Boston", None, True), ("Revenue", 1000.0, "#,##0", False)],
        [("Store name", "Austin", None, True), ("Revenue", 2000.0, "#,##0", False)],
    ]
    assert seen[1].url.params["limit"] == f"{MAX_ROWS + 1},1"
    assert seen[1].url.params["offset"] == "0,0"


def test_a_chart_of_exactly_the_row_cap_is_listed_whole() -> None:
    stores = [f"Store {i}" for i in range(MAX_ROWS)]
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_breakdown_execution()),
        lambda _r: httpx.Response(200, json=_breakdown_result(stores, total=MAX_ROWS)),
    )
    reading = reader.read(_bar())
    assert len(reading.rows) == MAX_ROWS
    assert reading.total_rows == MAX_ROWS


def test_a_chart_longer_than_the_row_cap_gives_only_its_row_count() -> None:
    stores = [f"Store {i}" for i in range(MAX_ROWS + 1)]
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_breakdown_execution()),
        lambda _r: httpx.Response(200, json=_breakdown_result(stores, total=57)),
    )
    reading = reader.read(_bar())
    assert reading.rows == []
    assert reading.total_rows == 57
    assert reading.error is None


def test_a_chart_of_attributes_only_reads_its_labels() -> None:
    execution = _breakdown_execution()
    execution["executionResponse"]["dimensions"][1]["headers"] = []
    result = _breakdown_result(["Boston", None], total=2)
    result["data"] = []
    reader, seen = _reader(lambda _r: httpx.Response(200, json=execution), lambda _r: httpx.Response(200, json=result))
    reading = reader.read(_bar())
    assert [[(c.value, c.is_attribute) for c in row] for row in reading.rows] == [[("Boston", True)], [(None, True)]]
    assert seen[1].url.params["limit"] == f"{MAX_ROWS + 1},1"


def test_a_result_with_fewer_label_groups_than_attributes_is_reported() -> None:
    execution = _breakdown_execution()
    headers = execution["executionResponse"]["dimensions"][0]["headers"]
    headers.append({"attributeHeader": {"localIdentifier": "d1", "labelName": "Region"}})
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=execution),
        lambda _r: httpx.Response(200, json=_breakdown_result(["Boston"], total=1)),
    )
    assert reader.read(_bar()).error == "unexpected result: label values for fewer than 2 attribute(s)"


def test_two_attributes_are_read_in_order_on_every_row() -> None:
    execution = _breakdown_execution()
    headers = execution["executionResponse"]["dimensions"][0]["headers"]
    headers.append({"attributeHeader": {"localIdentifier": "d1", "labelName": "Region"}})
    result = _breakdown_result(["Boston", "Austin"], total=2)
    regions = {"headers": [{"attributeHeader": {"labelValue": r}} for r in ("East", "South")]}
    result["dimensionHeaders"][0]["headerGroups"].append(regions)
    reader, _ = _reader(lambda _r: httpx.Response(200, json=execution), lambda _r: httpx.Response(200, json=result))
    assert [[c.value for c in row] for row in reader.read(_bar()).rows] == [
        ["Boston", "East", 1000.0],
        ["Austin", "South", 2000.0],
    ]


@pytest.mark.parametrize("cell", [float("nan"), "NaN", "inf", "n/a", True])
def test_a_cell_that_is_not_a_finite_number_reads_as_no_data(cell: object) -> None:
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_execution([_DISCOUNT])),
        # Sent as text: a NaN token is what a server that writes one sends, and what json.loads accepts.
        lambda _r: httpx.Response(200, content=json.dumps({"data": [[cell]]}).encode()),
    )
    assert reader.read(_headline()).rows[0][0].value is None


def test_a_failure_message_given_to_the_judge_is_one_short_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_MAX_RETRIES", "0")

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down\n" + "x" * 500, request=request)

    error = _reader(_down)[0].read(_headline()).error
    assert error is not None
    assert "\n" not in error
    assert error.startswith("ConnectError: down xxx")
    assert len(error) <= len("ConnectError: ") + 201


def test_a_breakdown_whose_data_does_not_match_its_labels_is_reported() -> None:
    result = _breakdown_result(["Boston", "Austin"], total=2)
    result["data"] = result["data"][:1]
    reader, _ = _reader(
        lambda _r: httpx.Response(200, json=_breakdown_execution()),
        lambda _r: httpx.Response(200, json=result),
    )
    assert reader.read(_bar()).error == "unexpected result: 1 data row(s) for 2 row(s)"


def test_a_chart_with_an_attribute_it_only_filters_by_is_not_executed() -> None:
    reader, seen = _reader(lambda _r: httpx.Response(200, json=_breakdown_execution()))
    spec = _bar().model_dump(mode="json", by_alias=True, exclude_none=True)
    spec["query"]["fields"]["d1"] = {"using": "label/region"}
    spec["query"]["filter_by"] = {"f": {"type": "attribute_filter", "using": "d1", "state": {"include": ["East"]}}}
    reading = reader.read(CreatedVisualization.model_validate(spec))
    assert reading.skipped == "the eval does not execute a chart with an attribute it does not show"
    assert seen == []
    assert reader.read(_bar()).skipped is None


# --- the agent's own execution -----------------------------------------------------------


def _event(name: str, arguments: dict, result: dict) -> ToolCallEvent:
    return ToolCallEvent(functionName=name, functionArguments=json.dumps(arguments), result=json.dumps(result))


def _built(viz: CreatedVisualization, ref: str = "viz_1") -> ToolCallEvent:
    spec = viz.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"id"})
    return _event(
        "create_adhoc_visualization", {"visualization": spec, "show_to_user": True}, {"status": "success", "ref": ref}
    )


def _executed(data: dict, ref: str = "viz_1", success: bool = True) -> ToolCallEvent:
    return _event(
        "execute_visualization", {"visualization_ref": ref, "max_rows": 10}, {"success": success, "data": data}
    )


# One complete row of the bar chart, display strings included: usable unless the test changes one thing.
_BOSTON = {
    "rows": [{"Store": "Boston", "Revenue": 1.0}],
    "formatted_rows": [{"Store": "Boston", "Revenue": "$1"}],
    "row_count": 1,
}

_AGENT_DATA = {
    "rows": [{"Discount Rate": 0.00912}],
    "formatted_rows": [{"Discount Rate": "0.9%"}],
    "row_count": 1,
    "truncated": False,
}


def test_the_agent_execution_of_the_shown_chart_is_read_with_its_display_strings() -> None:
    reading = agent_reading(_headline(), [_built(_headline()), _executed(_AGENT_DATA)])
    assert reading is not None
    assert reading.source == "agent"
    assert [[(c.title, c.value) for c in row] for row in reading.rows] == [[("Discount Rate", "0.9%")]]


def test_an_execution_with_a_metric_value_and_no_display_string_is_not_used() -> None:
    data = {"rows": [{"Discount Rate": 0.00912}], "row_count": 1}
    assert agent_reading(_headline(), [_built(_headline()), _executed(data)]) is None


def test_an_empty_metric_value_without_a_display_string_reads_as_no_data() -> None:
    data = {"rows": [{"Store": "Boston", "Revenue": None}], "formatted_rows": [{"Store": "Boston"}], "row_count": 1}
    reading = agent_reading(_bar(), [_built(_bar()), _executed(data)])
    assert reading is not None
    assert [(c.value, c.is_attribute) for c in reading.rows[0]] == [("Boston", True), (None, False)]


def test_an_execution_of_another_chart_is_not_used() -> None:
    other = _headline({"fields": {"m0": {"using": "metric/gross_margin"}}})
    assert agent_reading(_headline(), [_built(other), _executed(_AGENT_DATA)]) is None


def test_a_failed_execution_is_not_used() -> None:
    assert agent_reading(_headline(), [_built(_headline()), _executed(_AGENT_DATA, success=False)]) is None


def test_a_chart_the_agent_never_executed_has_no_agent_reading() -> None:
    assert agent_reading(_headline(), [_built(_headline())]) is None


def test_an_execution_that_read_part_of_a_short_chart_is_not_used() -> None:
    assert agent_reading(_bar(), [_built(_bar()), _executed(_BOSTON)]) is not None
    data = {**_BOSTON, "row_count": 3}
    assert agent_reading(_bar(), [_built(_bar()), _executed(data)]) is None


def test_an_execution_of_a_long_chart_gives_only_its_row_count() -> None:
    rows = [{"Store": f"Store {i}", "Revenue": float(i)} for i in range(10)]
    data = {"rows": rows, "row_count": 57, "truncated": True}
    reading = agent_reading(_bar(), [_built(_bar()), _executed(data)])
    assert reading is not None
    assert reading.rows == []
    assert reading.total_rows == 57
    assert reading.source == "agent"


def test_an_execution_marked_truncated_is_not_used() -> None:
    assert agent_reading(_bar(), [_built(_bar()), _executed({**_BOSTON, "truncated": False})]) is not None
    assert agent_reading(_bar(), [_built(_bar()), _executed({**_BOSTON, "truncated": True})]) is None


@pytest.mark.parametrize("row_count", ["absent", None, "57", 10])
def test_a_long_truncated_execution_without_a_valid_row_count_is_not_used(row_count: object) -> None:
    rows = [{"Store": f"Store {i}", "Revenue": float(i)} for i in range(MAX_ROWS + 5)]
    data: dict = {"rows": rows, "truncated": True}
    if row_count != "absent":
        data["row_count"] = row_count
    assert agent_reading(_bar(), [_built(_bar()), _executed(data)]) is None
    untruncated = {"rows": rows, "row_count": row_count} if row_count != "absent" else {"rows": rows}
    reading = agent_reading(_bar(), [_built(_bar()), _executed(untruncated)])
    assert reading is not None
    assert reading.total_rows == MAX_ROWS + 5


@pytest.mark.parametrize("arguments", ["null", "[]", '"viz_1"'])
def test_tool_call_arguments_that_are_not_an_object_are_ignored(arguments: str) -> None:
    built = ToolCallEvent(
        functionName="create_adhoc_visualization",
        functionArguments=arguments,
        result=json.dumps({"status": "success", "ref": "viz_1"}),
    )
    executed = ToolCallEvent(
        functionName="execute_visualization",
        functionArguments=arguments,
        result=json.dumps({"success": True, "data": _AGENT_DATA}),
    )
    assert agent_reading(_headline(), [built, executed]) is None


def test_an_agent_cell_of_text_is_an_attribute_and_a_number_is_not() -> None:
    data = {
        "rows": [{"Store": "Boston", "Revenue": 1.0}],
        "formatted_rows": [{"Store": "Boston", "Revenue": "$1"}],
        "row_count": 1,
    }
    reading = agent_reading(_bar(), [_built(_bar()), _executed(data)])
    assert reading is not None
    assert [(c.title, c.is_attribute) for c in reading.rows[0]] == [("Store", True), ("Revenue", False)]


@pytest.mark.parametrize("ref", [["viz_1"], {"ref": "viz_1"}, 1, None])
def test_an_execution_with_a_ref_that_is_not_text_is_ignored(ref: object) -> None:
    executed = _event("execute_visualization", {"visualization_ref": ref}, {"success": True, "data": _AGENT_DATA})
    assert agent_reading(_headline(), [_built(_headline()), executed]) is None


def test_an_execution_of_a_chart_built_under_another_ref_is_not_used() -> None:
    assert agent_reading(_headline(), [_built(_headline(), ref="viz_1"), _executed(_AGENT_DATA, ref="viz_2")]) is None


def test_a_built_chart_that_is_not_a_valid_visualization_is_not_matched() -> None:
    invalid = _event(
        "create_adhoc_visualization",
        {"visualization": {"type": "headline_chart"}, "show_to_user": True},
        {"status": "success", "ref": "viz_1"},
    )
    assert agent_reading(_headline(), [invalid, _executed(_AGENT_DATA)]) is None


def test_a_text_cell_without_a_display_string_is_read_as_its_raw_text() -> None:
    data = {
        "rows": [{"Store": "Boston", "Revenue": 1.0}],
        "formatted_rows": [{"Revenue": "$1"}],
        "row_count": 1,
    }
    reading = agent_reading(_bar(), [_built(_bar()), _executed(data)])
    assert reading is not None
    assert [(c.value, c.is_attribute) for c in reading.rows[0]] == [("Boston", True), ("$1", False)]


@pytest.mark.parametrize("rows", [None, "Boston", [["Boston", 1.0]]])
def test_an_execution_whose_rows_are_not_a_list_of_objects_is_not_used(rows: object) -> None:
    data = {"rows": rows, "row_count": 1}
    assert agent_reading(_bar(), [_built(_bar()), _executed(data)]) is None


def test_the_last_execution_of_the_chart_wins() -> None:
    first = {**_AGENT_DATA, "formatted_rows": [{"Discount Rate": "1.0%"}]}
    reading = agent_reading(_headline(), [_built(_headline()), _executed(first), _executed(_AGENT_DATA)])
    assert reading is not None
    assert reading.rows[0][0].value == "0.9%"


def _ranked(strict: object) -> dict:
    ranking = {"type": "ranking_filter", "using": "m0", "attribute": "d0", "top": 1}
    return {**ranking, "strict_limit_of_rows": strict} if strict != "absent" else ranking


def _ranked_bar(strict: object) -> CreatedVisualization:
    spec = _bar().model_dump(mode="json", by_alias=True, exclude_none=True)
    spec["query"]["filter_by"] = {"rank": _ranked(strict)}
    return CreatedVisualization.model_validate(spec)


def _built_raw(spec: dict, ref: str = "viz_1") -> ToolCallEvent:
    return _event(
        "create_adhoc_visualization", {"visualization": spec, "show_to_user": True}, {"status": "success", "ref": ref}
    )


def test_a_key_the_agent_sent_as_null_and_the_stored_chart_dropped_still_matches() -> None:
    shown = _ranked_bar("absent")
    sent = shown.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"id"})
    sent["query"]["filter_by"]["rank"]["strict_limit_of_rows"] = None
    data = {
        "rows": [{"Store": "Boston", "Revenue": 1.0}],
        "formatted_rows": [{"Store": "Boston", "Revenue": "$1"}],
        "row_count": 1,
    }
    reading = agent_reading(shown, [_built_raw(sent), _executed(data)])
    assert reading is not None
    assert reading.source == "agent"


def test_a_key_the_agent_set_that_the_shown_chart_lacks_is_another_chart() -> None:
    shown = _ranked_bar("absent")
    sent = shown.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"id"})
    assert agent_reading(shown, [_built_raw(sent), _executed(_BOSTON)]) is not None
    sent["query"]["filter_by"]["rank"]["strict_limit_of_rows"] = True
    assert agent_reading(shown, [_built_raw(sent), _executed(_BOSTON)]) is None
