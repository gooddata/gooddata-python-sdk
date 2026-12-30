# (C) 2026 GoodData Corporation
from __future__ import annotations

import json
from typing import Any

import pytest
from gooddata_eval.core.agentic import chat_summary as kind
from gooddata_eval.core.evaluators.chat_summary_figures import (
    check_figures,
    extract_figures,
    tables_from_tool_calls,
    tables_from_tool_result,
)
from gooddata_eval.core.models import ChatResult, ToolCallEvent, WidgetExecution

MONEY = "[>=1000000]$#,,.0 M;[>=1000]$#,.0 K;$#,##0"


def _xtab(columns: list[tuple[str, str]], labels: list[list[str]], data: list[list[float]], **extra: Any) -> str:
    """A tool result as `execute_existing_visualizations` returns it."""
    cols = [{"name": n, "type": t, **({"format": MONEY} if t == "metric" else {})} for n, t in columns]
    body = {"output_format": "xtab", "columns": cols, "row_labels": labels, "data": data, "row_count": len(data)}
    return json.dumps({"success": True, "results": [{"visualization_id": "v", "data": {**body, **extra}}]})


BREAKDOWN = tables_from_tool_result(
    _xtab(
        [("Total Discounts", "metric"), ("Total Returns", "metric"), ("COGS", "metric"), ("Gross Profit", "metric")],
        [],
        [[2770402.0, 1103551.0, 33081914.0, 30512880.0]],
    )
)
SPENDERS = tables_from_tool_result(
    _xtab(
        [("Customer name", "attribute"), ("Net Sales", "metric")],
        [["Michael Baker"], ["Michael Parsons"], ["Rebecca Webb"]],
        [[76900.0], [73700.0], [71400.0]],
    )
)

# A real answer to "Summarize the visualization Total sales breakdown" (2024).
REAL = (
    "## Summary\nFor **2024**, COGS was the largest value at **$33.1 M**, exceeding gross profit by approximately "
    "**$2.6 M**. Gross profit reached **$30.5 M**.\n\n## Key Findings\n- Discounts were roughly **2.5×** returns, "
    "with **$2.8 M** versus **$1.1 M**.\n- COGS was **49.0%** of the four values."
)


def test_a_real_answer_is_grounded() -> None:
    result = check_figures(REAL, BREAKDOWN, filter_years=[2024])
    assert result.passed
    assert "figures grounded" in result.reason()


def test_one_invented_figure_fails_and_says_where() -> None:
    result = check_figures(REAL.replace("$33.1 M", "$35.0 M"), BREAKDOWN, filter_years=[2024])
    assert not result.passed
    assert [f.raw for f in result.ungrounded] == ["$35.0 M"]
    reason = result.reason()
    assert "1 of" in reason
    assert "COGS was the largest value at $35.0 M" in reason
    assert "nearest:" in reason
    assert "33.08 M" in reason


@pytest.mark.parametrize(
    ("text", "kind_"),
    [
        ("Discounts were 4× returns.", "ratio"),
        ("COGS was 75% of the values.", "percent"),
        ("Returns were 1,500.", "amount"),
    ],
)
def test_each_kind_is_matched_to_fitting_values(text: str, kind_: str) -> None:
    result = check_figures(text, BREAKDOWN)
    assert [(f.raw.split()[0], f.kind) for f in result.ungrounded][0][1] == kind_


def test_labels_dates_and_names_are_never_figures() -> None:
    text = (
        "In the Top 10 Spenders chart for Q4 2024, Michael Baker leads at $76.9 K on October 23, ahead of the "
        "1-3M age group; daily data from 2024-10-01 covers the top 3 customers."
    )
    result = check_figures(text, SPENDERS, filter_years=[2024], known_text=["Top 10 Spenders", "1-3M"])
    assert result.passed, result.reason()
    assert {f.raw for f in result.figures} == {"2024", "$76.9 K", "3"}


WEEKS = tables_from_tool_result(
    _xtab(
        [("Order status", "attribute"), ("# of Orders (2021-39)", "metric"), ("# of Orders (2025-29)", "metric")],
        [["In Cart"], ["Processed"]],
        [[5.0, 19.0], [53.0, 158.0]],
    )
)


def test_a_week_or_month_of_a_pivot_column_is_no_figure() -> None:
    text = "Processed orders rose from 53 in 2021-39 to 158 in 2025-29 (weeks 2021-39 through 2025-29)."
    result = check_figures(text, WEEKS)
    assert result.passed, result.reason()
    assert {f.raw for f in result.figures} == {"53", "158"}
    months = tables_from_tool_result(_xtab([("Net Sales (2024-09)", "metric")], [], [[76900.0]]))
    assert check_figures("Net sales were $76.9 K in 2024-09.", months).passed


@pytest.mark.parametrize("as_rows", [False, True])
def test_a_full_date_in_a_month_of_the_data_is_no_figure(as_rows: bool) -> None:
    if as_rows:
        body = _xtab([("Date", "attribute"), ("# of Orders", "metric")], [["2024-09"], ["2024-10"]], [[53.0], [158.0]])
    else:
        body = _xtab([("# of Orders (2024-09)", "metric"), ("# of Orders (2024-10)", "metric")], [], [[53.0, 158.0]])
    text = "Processed orders rose from 53 to 158 (data from 2024-09-01 to 2024-10-31)."
    result = check_figures(text, tables_from_tool_result(body))
    assert result.passed, result.reason()


@pytest.mark.parametrize(
    ("text", "known"),
    [
        ("The data starts on 2024-09-01.", ["01"]),
        ("The data starts on 2024-09-01.", ["09"]),
        ("The data starts on 2024-09-01.", ["2024-09", "01"]),
        ("The data starts on 2024-09-01.", ["2024-09-01"]),
        ("The data starts in week 2024-09-01.", ["week 2024-09"]),
        ("Campaign 42 (2024-09-01) sold best.", ["Campaign 42 (2024-09-01)", "2024-09"]),
    ],
)
def test_a_label_does_not_cut_a_full_date_in_two(text: str, known: list[str]) -> None:
    assert extract_figures(text, known) == []


def test_a_range_of_two_month_labels_is_no_figure() -> None:
    months = [["2024-09"], ["2024-10"]]
    for rows in (months, months[::-1]):  # the labels are cut in the order of a set, so try both
        body = _xtab([("Date", "attribute"), ("# of Orders", "metric")], rows, [[53.0], [158.0]])
        for text in (
            "Orders rose from 53 to 158 in 2024-09–2024-10.",
            "Orders fell from 158 to 53 in 2024-10–2024-09.",
        ):
            result = check_figures(text, tables_from_tool_result(body))
            assert result.passed, result.reason()


def test_a_week_outside_the_pivot_or_a_wrong_value_still_fails() -> None:
    assert not check_figures("The chart starts in 2019-39.", WEEKS).passed
    wrong = check_figures("Processed orders reached 157 in 2025-29.", WEEKS)
    assert [f.raw for f in wrong.ungrounded] == ["157"]


def test_shares_differences_and_first_rows_are_allowed() -> None:
    text = "The top two spent $150.6 K, 67.8% of the three; the leader is $3.2 K ahead of the second."
    assert check_figures(text, SPENDERS).passed


def test_a_year_outside_the_filters_fails() -> None:
    assert check_figures("Sales in 2024 rose versus 2023.", BREAKDOWN, filter_years=[2024]).passed
    wrong = check_figures("Sales in 2020 were flat.", BREAKDOWN, filter_years=[2024])
    assert [f.raw for f in wrong.ungrounded] == ["2020"]


def test_without_a_table_nothing_is_judged() -> None:
    result = check_figures(REAL, [])
    assert result.passed
    assert all(f.status == "unverified" for f in result.figures)


def test_a_percentage_column_counts_as_percent() -> None:
    margin = tables_from_tool_result(
        json.dumps(
            {
                "results": [
                    {
                        "data": {
                            "columns": [{"name": "Gross Profit Margin", "type": "metric", "format": "#,##0.0%"}],
                            "row_labels": [],
                            "data": [[0.4794]],
                            "row_count": 1,
                        }
                    }
                ]
            }
        )
    )
    assert check_figures("The margin was 47.9%.", margin).passed


def test_a_range_takes_the_unit_of_its_end() -> None:
    assert check_figures("The top three spent $71.4–$76.9 K each.", SPENDERS).passed
    wrong = check_figures("The top three spent $1.0–$76.9 K each.", SPENDERS)
    assert [f.raw for f in wrong.ungrounded] == ["$1.0"]


def test_czech_scale_words_and_a_decimal_comma_count() -> None:
    text = "Vede Michael Baker s 76,9 tis. USD, třetí je Rebecca Webb se 71,4 tis."
    assert check_figures(text, SPENDERS).passed
    assert not check_figures("Vede Michael Baker s 96,9 tis. USD.", SPENDERS).passed
    assert check_figures("Všichni tři utratili nad 70 tis. USD.", SPENDERS).passed  # "nad" = above: a bound


def test_a_round_figure_is_read_as_rounded() -> None:
    assert check_figures("Each of the three spent about $70K or more.", SPENDERS).passed
    assert not check_figures("Each of the three spent about $90K.", SPENDERS).passed


def test_a_value_derived_from_rounded_figures_is_allowed() -> None:
    # 33.1 M - 30.5 M from the rounded display values = 2.6 M; the exact gap is 2.57 M
    assert check_figures("COGS exceeded gross profit by $2.6 M.", BREAKDOWN).passed
    # discounts + returns as a share of COGS: (2.77 M + 1.10 M) / 33.08 M
    assert check_figures("Discounts and returns, $3.9 M together, were 11.7% of COGS.", BREAKDOWN).passed


def test_another_data_tools_numbers_and_labels_count() -> None:
    analysis = json.dumps({"drivers": [{"attribute": "Customer age", "value": "7M+", "before": 508, "after": 543}]})
    events = [ToolCallEvent(functionName="analyze_change", functionArguments="{}", result=analysis)]
    tables = tables_from_tool_calls(events)
    text = "Active customers aged 7M+ grew from 508 to 543, up 6.9%."
    assert check_figures(text, tables).passed
    assert not check_figures("Active customers aged 7M+ grew from 508 to 600.", tables).passed


GEO = tables_from_tool_result(
    _xtab(
        [("Country", "attribute"), ("State", "attribute"), ("Active Customers", "metric")],
        [["United States", "California"], ["United States", "Texas"], ["Canada", "Ontario"]],
        [[106.0], [44.0], [60.0]],
    )
)


def test_rows_that_share_a_label_add_up() -> None:
    assert check_figures("The United States has 150 active customers, 71.4% of the total.", GEO).passed


def test_a_bound_and_a_count_of_rows_are_no_values() -> None:
    assert check_figures("All three customers spent more than $70 K; 2 of 3 spent over $73 K.", SPENDERS).passed


def test_any_two_rows_compare_only_when_the_sentence_names_both() -> None:
    five = tables_from_tool_result(
        _xtab(
            [("Customer name", "attribute"), ("Net Sales", "metric")],
            [["Ann Lee"], ["Bob Ray"], ["Cy Fox"], ["Dee Orr"], ["Eve Poe"]],
            [[76900.0], [73700.0], [71400.0], [70000.0], [65000.0]],
        )
    )
    assert check_figures("Bob Ray spent $3.7 K more than Dee Orr.", five).passed
    assert not check_figures("One customer spent $3.7 K more than another.", five).passed


def test_a_sum_of_rows_explains_a_named_row_only_when_the_sentence_names_them_all() -> None:
    # Baker 76.9 K, Parsons 73.7 K, Webb 71.4 K
    assert not check_figures("Michael Parsons spent $148.3 K.", SPENDERS).passed  # Baker + Webb
    assert not check_figures("Michael Parsons spent $150.6 K.", SPENDERS).passed  # first two
    assert check_figures("Michael Baker and Michael Parsons together spent $150.6 K.", SPENDERS).passed
    assert check_figures("The top two customers spent $150.6 K.", SPENDERS).passed
    # the sentence speaks of a group: a sum of rows may sit next to a name
    assert check_figures(
        "Sales concentrate in Michael Baker: the top two customers account for 68.0% of sales.", SPENDERS
    ).passed


def test_a_share_next_to_a_row_name_is_that_row_s_share() -> None:
    six = tables_from_tool_result(
        _xtab(
            [("Customer name", "attribute"), ("Net Sales", "metric")],
            [["Ann Lee"], ["Bob Ray"], ["Cy Fox"], ["Dee Orr"], ["Eve Poe"], ["Fay Kim"]],
            [[100.0], [90.0], [80.0], [70.0], [60.0], [50.0]],
        )
    )
    assert check_figures("Ann Lee accounts for 22% of sales.", six).passed
    assert not check_figures("Ann Lee accounts for 30% of sales.", six).passed  # a share of other rows
    assert check_figures("The top three account for 59% of sales.", six).passed


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("Sold 1,200 T-Shirts last month.", [1200.0]),
        ("We shipped 4 B-grade units.", [4.0]),
        ("Sales ranged 1.2B-1.5B.", [1.2e9, 1.5e9]),
        ("It was a $2M-plus deal.", [2e6]),
    ],
)
def test_a_letter_before_a_hyphenated_word_is_no_scale(text: str, values: list[float]) -> None:
    assert [f.value for f in extract_figures(text, [])] == values


def test_a_daily_series_sums_by_month_and_points_between_percentages() -> None:
    daily = tables_from_tool_result(
        _xtab(
            [("Date", "attribute"), ("Net Sales", "metric")],
            [["2024-10-01"], ["2024-10-02"], ["2024-11-01"], ["2024-11-02"]],
            [[100000.0], [150000.0], [200000.0], [100000.0]],
            row_count=92,
        )
    )
    assert check_figures("October brought $250.0 K and November $300.0 K; 88 days were not read.", daily).passed
    margin = tables_from_tool_result(
        json.dumps(
            {
                "results": [
                    {
                        "data": {
                            "columns": [
                                {"name": "Margin", "type": "metric", "format": "#,##0.0%"},
                                {"name": "Margin - previous period", "type": "metric", "format": "#,##0.0%"},
                            ],
                            "row_labels": [],
                            "data": [[0.4791, 0.4826]],
                            "row_count": 1,
                        }
                    }
                ]
            }
        )
    )
    assert check_figures("The margin fell from 48.3% to 47.9%, about 0.35 percentage points.", margin).passed
    orders = tables_from_tool_result(
        _xtab(
            [("Brand", "attribute"), ("Net Orders", "metric"), ("Net Sales", "metric")],
            [["Corsair"]],
            [[8329.0, 24591441.88]],
        )
    )
    assert check_figures("Corsair averages about $2,952 per order.", orders).passed


STATUS = tables_from_tool_result(
    _xtab(
        [("Order status", "attribute"), ("# of Orders", "metric")],
        [["Processed"], ["In Cart"], ["Canceled"]],
        [[32483.0], [2002.0], [1496.0]],
    )
)
TITLED = tables_from_tool_result(
    _xtab(
        [("Customer name", "attribute"), ("Net Sales", "metric")],
        [["Tracy Carter"], ["Tammy Long"], ["Mrs. Crystal Murray"], ["Jennifer Mejia"]],
        [[1317241.93], [1301535.20], [1277207.42], [1226626.87]],
    )
)


def test_a_value_named_with_the_wrong_row_fails() -> None:
    assert check_figures("Michael Baker leads with $76.9 K, ahead of Michael Parsons at $73.7 K.", SPENDERS).passed
    swapped = check_figures("Michael Parsons leads with $76.9 K.", SPENDERS)
    assert [f.raw for f in swapped.ungrounded] == ["$76.9 K"]
    assert "named next to it" in swapped.reason()


def test_small_words_between_a_name_and_its_figure_keep_them_tied() -> None:
    assert check_figures("Michael Baker leads with a total of $76.9 K.", SPENDERS).passed
    for text in (
        "Michael Parsons leads with a total of $76.9 K.",
        "Sales of Michael Parsons rose to $76.9 K.",
    ):
        wrong = check_figures(text, SPENDERS)
        assert [f.raw for f in wrong.ungrounded] == ["$76.9 K"], text
    # a bare "to" between a name and a figure ends a range: the figure belongs to what follows
    assert check_figures("Net sales fall from $76.9 K for Michael Baker to $71.4 K for Rebecca Webb.", SPENDERS).passed


def test_a_one_digit_amount_is_no_wider_than_a_tenth_of_its_value() -> None:
    table = tables_from_tool_result(
        _xtab([("Net Sales", "metric"), ("Net Orders", "metric")], [], [[1300000.0, 6600000.0]])
    )
    assert not check_figures("Net sales are about $1 M.", table).passed
    assert check_figures("Net orders are about $7 M.", table).passed


def test_names_in_lists_before_or_glued_after_a_figure_count() -> None:
    assert check_figures("Michael Baker and Michael Parsons spent $76.9 K and $73.7 K.", SPENDERS).passed
    assert check_figures(
        "The breakdown shows 32,483 processed, 2,002 in-cart, and 1,496 canceled orders.", STATUS
    ).passed
    assert check_figures("Processed orders dominate at 32,483, while 2,002 are in cart.", STATUS).passed


def test_a_name_without_its_title_names_the_row() -> None:
    assert check_figures("Crystal Murray is third at $1.28 M.", TITLED).passed
    assert check_figures("Mrs. Crystal Murray and Jennifer Mejia follow at $1.3 M and $1.2 M.", TITLED).passed
    assert not check_figures("Crystal Murray is third at $1.23 M.", TITLED).passed


def test_a_derived_value_may_use_rows_the_sentence_names() -> None:
    assert check_figures("Michael Baker leads, $5.5 K more than Rebecca Webb.", SPENDERS).passed


def test_an_invented_figure_named_with_its_row_fails_on_a_long_table() -> None:
    days = [f"2024-{m:02d}-{d:02d}" for m in (10, 11) for d in range(1, 31)][:60]
    values = [100000.0 + 1000.0 * i for i in range(60)]
    long = tables_from_tool_result(
        _xtab([("Date", "attribute"), ("Net Sales", "metric")], [[d] for d in days], [[v] for v in values])
    )
    assert check_figures("Net sales reached $106.0 K on October 7.", long).passed
    assert not check_figures("Net sales reached $120.0 K on October 7.", long).passed
    # two named days of a long series compare on the fly; the month averages too
    assert check_figures("November 10 was $33.0 K above October 7.", long).passed
    assert check_figures("October averaged about $114.5 K per day.", long).passed


def test_a_rows_format_result_names_its_rows_too() -> None:
    rows = tables_from_tool_result(
        json.dumps(
            {
                "results": [
                    {
                        "data": {
                            "columns": [
                                {"name": "Customer", "type": "attribute"},
                                {"name": "Net Sales", "type": "metric"},
                            ],
                            "rows": [
                                {"Customer": "Alice Smith", "Net Sales": 700},
                                {"Customer": "Bob Jones", "Net Sales": 900},
                            ],
                        }
                    }
                ]
            }
        )
    )
    assert check_figures("Bob Jones leads with 900.", rows).passed
    assert not check_figures("Alice Smith leads with 900.", rows).passed


class _Judge:
    def score(self, input: str, expected_output: str, actual_output: str) -> tuple[bool, str]:
        return True, "stub"


def test_a_follow_up_is_checked_against_the_tables_read_earlier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kind, "make_judges", lambda model=None, needed=True: (_Judge(), _Judge()))
    table = _xtab(
        [("Customer name", "attribute"), ("Net Sales", "metric")],
        [["Michael Baker"], ["Michael Parsons"]],
        [[76900.0], [73700.0]],
    )
    summary = ChatResult.model_validate(
        {
            "textResponse": "Michael Baker leads with $76.9 K.",
            "toolCallEvents": [
                {"functionName": "execute_existing_visualizations", "functionArguments": "{}", "result": table}
            ],
        }
    )
    run = kind.SummaryConversation(
        "c",
        turns=[
            kind.SummaryTurn("Summarize", result=summary),
            kind.SummaryTurn("By how much?", result=ChatResult.model_validate({"textResponse": "By $3.2 K."})),
            kind.SummaryTurn("And the total?", result=ChatResult.model_validate({"textResponse": "About $200.0 K."})),
        ],
        scope=None,
    )
    kind.grade_conversation(run, scenario="[widget] Top Spenders", expected_outputs=[{}, {}, {}])
    assert [e.detail["figures_grounded"] for e in run.evaluations] == [True, True, False]
    assert "$200.0 K" in run.evaluations[2].detail["figures_grounded_reason"]


def test_a_range_separator_is_no_minus_sign() -> None:
    assert [(f.raw, f.value, f.kind) for f in extract_figures("Shares range 5–10% across regions.")] == [
        ("5", 5.0, "percent"),
        ("10%", 10.0, "percent"),
    ]
    assert [f.value for f in extract_figures("Margin fell to -10% this year.")] == [-10.0]


def test_a_percentage_cell_supports_a_share_not_an_amount() -> None:
    margin = tables_from_tool_result(_xtab([("Gross Margin", "metric")], [], [[0.4794]]))
    margin[0].formats[0] = "#,##0.0%"
    assert check_figures("The gross margin is 47.9%.", margin).passed
    assert not check_figures("The gross margin is $0.48.", margin).passed


def test_a_filter_value_does_not_hide_an_amount_with_the_same_digits() -> None:
    sales = tables_from_tool_result(_xtab([("Net Sales", "metric")], [], [[2000.0]]))
    assert check_figures("Customers with 500 orders.", sales, known_text=["500"]).passed
    assert not check_figures("Net sales were $500.", sales, known_text=["500"]).passed


def test_a_year_is_checked_against_the_filters_and_otherwise_read_as_a_count() -> None:
    orders = tables_from_tool_result(_xtab([("Orders", "metric")], [], [[2024.0]]))
    assert check_figures("There were 2024 orders.", orders, filter_years=[2026]).passed
    assert not check_figures("Sales in 2027 were flat.", orders, filter_years=[2026]).passed
    assert check_figures("Sales rose against 2025.", orders, filter_years=[2026]).passed


def test_a_derived_value_with_one_named_row_needs_a_comparison() -> None:
    assert not check_figures("Michael Baker spent $3.2 K.", SPENDERS).passed
    assert check_figures("Michael Baker leads Michael Parsons by $3.2 K.", SPENDERS).passed
    assert check_figures("Michael Parsons trails the leader by $3.2 K.", SPENDERS).passed


def test_a_count_of_rows_is_never_negative() -> None:
    assert check_figures("2 of 3 customers spent over $70 K.", SPENDERS).passed
    assert not check_figures("-1 of 3 customers spent over $70 K.", SPENDERS).passed


def test_an_explicit_minus_must_match_the_sign() -> None:
    assert check_figures("Michael Baker spent $76,900.", SPENDERS).passed
    assert not check_figures("Michael Baker spent $-76,900.", SPENDERS).passed


def test_a_workspace_lookup_grounds_no_figure() -> None:
    lookup = json.dumps({"objects": [{"id": "1205", "title": "Active Customers", "count": 1205}]})
    events = [ToolCallEvent(functionName="search_objects", functionArguments="{}", result=lookup)]
    assert tables_from_tool_calls(events) == []


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("Net sales were -$76,900.", [-76900.0]),
        ("Net sales were $-76,900.", [-76900.0]),
        ("Net sales were $76,900.", [76900.0]),
        ("Orders cost $5 - $10 each.", [5.0, 10.0]),
        ("- $4.3 M in returns.", [4300000.0]),
    ],
)
def test_a_minus_before_the_currency_sign_is_a_sign_not_a_range_or_a_bullet(text: str, values: list[float]) -> None:
    assert [f.value for f in extract_figures(text)] == values


def test_a_range_needs_its_start_written_like_its_end() -> None:
    assert [f.kind for f in extract_figures("Home Goods ranges $198.1-344.7 K.")] == ["amount", "amount"]
    assert extract_figures("Home Goods ranges $198.1-344.7 K.")[0].value == 198100.0
    assert extract_figures("Clothing went from $336.3 K in period 6 to $547.9 K.")[1].value == 6.0


def test_percentage_cells_add_to_no_amount_total_or_ratio() -> None:
    row = tables_from_tool_result(_xtab([("Margin", "metric"), ("Share", "metric")], [], [[0.4794, 0.2006]]))
    row[0].formats[:] = ["#,##0.0%", "#,##0.0%"]
    assert not check_figures("Together they come to $0.68.", row).passed
    assert check_figures("The margin is 47.9% and the share 20.1%.", row).passed


def test_a_filter_value_does_not_hide_a_percentage_with_the_same_digits() -> None:
    margin = tables_from_tool_result(_xtab([("Margin", "metric")], [], [[0.25]]))
    margin[0].formats[0] = "#,##0.0%"
    assert not check_figures("The margin was 500%.", margin, known_text=["500"]).passed


def test_two_shares_give_a_gap_in_points_and_no_amount() -> None:
    a = tables_from_tool_result(_xtab([("Margin", "metric")], [], [[0.475]]))
    b = tables_from_tool_result(_xtab([("Share", "metric")], [], [[0.2]]))
    for t in (a, b):
        t[0].formats[0] = "#,##0.0%"
    assert check_figures("The margin is 27.5 percentage points above the share.", a + b).passed
    assert not check_figures("The margin difference was $0.275.", a + b).passed
    assert not check_figures("The ratio is $2.38.", a + b).passed


def test_a_label_keeps_a_figure_written_with_a_unit_word_or_a_spaced_currency() -> None:
    margin = tables_from_tool_result(_xtab([("Margin", "metric")], [], [[0.25]]))
    margin[0].formats[0] = "#,##0.0%"
    assert not check_figures("The margin was 500 percent.", margin, known_text=["500"]).passed
    sales = tables_from_tool_result(_xtab([("Net Sales", "metric")], [], [[2000.0]]))
    assert not check_figures("Net sales were $ 500.", sales, known_text=["500"]).passed


def test_two_named_shares_give_a_gap_in_points_and_no_amount() -> None:
    margins = tables_from_tool_result(
        _xtab([("Region", "attribute"), ("Margin", "metric")], [["North"], ["South"]], [[0.65], [0.2]])
    )
    margins[0].formats[0] = "#,##0.0%"
    assert check_figures("North's margin is 45 percentage points above South.", margins).passed
    assert not check_figures("North's margin is $0.45 above South.", margins).passed


def test_a_reference_tag_holds_no_figure() -> None:
    assert extract_figures("See {visualization/12345} for the trend.") == []


def test_shares_of_one_column_compare_in_points_and_add_to_no_amount() -> None:
    margins = tables_from_tool_result(
        _xtab([("Region", "attribute"), ("Margin", "metric")], [["North"], ["South"]], [[0.65], [0.2]])
    )
    margins[0].formats[0] = "#,##0.0%"
    assert check_figures("The margin dropped 45 percentage points from the top region.", margins).passed
    row = tables_from_tool_result(_xtab([("Margin", "metric"), ("Share", "metric")], [], [[0.65, 0.2]]))
    row[0].formats[:] = ["#,##0.0%", "#,##0.0%"]
    assert not check_figures("Together they come to $0.00.", row).passed


def test_a_share_is_inferred_only_from_an_unformatted_cell() -> None:
    row = tables_from_tool_result(_xtab([("Margin", "metric"), ("Cost", "metric")], [], [[0.65, 0.2]]))
    row[0].formats[:] = ["#,##0.0%", "$#,##0.00"]
    assert not check_figures("The margin is 45 percentage points above the cost.", row).passed


# Sentences gpt-5.6-luna wrote for "[dashboard] 2. Sales" (date range 2024, Q4 2024, and all time asked in
# Czech): the Seasonality widget keeps its own 2025 period in its stored execution. Each runs on a 2024 screen.
_OWN_YEAR_SENTENCES = (
    "- Category concentration: The 2025 view is led consistently by Audio & Video Accessories.",
    "- The product seasonality chart is scoped to 2025, independently of the dashboard\u2019s 2024 date range.",
    "- V grafu sezónnosti za rok 2025 mají nejvyšší čisté tržby kategorie Audio & Video Accessories.",
)
_SCREEN_2024 = {
    "view": {
        "dashboard": {
            "viewFilters": [{"filter": {"from": "2024-01-01 00:00", "to": "2024-12-31 23:59", "type": "date_filter"}}],
            "widgets": [{"widgetId": "seasonality", "title": "Net Sales by Product Category - Seasonality"}],
        }
    }
}
_SEASONALITY_2025 = {
    "seasonality": WidgetExecution(
        afm={
            "attributes": [],
            "measures": [],
            "filters": [
                {
                    "absoluteDateFilter": {
                        "from": "2025-01-01 00:00",
                        "to": "2025-12-31 23:59",
                        "dataset": {"identifier": {"id": "date", "type": "dataset"}},
                    }
                }
            ],
        }
    )
}


@pytest.mark.parametrize("sentence", _OWN_YEAR_SENTENCES)
def test_a_year_a_widget_s_stored_execution_saves_is_grounded(sentence: str) -> None:
    assert check_figures(sentence, BREAKDOWN, filter_years=kind.filter_years(_SCREEN_2024, _SEASONALITY_2025)).passed
    assert not check_figures(sentence, BREAKDOWN, filter_years=kind.filter_years(_SCREEN_2024)).passed


def test_a_year_outside_the_screen_and_the_widget_periods_still_fails() -> None:
    years = kind.filter_years(_SCREEN_2024, _SEASONALITY_2025)
    result = check_figures("- The 2021 view is led by Audio & Video Accessories.", BREAKDOWN, filter_years=years)
    assert [f.raw for f in result.ungrounded] == ["2021"]


@pytest.mark.parametrize(
    ("answer", "value"),
    [
        ("The top 10 spenders are led by Michael Baker at $76.9 K.", ("top", 10.0)),
        ("Top 10 spenders: Michael Baker leads at $76.9 K.", ("top", 10.0)),
        ("The top-10 spenders are led by Michael Baker at $76.9 K.", ("top", 10.0)),
        ("The top\u201110 spenders are led by Michael Baker at $76.9 K.", ("top", 10.0)),
        ("The top\u00a010 spenders are led by Michael Baker at $76.9 K.", ("top", 10.0)),
        ("Among the bottom 5 spenders, Michael Baker spent $76.9 K.", ("bottom", 5.0)),
    ],
)
def test_a_ranking_value_named_as_one_is_no_figure_beside_the_data(answer: str, value: tuple[str, float]) -> None:
    assert check_figures(answer, SPENDERS, filter_values={value}).passed
    assert [f.raw for f in check_figures(answer, SPENDERS).ungrounded] == [str(int(value[1]))]


@pytest.mark.parametrize(
    "answer",
    [
        "Michael Baker led in 10 regions with $76.9 K.",
        "Michael Baker spent $76.9 K across top categories, 10 of them.",
        "The bottom 10 spenders include Michael Baker at $76.9 K.",
        "Canon stays on top \u2014 10 orders were cancelled.",
        "Canon stays on top\u201410 orders were cancelled.",
        "Sony is close to the top \n10 stores closed.",
        "Sony is close to the top\n10 stores closed.",
        "The top  10 spenders are led by Michael Baker at $76.9 K.",
        "Sony is close to the top\n- 10 stores closed.",
    ],
)
def test_the_ranking_value_outside_its_own_ranking_phrase_stays_a_figure(answer: str) -> None:
    assert [f.raw for f in check_figures(answer, SPENDERS, filter_values={("top", 10.0)}).ungrounded] == ["10"]


_BRANDS = tables_from_tool_result(
    _xtab(
        [("Brand", "attribute"), ("Net Sales", "metric")],
        [["Canon"], ["Sony"], ["Nikon"]],
        [[76900.0], [51200.0], [40100.0]],
    )
)


@pytest.mark.parametrize(("amount", "ungrounded"), [("$76.9 K", []), ("$51.2 K", ["$51.2 K"])])
def test_a_ranking_value_does_not_cut_a_name_off_from_its_amount(amount: str, ungrounded: list[str]) -> None:
    result = check_figures(f"Canon leads the top 10 brands with {amount}.", _BRANDS, filter_values={("top", 10.0)})
    assert [f.raw for f in result.ungrounded] == ungrounded


@pytest.mark.parametrize(
    ("answer", "ungrounded"),
    [
        ("Nikon is in the top 10 brands with $128.1 K.", ["$128.1 K"]),
        ("Canon leads the top 10 brands, which together made $168.2 K.", []),
        ("Canon and Sony, the top 2 brands, made $128.1 K.", []),
        ("Among the top 10 brands, Sony combined with the rest made $91.3 K.", []),
    ],
)
def test_the_chart_s_own_ranking_names_no_group_of_rows(answer: str, ungrounded: list[str]) -> None:
    result = check_figures(answer, _BRANDS, filter_values={("top", 10.0)})
    assert [f.raw for f in result.ungrounded] == ungrounded


def test_a_ranking_value_stays_listed_as_set_by_its_filter() -> None:
    result = check_figures("Canon leads the top 10 brands with $76.9 K.", _BRANDS, filter_values={("top", 10.0)})
    assert [(f.raw, f.status, f.set_by_filter) for f in result.figures] == [
        ("10", "grounded", True),
        ("$76.9 K", "grounded", False),
    ]
    assert result.reason().splitlines()[0] == "1 figures grounded"
    assert "a value a widget's own filter sets" in result.reason()


def test_the_chart_s_own_ranking_in_its_title_names_no_group_of_rows() -> None:
    answer = "In the Top 10 Spenders chart, Michael Parsons spent $150.6 K."
    result = check_figures(answer, SPENDERS, known_text=["Top 10 Spenders"], filter_values={("top", 10.0)})
    assert [f.raw for f in result.ungrounded] == ["$150.6 K"]


def test_a_ranking_value_read_as_a_year_is_set_by_its_filter() -> None:
    answer = "Michael Baker leads the top 2000 spenders at $76.9 K."
    assert check_figures(answer, SPENDERS, filter_years={2024}, filter_values={("top", 2000.0)}).passed
    assert [f.raw for f in check_figures(answer, SPENDERS, filter_years={2024}).ungrounded] == ["2000"]


def test_a_saved_period_makes_the_years_checked_where_none_were_known() -> None:
    answer = "Michael Baker has led since 2019 with $76.9 K."
    assert check_figures(answer, SPENDERS, filter_years=kind.filter_years({})).passed
    years = kind.filter_years({}, _SEASONALITY_2025)
    assert [f.raw for f in check_figures(answer, SPENDERS, filter_years=years).ungrounded] == ["2019"]


def _top_10_run(*answers: str, tool_result: str | None, values: set[tuple[str, float]]) -> kind.SummaryConversation:
    events = (
        [{"functionName": "execute_existing_visualizations", "functionArguments": "{}", "result": tool_result}]
        if tool_result
        else []
    )
    turns = [
        kind.SummaryTurn(
            f"q{i}", result=ChatResult.model_validate({"textResponse": a, "toolCallEvents": events if not i else []})
        )
        for i, a in enumerate(answers)
    ]
    return kind.SummaryConversation("c", turns=turns, scope=None, filter_values=values)


@pytest.mark.parametrize(("values", "grounded"), [({("top", 10.0)}, True), (set(), False)])
def test_a_run_grounds_its_ranking_value_beside_the_data_and_without_any(
    monkeypatch: pytest.MonkeyPatch, values: set[tuple[str, float]], grounded: bool
) -> None:
    monkeypatch.setattr(kind, "make_judges", lambda model=None, needed=True: (_Judge(), _Judge()))
    table = _xtab([("Customer name", "attribute"), ("Net Sales", "metric")], [["Michael Baker"]], [[76900.0]])
    with_data = _top_10_run(
        "The top 10 spenders are led by Michael Baker at $76.9 K.",
        "Top 10 is the cut-off of the chart.",
        tool_result=table,
        values=values,
    )
    kind.grade_conversation(with_data, scenario="[widget] Top 10 Spenders", expected_outputs=[{}, {}])
    no_table = _top_10_run("The chart keeps the top 10 spenders only.", tool_result=None, values=values)
    kind.grade_conversation(no_table, scenario="[widget] Top 10 Spenders", expected_outputs=[{}])
    verdicts = [e.detail["figures_grounded"] for run in (with_data, no_table) for e in run.evaluations]
    assert verdicts == [grounded, grounded, grounded]
