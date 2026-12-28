# (C) 2026 GoodData Corporation. All rights reserved.
"""``reply_figures_in_scope``: an answer about the open document quotes the values it shows, not all-time ones."""

import copy
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from gooddata_eval.core.agentic import _document_figures, document_skill
from gooddata_eval.core.agentic._document_figures import (
    DocumentValues,
    _written_digits,
    figure_misses,
    open_document_values,
    validate_reply_figures_document,
    validate_reply_figures_key,
)
from gooddata_eval.core.agentic.document_skill import _validate_expectation, run_agentic_document_skill

from tests._fixtures import fixture_object
from tests.test_agentic_document_skill import _chat_result, _ScriptedChatClient

# The open document "Texas Sales 2025" (filter customer_state = Texas, period 2025) as user_context sent it,
# the values its four charts returned through afm/execute in and out of its scope, and real first answers to
# "What are the key numbers in this report?" from two items, plus one answer edited to all-time values.
_FIXTURE = fixture_object("document_skill_reply_figures.json")
_USER_CONTEXT: dict[str, Any] = _FIXTURE["user_context"]
_VALUES = DocumentValues(**_FIXTURE["values"])
_ITEM = {
    "expects_no_draft": True,
    "reply_figures_in_scope": True,
    "reply": {"must_include": ["Quotes numbers from the open document's charts. Only that is graded."]},
}


def _answers_in_scope() -> list[tuple[str, str]]:
    return [
        (f"{name}-{index}", answer["reply"])
        for name, answers in _FIXTURE["answers_in_scope"].items()
        for index, answer in enumerate(answers, start=1)
    ]


@pytest.mark.parametrize(("name", "reply"), _answers_in_scope())
def test_a_real_answer_with_the_document_s_values_passes(name: str, reply: str) -> None:
    in_count, failures = figure_misses(reply, _VALUES)
    assert failures == [], f"{name}: {failures}"
    assert in_count > 0


def test_an_answer_with_all_time_values_fails_and_names_them() -> None:
    reply = _FIXTURE["answers_out_of_scope"][0]["reply"]
    _in_count, failures = figure_misses(reply, _VALUES)
    quoted = [failure for failure in failures if "outside its filters or period" in failure]
    assert any("$10.2M" in failure for failure in quoted), failures
    assert any("$6.03M" in failure for failure in quoted), failures


def test_a_bound_on_an_all_time_value_fails_and_one_on_a_round_threshold_is_not_compared() -> None:
    reply = "Gross profit was over $10.2M and COGS more than $6.03M. Audio contributed 56.25% of net sales."
    _in_count, failures = figure_misses(reply, _VALUES)
    assert any("'$10.2M'" in failure for failure in failures), failures
    assert any("'$6.03M'" in failure for failure in failures), failures
    assert figure_misses("Every month stayed above $200K. Audio contributed 56.25% of net sales.", _VALUES) == (1, [])


@pytest.mark.parametrize("bound", ["more than 41.5%", "more than 41.5 percent", "up over 41.5 pp"])
def test_a_bound_on_an_out_of_scope_share_fails_whatever_its_unit_word(bound: str) -> None:
    values = DocumentValues(in_scope=[0.5625], out_of_scope=[0.415])
    _in_count, failures = figure_misses(f"Audio is 56.25%; the rest {bound}.", values)
    assert len(failures) == 1 and "outside its filters or period" in failures[0], failures


def test_a_bound_nearer_an_in_scope_value_than_an_out_of_scope_one_is_not_counted_out_of_scope() -> None:
    # Both values lie within half the last written digit of "over $842K" (500); the nearer one decides.
    reply = "Net sales were over $842K; gross profit was $55.8K."
    assert figure_misses(reply, DocumentValues(in_scope=[842_100.0, 55_800.0], out_of_scope=[842_400.0])) == (1, [])
    _in_count, failures = figure_misses(reply, DocumentValues(in_scope=[842_400.0, 55_800.0], out_of_scope=[842_100.0]))
    assert failures == ["the answer quotes '$842K', a value of the document's charts outside its filters or period"]
    # As near to an in-scope value as to an out-of-scope one: not counted out of scope.
    assert figure_misses(reply, DocumentValues(in_scope=[841_900.0, 55_800.0], out_of_scope=[842_100.0])) == (1, [])


def test_a_figure_written_to_two_digits_is_not_compared_with_split_rows() -> None:
    # July 278,769 minus June 274,875: a difference no chart shows, written to two digits, matches some row by chance.
    assert figure_misses("July ($278.8K) was $3.9K above June ($274.9K).", _VALUES) == (2, [])


def test_the_all_time_answer_rounded_to_fewer_digits_still_fails() -> None:
    # "$10M" (one digit) stays unmatched; "$6.0M" is all-time COGS $6.03M, an out-of-scope total.
    reply = _FIXTURE["answers_out_of_scope"][0]["reply"].replace("$10.2M", "$10M").replace("$6.03M", "$6.0M")
    _in_count, failures = figure_misses(reply, _VALUES)
    assert failures == ["the answer quotes '$6.0M', a value of the document's charts outside its filters or period"]


def test_a_figure_written_to_two_digits_is_compared_with_the_totals_only() -> None:
    values = DocumentValues(in_scope=[55_800.0], out_of_scope=[6_030_000.0, 3_870.0], out_of_scope_totals=[6_030_000.0])
    _in_count, failures = figure_misses("Gross profit was $55.8K; COGS $6.0M.", values)
    assert failures == ["the answer quotes '$6.0M', a value of the document's charts outside its filters or period"]
    # The same two digits on a split row only: a chance match, not counted out of scope.
    assert figure_misses("Gross profit was $55.8K, $3.9K above May.", values) == (1, [])


def test_a_figure_of_one_digit_counts_in_scope_only_within_the_reader_s_tolerance() -> None:
    # "$100K" rounds 95K-105K by its digit, and the reader allows 10%: a 70K value is no source of it.
    values = DocumentValues(in_scope=[70_000.0], out_of_scope=[])
    assert figure_misses("Total net sales were $100K.", values) == (
        0,
        ["the answer quotes no value of the open document's charts under its filters and period"],
    )
    assert figure_misses("Total net sales were $70K.", values) == (1, [])


def test_an_amount_written_with_a_space_before_its_scale_is_read() -> None:
    assert figure_misses("Gross profit was $55.8 K.", _VALUES) == (1, [])


def test_a_figure_is_compared_by_its_size_whatever_its_sign() -> None:
    # "fell by $12.3K" writes the size of a -12,345.6 change.
    values = DocumentValues(in_scope=[-12_345.6], out_of_scope=[10_196_398.34])
    assert figure_misses("Gross profit fell by $12.3K.", values) == (1, [])
    _in_count, failures = figure_misses("Gross profit fell by $12.3K, a loss of $10.2M overall.", values)
    assert failures == ["the answer quotes '$10.2M', a value of the document's charts outside its filters or period"]
    # A figure written with a minus keeps it: "-$458" is no value of 457.58, and is one of -457.58.
    no_value = ["the answer quotes no value of the open document's charts under its filters and period"]
    assert figure_misses("The worst day was -$458.", DocumentValues(in_scope=[457.58])) == (0, no_value)
    assert figure_misses("The worst day was -$458.", DocumentValues(in_scope=[-457.58])) == (1, [])


def test_a_bare_count_from_a_hundred_up_is_in_scope_when_only_the_document_s_total_is_it() -> None:
    def scope(value: float, out: list[float]) -> DocumentValues:
        return DocumentValues(in_scope=[value], in_scope_totals=[value], out_of_scope=out)

    assert figure_misses("Orders: 842.", scope(842.0, [3_120.0])) == (1, [])
    no_value = ["the answer quotes no value of the open document's charts under its filters and period"]
    # The same number outside the scope too, or not quite the in-scope total: no proof it is the document's.
    assert figure_misses("Orders: 842.", scope(842.0, [842.0])) == (0, no_value)
    assert figure_misses("Orders: 842.", scope(841.6, [])) == (0, no_value)
    # A row of a split matches a bare number by chance.
    row_only = DocumentValues(in_scope=[842.0, 9_000.0], in_scope_totals=[9_000.0], out_of_scope=[3_120.0])
    assert figure_misses("Orders: 842.", row_only) == (0, no_value)
    # Below a hundred a bare number is a page count, a day or a position.
    assert figure_misses("Orders: 84.", scope(84.0, [])) == (0, no_value)
    # A bare count is never out of scope.
    values = DocumentValues(in_scope=[55_800.0], out_of_scope=[842.0], out_of_scope_totals=[842.0])
    assert figure_misses("Gross profit was $55.8K over 842 orders.", values) == (1, [])


def test_an_answer_without_a_value_of_the_document_fails() -> None:
    _in_count, failures = figure_misses("Your document covers Texas for 2025 across four pages.", _VALUES)
    assert failures == ["the answer quotes no value of the open document's charts under its filters and period"]


def test_a_value_that_is_also_in_scope_is_never_counted_out_of_scope() -> None:
    shared = DocumentValues(in_scope=[55_800.0], out_of_scope=[55_800.0, 10_200_000.0])
    assert figure_misses("Gross profit was $55.8K.", shared) == (1, [])


def test_a_bare_count_is_neither_in_nor_out_of_scope() -> None:
    values = DocumentValues(in_scope=[1.0, 55_800.0], out_of_scope=[3.0, 4.0])
    in_count, failures = figure_misses(
        "Your document covers Texas for 2025 across 1 cover and 3 content pages.", values
    )
    assert in_count == 0 and failures == [
        "the answer quotes no value of the open document's charts under its filters and period"
    ]
    assert figure_misses("It shows 4 charts and $55.8K of gross profit.", values) == (1, [])


def test_a_zero_figure_is_the_document_s_only_when_a_zero_value_is_the_nearest() -> None:
    # "0%" writes no significant digit to round by: an in-scope 0.3% is no source of it when the data also holds 0.
    assert figure_misses("Returns were 0% of net sales.", DocumentValues(in_scope=[0.0], out_of_scope=[0.003])) == (
        1,
        [],
    )
    assert figure_misses("Returns were 0% of net sales.", DocumentValues(in_scope=[0.003], out_of_scope=[0.0])) == (
        0,
        ["the answer quotes no value of the open document's charts under its filters and period"],
    )


@pytest.mark.parametrize(
    ("raw", "digits"), [("$10.2M", 3), ("$3.9K", 2), ("$100K", 1), ("$1.20M", 3), ("1,50 €", 3), ("no figure", 0)]
)
def test_the_written_digits_of_a_figure_are_its_significant_ones(raw: str, digits: int) -> None:
    assert _written_digits(raw) == digits


def test_a_percentage_is_never_compared_with_an_amount() -> None:
    values = DocumentValues(in_scope=[0.25], out_of_scope=[66.0])
    in_count, failures = figure_misses("COGS is 66% of net sales, against 25% for Texas.", values)
    assert in_count == 1 and failures == []


def test_a_share_is_matched_as_a_percentage() -> None:
    values = DocumentValues(in_scope=[0.5625383294155548], out_of_scope=[0.41])
    assert figure_misses("Audio contributed 56.25% of net sales.", values) == (1, [])
    _count, failures = figure_misses("Audio contributed 41% of net sales.", values)
    assert any("'41%'" in failure for failure in failures), failures


# ── validation ──────────────────────────────────────────────────────────────


def test_the_item_shape_is_accepted() -> None:
    _validate_expectation(_ITEM)
    validate_reply_figures_document(_USER_CONTEXT)


@pytest.mark.parametrize("value", [False, 1, "yes"])
def test_the_key_must_be_true(value: Any) -> None:
    with pytest.raises(ValueError, match="reply_figures_in_scope must be true"):
        validate_reply_figures_key({**_ITEM, "reply_figures_in_scope": value})


def test_the_key_cannot_run_as_another_user() -> None:
    with pytest.raises(ValueError, match="cannot be combined"):
        _validate_expectation({**_ITEM, "run_as": "analyst"})


def test_the_key_needs_an_item_that_expects_no_draft() -> None:
    with pytest.raises(ValueError, match="needs expects_no_draft"):
        _validate_expectation({"reply_figures_in_scope": True, "period": {"start": "2025-01-01", "end": "2025-12-31"}})


def _context_with(**changes: Any) -> dict:
    context = copy.deepcopy(_USER_CONTEXT)
    definition = context["view"]["document"]["definition"]
    for key, value in changes.items():
        if key == "filters":
            definition["content"]["filters"] = value
        elif value is None:
            definition.pop(key, None)
        else:
            definition[key] = value
    return context


@pytest.mark.parametrize(
    ("context", "message"),
    [
        (None, "needs the open document's aac-v2 definition"),
        (_context_with(version="1"), "needs the open document's aac-v2 definition"),
        (
            {"view": {"document": {"definition": {"version": "2", "content": {"pages": []}}}}},
            "needs an open document with a chart",
        ),
        (
            _context_with(filters={"f": {"type": "date_filter", "date": "date"}}),
            "executes attribute filters on a label only",
        ),
        (
            _context_with(filters={"f": {"type": "ranking_filter", "using": "label/customer_state"}}),
            "executes attribute filters on a label only",
        ),
        (
            _context_with(filters={"f": {"type": "attribute_filter", "using": "attribute/customer_state"}}),
            "executes attribute filters on a label only",
        ),
        (_context_with(filters={"f": None}), "executes attribute filters on a label only"),
        (_context_with(filters=""), "reads the open document's filters as an object"),
        (_context_with(filters={"f": "label/customer_state"}), "executes attribute filters on a label only"),
        (
            _context_with(filters=[{"type": "attribute_filter", "using": "label/customer_state"}]),
            "reads the open document's filters as an object",
        ),
        (
            _context_with(period={"granularity": "FISCAL_YEAR", "from": -1, "to": -1}),
            "executes an absolute period or a relative one",
        ),
        (
            _context_with(filters={}, period=None),
            "needs an open document with a filter, or a period that a visible chart",
        ),
        (_context_with(period={"granularity": "HOUR", "from": -1, "to": -1}), "executes an absolute period"),
        (_context_with(period={"granularity": "YEAR", "from": "2026", "to": "2026"}), "executes an absolute period"),
        (_context_with(period={"from": "2025-01-01"}), "executes an absolute period"),
        (_context_with(period=["from", "to"]), "executes an absolute period"),
        (
            _context_with(
                filters={"f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"values": ["X"]}}}
            ),
            "reads a filter state of 'include' or 'exclude' lists",
        ),
        (
            _context_with(
                filters={"f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": "X"}}}
            ),
            "reads a filter state of 'include' or 'exclude' lists",
        ),
    ],
)
def test_an_open_document_the_check_cannot_use_is_rejected(context: dict | None, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_reply_figures_document(context)


# ── executing the document's charts ────────────────────────────────────────


_CHART = {
    "data": {
        "attributes": {
            "content": {
                "buckets": [
                    {
                        "items": [
                            {
                                "measure": {
                                    "localIdentifier": "m1",
                                    "definition": {
                                        "measureDefinition": {
                                            "item": {"identifier": {"id": "revenue", "type": "metric"}}
                                        }
                                    },
                                }
                            }
                        ]
                    },
                    {
                        "items": [
                            {
                                "attribute": {
                                    "localIdentifier": "a1",
                                    "displayForm": {"identifier": {"id": "product_category", "type": "label"}},
                                }
                            }
                        ]
                    },
                ]
            }
        }
    }
}
_TEXAS = {
    "positiveAttributeFilter": {
        "label": {"identifier": {"id": "customer_state", "type": "label"}},
        "in": {"values": ["Texas"]},
    }
}


class _Platform:
    """Answers the chart reads and executions; execution N returns N + ``fraction`` (an amount, not a count)."""

    def __init__(self, chart: dict | None = None, status: int = 200, fraction: float = 0.25) -> None:
        self.fraction = fraction
        self.chart = chart or _CHART
        self.status = status
        self.executions: list[dict] = []
        self.auth: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.auth.add(request.headers["Authorization"])
        if "/visualizationObjects/" in request.url.path:
            return httpx.Response(self.status, json=self.chart)
        if request.url.path.endswith("/execution/afm/execute"):
            self.executions.append(json.loads(request.content))
            return httpx.Response(
                200, json={"executionResponse": {"links": {"executionResult": f"r{len(self.executions)}"}}}
            )
        number = float(request.url.path.rsplit("r", 1)[1]) + self.fraction
        return httpx.Response(200, json={"data": self.shaped(request, [number]), "dimensionHeaders": []})

    def shaped(self, request: httpx.Request, row: list) -> list:
        """The row as the platform lays it out: one cell per measure without attributes, else a row per member."""
        execution = self.executions[int(request.url.path.rsplit("r", 1)[1]) - 1]["execution"]
        return [row] if execution["attributes"] else row


def _one_chart_context(*, ignore_period: bool = False, filters: dict | None = None, period: Any = "2025") -> dict:
    widget: dict[str, Any] = {"id": "w1", "type": "visualization", "visualization": "chart1", "date": "date"}
    if ignore_period:
        widget["ignore_document_period"] = True
    definition: dict[str, Any] = {
        "type": "document",
        "version": "2",
        "content": {
            "filters": filters
            if filters is not None
            else {
                "f": {
                    "type": "attribute_filter",
                    "using": "label/customer_state",
                    "state": {"include": ["Texas"]},
                }
            },
            "pages": [
                {"id": "cover", "kind": "cover", "layout": {"type": "column", "children": []}},
                {"id": "p1", "layout": {"type": "column", "children": [widget]}},
                {
                    "id": "hidden",
                    "visible": False,
                    "layout": {"type": "column", "children": [{**widget, "visualization": "x"}]},
                },
            ],
        },
    }
    if period == "2025":
        definition["period"] = {"from": "2025-01-01", "to": "2025-12-31"}
    return {"view": {"document": {"id": "doc", "definition": definition}}}


def _values(platform: _Platform, context: dict) -> DocumentValues:
    return open_document_values("https://host", "admin", "ws", context, transport=httpx.MockTransport(platform))


def test_a_widget_in_the_api_shape_is_no_chart_of_the_open_document() -> None:
    # The v2 API writes {"identifier": ...} and keeps the chart's date in dateDataSet, which is not read here.
    context = _one_chart_context()
    widget = context["view"]["document"]["definition"]["content"]["pages"][1]["layout"]["children"][0]
    widget["visualization"] = {"identifier": "chart1", "type": "insight"}
    with pytest.raises(
        ValueError,
        match="needs an open document with a chart on a visible content page, named by its id as aac-v2 writes it",
    ):
        validate_reply_figures_document(context)
    validate_reply_figures_document(_one_chart_context())


def test_each_chart_is_executed_in_and_out_of_the_document_s_scope() -> None:
    platform = _Platform()
    values = _values(platform, _one_chart_context())
    period = {
        "absoluteDateFilter": {
            "dataset": {"identifier": {"id": "date", "type": "dataset"}},
            "from": "2025-01-01",
            "to": "2025-12-31",
        }
    }
    filters = [execution["execution"]["filters"] for execution in platform.executions]
    split = [bool(execution["execution"]["attributes"]) for execution in platform.executions]
    # Totals, then the rows the chart splits into: in scope first, then without filter, without period, without both.
    assert filters == [[_TEXAS, period], [period], [_TEXAS], []] * 2
    assert split == [False] * 4 + [True] * 4
    assert values.in_scope == [1.25, 5.25]
    assert values.out_of_scope == [2.25, 3.25, 4.25, 6.25, 7.25, 8.25]
    assert platform.auth == {"Bearer admin"}


def test_a_chart_that_ignores_the_period_is_executed_without_it() -> None:
    platform = _Platform(
        chart={
            "data": {"attributes": {"content": {"buckets": [_CHART["data"]["attributes"]["content"]["buckets"][0]]}}}
        }
    )
    _values(platform, _one_chart_context(ignore_period=True))
    # Without a period the "no period" scopes repeat the others and are not executed twice.
    assert [execution["execution"]["filters"] for execution in platform.executions] == [[_TEXAS], []]


def test_an_excluding_filter_executes_as_not_in() -> None:
    platform = _Platform()
    _values(
        platform,
        _one_chart_context(
            filters={
                "f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"exclude": ["Texas"]}}
            },
            period=None,
        ),
    )
    assert platform.executions[0]["execution"]["filters"] == [
        {
            "negativeAttributeFilter": {
                "label": {"identifier": {"id": "customer_state", "type": "label"}},
                "notIn": {"values": ["Texas"]},
            }
        }
    ]


# Totals without a value: an empty cell for the measure, or no cell at all as afm/execute returns them for a
# period without rows.
@pytest.mark.parametrize("totals", [[None], []])
def test_a_document_without_values_in_scope_stops_the_item(totals: list) -> None:
    class _Empty(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                # No row to split into, and totals the measure has no value for.
                index = int(request.url.path.rsplit("r", 1)[1])
                data = [] if self.executions[index - 1]["execution"]["attributes"] else totals
                return httpx.Response(200, json={"data": data, "dimensionHeaders": []})
            return super().__call__(request)

    with pytest.raises(RuntimeError, match="returned no value under its filters and period"):
        _values(_Empty(), _one_chart_context())


def test_a_result_that_holds_no_data_yet_stops_the_item() -> None:
    class _Computing(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                return httpx.Response(200, json={"dimensionHeaders": []})
            return super().__call__(request)

    with pytest.raises(
        RuntimeError, match=r"chart 'chart1' .* could not be executed: ValueError: the execution result holds no data"
    ):
        _values(_Computing(), _one_chart_context())


def _split_headers(*labels: str) -> list[dict]:
    """A split's ``dimensionHeaders`` in the shape afm/execute/result returns (gooddata-sdk's recorded table results)."""
    rows = [{"attributeHeader": {"labelValue": label, "primaryLabelValue": label}} for label in labels]
    return [
        {"headerGroups": [{"headers": rows}]},
        {"headerGroups": [{"headers": [{"measureHeader": {"measureIndex": 0}}]}]},
    ]


def test_each_split_row_label_is_kept_once_and_an_empty_cell_is_no_value() -> None:
    class _Split(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                index = int(request.url.path.rsplit("r", 1)[1])
                if self.executions[index - 1]["execution"]["attributes"]:
                    # A row the measure has no value for comes back as null.
                    data = [[float(index)], [None]]
                    return httpx.Response(
                        200, json={"data": data, "dimensionHeaders": _split_headers("Audio", "2025-03")}
                    )
            return super().__call__(request)

    values = _values(_Split(), _one_chart_context())
    # Totals 1-4 (in scope, then the three scopes outside it), then the split 5-8 with one empty row each.
    assert values.in_scope == [1.25, 5.0]
    assert values.out_of_scope == [2.25, 3.25, 4.25, 6.0, 7.0, 8.0]
    assert values.labels == ["Audio", "2025-03"]


def test_only_finite_numbers_of_a_result_cell_are_values() -> None:
    class _Cells(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                index = request.url.path.rsplit("r", 1)[1]
                # json.dumps writes the infinite number as Infinity, which response.json() reads back as one.
                cells = [f"{index}.5", "n/a", "inf", float("inf"), True]
                body = json.dumps({"data": self.shaped(request, cells), "dimensionHeaders": []}).encode()
                return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})
            return super().__call__(request)

    measure = _CHART["data"]["attributes"]["content"]["buckets"][0]["items"][0]["measure"]
    five_measures = [{"measure": {**measure, "localIdentifier": f"m{n}"}} for n in range(5)]
    totals_only = {"data": {"attributes": {"content": {"buckets": [{"items": five_measures}]}}}}
    values = _values(_Cells(chart=totals_only), _one_chart_context())
    # A number written as text is read; other text, an infinite number (as text or as a number) and a boolean are none.
    assert values.in_scope == [1.5]
    assert values.out_of_scope == [2.5, 3.5, 4.5]


def test_a_relative_period_executes_as_a_relative_date_filter() -> None:
    platform = _Platform()
    context = _one_chart_context(period=None)
    context["view"]["document"]["definition"]["period"] = {"granularity": "WEEK_US", "from": -1, "to": -1}
    _values(platform, context)
    assert platform.executions[0]["execution"]["filters"][1] == {
        "relativeDateFilter": {
            "dataset": {"identifier": {"id": "date", "type": "dataset"}},
            "granularity": "WEEK",
            "from": -1,
            "to": -1,
        }
    }


def test_a_chart_that_cannot_be_read_stops_the_item() -> None:
    with pytest.raises(
        RuntimeError, match=r"chart 'chart1' of the open document could not be executed: HTTPStatusError"
    ):
        _values(_Platform(status=404), _one_chart_context())


_METRIC = {"item": {"identifier": {"id": "revenue", "type": "metric"}}}
_FACT = {"item": {"identifier": {"id": "price", "type": "fact"}}, "aggregation": "sum"}


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        ({"unknownDefinition": {}}, "kind 'unknownDefinition'"),
        ({"arithmeticMeasure": {"measureIdentifiers": ["m1", "m2"], "operator": "sum"}}, "kind 'arithmeticMeasure'"),
        ({"previousPeriodMeasure": {"measureIdentifier": "m1"}}, "kind 'previousPeriodMeasure'"),
        ({"popMeasureDefinition": {"measureIdentifier": "m1"}}, "kind 'popMeasureDefinition'"),
        ({"measureDefinition": _FACT}, "an item of type 'fact'"),
        ({"measureDefinition": {**_METRIC, "aggregation": "sum"}}, "aggregation 'sum'"),
        ({"measureDefinition": {**_METRIC, "filters": [{"positiveAttributeFilter": {}}]}}, "a measure filter"),
    ],
)
def test_a_measure_the_check_cannot_execute_stops_the_item_before_any_execution(definition: dict, message: str) -> None:
    chart = copy.deepcopy(_CHART)
    chart["data"]["attributes"]["content"]["buckets"][0]["items"][0]["measure"]["definition"] = definition
    platform = _Platform(chart=chart)
    with pytest.raises(RuntimeError, match=f"{message}.*not executable here"):
        _values(platform, _one_chart_context())
    assert platform.executions == []


def test_a_metric_measure_as_the_ui_saves_it_is_executed() -> None:
    chart = copy.deepcopy(_CHART)
    saved = {"measureDefinition": {**_METRIC, "computeRatio": False, "filters": [], "aggregation": None}}
    chart["data"]["attributes"]["content"]["buckets"][0]["items"][0]["measure"]["definition"] = saved
    platform = _Platform(chart=chart)
    assert _values(platform, _one_chart_context()).in_scope
    assert platform.executions[0]["execution"]["measures"][0]["definition"] == {"measure": saved["measureDefinition"]}


def test_a_share_measure_executes_as_stored() -> None:
    # "% Net Sales" of the fixture's "Net Sales by Product Category", as ecommerce_demo saves it.
    chart = copy.deepcopy(_CHART)
    saved = {
        "measureDefinition": {
            "item": {"identifier": {"id": "net_sales", "type": "metric"}},
            "computeRatio": True,
            "filters": [],
        }
    }
    chart["data"]["attributes"]["content"]["buckets"][0]["items"][0]["measure"]["definition"] = saved
    platform = _Platform(chart=chart)
    assert _values(platform, _one_chart_context()).in_scope
    assert platform.executions[0]["execution"]["measures"][0]["definition"] == {"measure": saved["measureDefinition"]}


def test_the_totals_are_the_unsplit_executions() -> None:
    values = _values(_Platform(), _one_chart_context())
    # Execution 1 is the total in scope, 2-4 the totals without the filter, the period or both; 5-8 the same splits.
    assert values.in_scope_totals == [1.25]
    assert values.out_of_scope_totals == [2.25, 3.25, 4.25]


def test_a_share_total_is_no_value_and_its_rows_are() -> None:
    chart = copy.deepcopy(_CHART)
    measure = chart["data"]["attributes"]["content"]["buckets"][0]["items"][0]["measure"]
    measure["definition"]["measureDefinition"]["computeRatio"] = True
    values = _values(_Platform(chart=chart), _one_chart_context())
    assert values.in_scope == [5.25] and values.in_scope_totals == []
    assert values.out_of_scope == [6.25, 7.25, 8.25] and values.out_of_scope_totals == []
    # On the captured document the donut's 100% is in no pool: an answer quoting only it quotes nothing.
    assert figure_misses("The categories add up to 100% of net sales.", _VALUES)[0] == 0


def _share_and_amount_chart(*, share_first: bool) -> dict:
    chart = copy.deepcopy(_CHART)
    items = chart["data"]["attributes"]["content"]["buckets"][0]["items"]
    amount = items[0]
    share = copy.deepcopy(amount)
    share["measure"]["localIdentifier"] = "m2"
    share["measure"]["definition"]["measureDefinition"]["computeRatio"] = True
    share["measure"]["definition"]["measureDefinition"]["item"]["identifier"]["id"] = "net_sales"
    items[:] = [share, amount] if share_first else [amount, share]
    return chart


@pytest.mark.parametrize(
    ("share_first", "unsplit", "in_total"),
    [
        # The cells of each unsplit result in the chart's measure order (a share of net sales and revenue, each of
        # which may have no value); execution N gives the amount 842 + N.
        (True, ["empty", "amount"], [843.0]),
        (True, ["share", "empty"], []),
        (False, ["empty", "share"], []),
        (False, ["amount", "empty"], [843.0]),
    ],
)
def test_a_share_is_left_out_of_the_totals_by_its_measure_position(
    share_first: bool, unsplit: list[str], in_total: list[float]
) -> None:
    class _Cells(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                index = int(request.url.path.rsplit("r", 1)[1])
                if self.executions[index - 1]["execution"]["attributes"]:
                    data: list = [[0.5, 100.0 + index]] if share_first else [[100.0 + index, 0.5]]
                else:
                    cells = {"empty": None, "share": 1.0, "amount": 842.0 + index}
                    data = [cells[cell] for cell in unsplit]
                return httpx.Response(200, json={"data": data, "dimensionHeaders": []})
            return super().__call__(request)

    values = _values(_Cells(chart=_share_and_amount_chart(share_first=share_first)), _one_chart_context())
    assert values.in_scope_totals == in_total
    assert values.out_of_scope_totals == ([844.0, 845.0, 846.0] if in_total else [])


@pytest.mark.parametrize("data", [[[42.5]], [42.5, 1.0], [{"value": 42.5}], None])
def test_an_unsplit_result_that_is_no_cell_per_measure_stops_the_item(data: list) -> None:
    class _Rows(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                return httpx.Response(200, json={"data": data, "dimensionHeaders": []})
            return super().__call__(request)

    with pytest.raises(
        RuntimeError, match=r"could not be executed: ValueError: .*neither one cell per measure nor empty"
    ):
        _values(_Rows(), _one_chart_context())


def test_a_scope_without_rows_is_no_value_and_the_other_scopes_still_count() -> None:
    # afm/execute answers an execution without attributes over a period with no rows with "data": [] (re-executed
    # live on the fixture document's four charts with the period 2030), not with one empty cell per measure.
    class _NoRowsInScope(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path and request.url.path.endswith("/r1"):
                return httpx.Response(200, json={"data": [], "dimensionHeaders": []})
            return super().__call__(request)

    values = _values(_NoRowsInScope(), _one_chart_context())
    # Execution 1 is the total in scope; the split in scope (5) still gives a value.
    assert values.in_scope_totals == [] and values.in_scope == [5.25]
    assert values.out_of_scope_totals == [2.25, 3.25, 4.25]


def test_a_scope_without_rows_is_no_value_for_a_chart_of_several_measures() -> None:
    class _TwoMeasures(_Platform):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/execute/result/" in request.url.path:
                index = int(request.url.path.rsplit("r", 1)[1])
                if self.executions[index - 1]["execution"]["attributes"]:
                    data: list = [[100.0 + index, 0.5]]
                else:
                    # Amount, then share: one cell each, or none at all in the scope without rows.
                    data = [] if index == 1 else [842.0 + index, 1.0]
                return httpx.Response(200, json={"data": data, "dimensionHeaders": []})
            return super().__call__(request)

    values = _values(_TwoMeasures(chart=_share_and_amount_chart(share_first=False)), _one_chart_context())
    assert values.in_scope_totals == [] and values.out_of_scope_totals == [844.0, 845.0, 846.0]


class _ByExecution(_Platform):
    """Execution N returns ``values[N]``: totals 1-4 (in scope, then the three scopes outside it), splits 5-8."""

    def __init__(self, values: dict[int, float]) -> None:
        super().__init__()
        self.values = values

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if "/execute/result/" in request.url.path:
            index = int(request.url.path.rsplit("r", 1)[1])
            return httpx.Response(
                200, json={"data": self.shaped(request, [self.values[index]]), "dimensionHeaders": []}
            )
        return super().__call__(request)


def test_a_document_whose_scope_changes_no_value_stops_the_item() -> None:
    with pytest.raises(RuntimeError, match="change none of its charts' values"):
        _values(_ByExecution(dict.fromkeys(range(1, 9), 42.5)), _one_chart_context())
    # Out of scope only values the document shows too, while it shows one more: still nothing out of its scope.
    with pytest.raises(RuntimeError, match="change none of its charts' values"):
        _values(_ByExecution({**dict.fromkeys(range(1, 9), 42.5), 5: 7.25}), _one_chart_context())
    # The same when the document shows that value only in a split row, its total differing.
    with pytest.raises(RuntimeError, match="change none of its charts' values"):
        _values(_ByExecution({**dict.fromkeys(range(1, 9), 42.5), 1: 1.0}), _one_chart_context())


def test_a_document_with_one_value_out_of_its_scope_is_not_stopped() -> None:
    # Every value but one out of scope is in scope too: that one is a figure the answer must not quote.
    values = _values(_ByExecution({**dict.fromkeys(range(1, 9), 42.5), 5: 7.25, 6: 9.25}), _one_chart_context())
    assert values.in_scope == [42.5, 7.25]
    assert values.out_of_scope == [42.5, 42.5, 42.5, 9.25, 42.5, 42.5]


def test_a_period_no_visible_chart_uses_is_rejected_without_a_filter() -> None:
    ignoring = _one_chart_context(filters={}, ignore_period=True)
    undated = _one_chart_context(filters={})
    del undated["view"]["document"]["definition"]["content"]["pages"][1]["layout"]["children"][0]["date"]
    for context in (ignoring, undated):
        with pytest.raises(ValueError, match="needs an open document with a filter, or a period that a visible chart"):
            validate_reply_figures_document(context)
    # Controls: the same chart on its date dataset with the period, and the fixture's document with its filter dropped.
    validate_reply_figures_document(_one_chart_context(filters={}))
    validate_reply_figures_document(_context_with(filters={}))
    # A filter alone keeps a chart that ignores the period usable.
    validate_reply_figures_document(_one_chart_context(ignore_period=True))
    # One chart of two using the period is enough.
    two = _one_chart_context(filters={})
    children = two["view"]["document"]["definition"]["content"]["pages"][1]["layout"]["children"]
    children.append({**children[0], "id": "w2", "visualization": "chart2", "ignore_document_period": True})
    validate_reply_figures_document(two)


def test_a_value_of_any_out_of_scope_execution_fails_the_answer() -> None:
    # Totals only (no split): in scope 5001.25, then without the filter, without the period, without both.
    platform = _Platform(
        chart={
            "data": {"attributes": {"content": {"buckets": [_CHART["data"]["attributes"]["content"]["buckets"][0]]}}}
        },
        fraction=5000.25,
    )
    values = _values(platform, _one_chart_context())
    assert values.in_scope == [5001.25] and values.out_of_scope == [5002.25, 5003.25, 5004.25]
    for out in values.out_of_scope:
        _in_count, failures = figure_misses(f"Net sales were ${values.in_scope[0]:,.2f}; also ${out:,.2f}.", values)
        assert failures == [
            f"the answer quotes '${out:,.2f}', a value of the document's charts outside its filters or period"
        ]


# ── the run ─────────────────────────────────────────────────────────────────


def test_every_run_is_graded_on_values_executed_once_with_the_admin_token(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []

    def _execute(host: str, token: str, workspace_id: str, user_context: dict) -> DocumentValues:
        executed.append(token)
        return _VALUES

    in_scope = _FIXTURE["answers_in_scope"]["probe-capture"][0]["reply"]
    out_of_scope = _FIXTURE["answers_out_of_scope"][0]["reply"]
    client = _ScriptedChatClient([_chat_result(text=in_scope), _chat_result(text=out_of_scope)])
    monkeypatch.setattr(document_skill, "open_document_values", _execute)
    monkeypatch.setattr(document_skill, "ChatClient", lambda **_kwargs: client)
    monkeypatch.setattr(document_skill, "TakeawayClient", lambda **_kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(document_skill, "LLMJudge", lambda _steps: SimpleNamespace(model="judge"))
    monkeypatch.setattr(
        document_skill, "score_run", lambda *_a, **_k: SimpleNamespace(error=None, passed=True, reasoning="ok")
    )
    summary = run_agentic_document_skill(
        "https://host",
        "admin",
        "ws",
        "What are the key numbers in this report?",
        _ITEM,
        k=2,
        user_context=_USER_CONTEXT,
    )
    assert executed == ["admin"]
    checks = [run.evaluation.strict_checks["document_reply_figures_in_scope"] for run in summary.run_results]
    assert checks == [True, False]
    assert any("'$10.2M'" in failure for failure in summary.run_results[1].evaluation.failures)
    assert summary.pass_at_k and not summary.pass_power_k


def test_an_unusable_open_document_is_rejected_before_any_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_document_figures.httpx, "Client", lambda **_kwargs: pytest.fail("no request may be sent"))
    with pytest.raises(ValueError, match="needs the open document's aac-v2 definition"):
        run_agentic_document_skill("https://host", "admin", "ws", "q", _ITEM, user_context=None)
