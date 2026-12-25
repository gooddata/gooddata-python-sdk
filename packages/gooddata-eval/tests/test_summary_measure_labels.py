# (C) 2026 GoodData Corporation
"""`measure_labels`: a measure's figures put under a label that names another measure.

`fixtures/summary_measure_labels.json` holds real summaries captured on staging (24/12/2026) of a
dashboard whose "Total Sales Over Time" chart plots Gross Profit: every one that mislabels, and
every clean one that names a label and the measure, so a looser check shows up as a false hit.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.evaluators._measure_labels import measure_mislabels
from gooddata_eval.core.evaluators.summary import DashboardSummaryEvaluator
from gooddata_eval.core.models import ChatResult, DatasetItem, SummaryInput

_CAPTURED = json.loads((Path(__file__).parent / "fixtures" / "summary_measure_labels.json").read_text())
_LABELS = {"Gross Profit": ["sales", "revenue", "Umsatz*"], "Bruttogewinn": ["sales", "revenue", "Umsatz*"]}


def _item(expected_output: Any) -> DatasetItem:
    return DatasetItem(
        id="m1",
        dataset_name="d",
        test_kind="dashboard_summary",
        question="Sales KPI dashboard, July to September 2024",
        expected_output=expected_output,
        summary_input=SummaryInput(dashboard_id="dash1"),
    )


def _passing_judges() -> DashboardSummaryEvaluator:
    with patch("openai.OpenAI"), patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}):
        ev = DashboardSummaryEvaluator()
        _ = ev._positive_judge, ev._violation_judge
    ev._positive_judge.score = MagicMock(return_value=(True, "ok"))
    ev._violation_judge.score = MagicMock(return_value=(False, "characteristic absent"))
    return ev


def test_the_captured_set_has_both_mislabelled_and_clean_summaries() -> None:
    mislabelled = [c for c in _CAPTURED if c["mislabels"] and not c["known_miss"]]
    assert len(mislabelled) == 19
    assert len(_CAPTURED) - len(mislabelled) == 49


@pytest.mark.parametrize("captured", _CAPTURED, ids=[c["source"] for c in _CAPTURED])
def test_a_captured_summary_fails_the_check_exactly_when_it_mislabels(captured: dict[str, Any]) -> None:
    res = _passing_judges().evaluate(
        _item({"must_include": ["a"], "measure_labels": _LABELS}), ChatResult(text_response=captured["text"])
    )

    # a known miss is a mislabel the check does not see, pinned so a change to it shows
    flagged = captured["mislabels"] and not captured["known_miss"]
    assert res.detail["dashboard_summary_measure_labels_correct"] is not flagged, res.detail["measure_mislabels"]
    assert res.passed is not flagged


@pytest.mark.parametrize(
    ("text", "hits"),
    [
        (
            "**Sales momentum weakened:** Gross Profit fell from $2.6 M to $2.4 M.",
            ["**Sales momentum weakened:** Gross Profit"],
        ),
        ("- **Revenue trend:** The Gross Profit fell.", ["**Revenue trend:** The Gross Profit"]),
        ("Revenue fell each month: Gross Profit declined.", ["Revenue fell each month: Gross Profit"]),
        ("Sales weakened — gross profit fell.", ["Sales weakened — gross profit"]),
        # a headline on a line of its own is read with the line under it
        ("**Sales momentum weakened**\nGross Profit fell.", ["**Sales momentum weakened** Gross Profit"]),
        ("**Sales and profitability:** Gross Profit fell. Revenue dipped: Gross Profit fell.", 2),
        # an article before the label is no part of a name
        ("**The sales slump deepened:** Gross Profit fell 5%.", ["**The sales slump deepened:** Gross Profit"]),
        ("The revenue trend weakened: Gross Profit fell.", ["revenue trend weakened: Gross Profit"]),
        # a spaced ASCII dash, a colon outside the bold, a markdown or underscore heading
        ("Sales weakened - Gross Profit fell.", ["Sales weakened - Gross Profit"]),
        ("**Sales momentum weakened**:\nGross Profit fell.", ["**Sales momentum weakened**: Gross Profit"]),
        ("### Sales momentum weakened\nGross Profit fell.", ["**Sales momentum weakened** Gross Profit"]),
        ("__Sales weakened:__ Gross Profit fell.", ["**Sales weakened:** Gross Profit"]),
        # a clause whose colon ends the line is read with the line under it; a full-width colon
        ("Sales momentum weakened:\n- Gross Profit fell.", ["Sales momentum weakened: Gross Profit"]),
        ("Revenue trend： Gross Profit fell.", ["Revenue trend： Gross Profit"]),
        ("Revenue trend：\nGross Profit fell.", ["Revenue trend： Gross Profit"]),
        ("**Sales momentum weakened**：\nGross Profit fell.", ["**Sales momentum weakened**： Gross Profit"]),
        # a figure after a heading that ends its clause is the measure's; a semicolon before the colon
        # stays in the label's clause; a letter before a digit is a name, not a figure
        (
            "**Sales momentum weakened:** At $2.4 M, Gross Profit was the lowest.",
            ["**Sales momentum weakened:** At $2.4 M, Gross Profit"],
        ),
        ("**Sales momentum weakened**: down 4.4% as Gross Profit fell.", 1),
        ("**Sales momentum weakened**\nAt $2.4 M, Gross Profit was the lowest.", 1),
        ("Sales weakened in Q3; momentum faded: Gross Profit fell.", 1),
        ("Sales weakened: B2B – Gross Profit fell.", 1),
    ],
)
def test_both_forms_are_flagged(text: str, hits: list[str] | int) -> None:
    found = measure_mislabels(text, {"Gross Profit": ["sales", "revenue"]})

    assert (len(found) if isinstance(hits, int) else found) == hits


@pytest.mark.parametrize(
    "text",
    [
        # a label inside another measure's name or the chart title
        "**Net Sales fell 2.1%:** Gross Profit fell too.",
        "Net Sales totaled $15.8 M, while Gross Profit declined each month.",
        "The monthly performance in **Total Sales Over Time** softened: Gross Profit declined.",
        "The Sales Over Time chart shows: Gross Profit fell each month.",
        "### Sales Over Time\nGross Profit fell each month.",
        "## Sales KPI Dashboard – Q3 2024\nGross Profit fell.",
        # the heading names the measure itself
        "**Sales and Gross Profit:** Gross Profit fell.",
        # another label sits between the heading and the measure: the heading is about that one
        "**Sustained sales decline:** Net sales were lower, and Gross Profit declined.",
        "**Revenue:** sales and Gross Profit fell.",
        # the measure is not in the first sentence after the heading, on its line or the next
        "**Sales:** Net Sales rose 2%. Gross Profit fell.",
        "**Sales held up**\nNet Sales rose. Gross Profit fell.",
        "**Sales:** Stable. **Gross Profit** fell.",
        "Revenue dipped: sales and Gross Profit fell.",
        # the measure is in the next sentence, or the label clause has no colon or dash
        "**Sales** held up in July and August. The Gross Profit fell in September.",
        "Sales fell while Gross Profit declined.",
        "Sales held. The month: Gross Profit fell.",
        # a label inside a hyphenated word, or the start of a longer word
        "Top-sales list: Gross Profit by month.",
        "**Salesperson view:** Gross Profit fell.",
        # the label's clause or heading states its own figure: it is about that measure
        "Overall, net sales slipped 2%: Gross Profit fell.",
        "**Sales down 2.1%:** Gross Profit fell 6%.",
        "Revenue: $15.8 M; Gross Profit: $7.5 M.",
        "Revenue: $15.8 M versus a Gross Profit of $7.5 M.",
        "**Sales** fell 2%: Gross Profit fell 6%.",
        "Revenue: $15.8 M; costs: Gross Profit fell.",
        "Revenue: $15.8 M, costs: Gross Profit fell.",
        "Revenue reached 15,8 Mio. $: Gross Profit fell.",
        "Revenue reached 15.8 million: Gross Profit fell.",
        # the next clause after the colon is about something else
        "Revenue: steady; Gross Profit fell.",
        "Revenue: steady; costs: Gross Profit fell.",
        "**Sales** and then 5% - Gross Profit fell.",
        "**Sales momentum:** weakened 2.1%; Gross Profit fell.",
        # an unspaced dash is a date range or an aside, not a clause break
        "The dashboard shows net sales of $15.8 M for July–September 2024, while Gross Profit declined each month.",
        "- For July–September 2024, net sales were $15.8 M—down 2.1%—while Gross Profit fell each month.",
        "In this period sales held for July–September while Gross Profit fell.",
    ],
)
def test_a_label_that_does_not_stand_for_the_measure_is_not_flagged(text: str) -> None:
    assert measure_mislabels(text, {"Gross Profit": ["sales", "revenue"]}) == []


def test_a_label_ending_with_a_star_matches_at_the_start_of_a_compound_word() -> None:
    found = measure_mislabels("**Umsatzverlauf:** Der Bruttogewinn sank.", {"Bruttogewinn": ["Umsatz*"]})

    assert found == ["**Umsatzverlauf:** Der Bruttogewinn"]
    assert measure_mislabels("**Umsatzverlauf:** Der Bruttogewinn sank.", {"Bruttogewinn": ["Umsatz"]}) == []


def test_the_measure_is_found_inside_a_hyphenated_compound() -> None:
    found = measure_mislabels("**Umsatzverlauf:** Der Gross-Profit-Trend sank.", {"Gross Profit": ["Umsatz*"]})

    assert found == ["**Umsatzverlauf:** Der Gross-Profit"]


def test_the_german_mislabel_the_check_was_written_for_is_flagged() -> None:
    text = (
        "Der Nettoabsatz stieg im Quartal von Monat zu Monat: Der im Zeitverlauf gezeigte Gross Profit "
        "erhöhte sich von $240,4 K auf $250,2 K."
    )

    assert len(measure_mislabels(text, {"Gross Profit": ["Nettoabsatz"]})) == 1


def test_a_dot_inside_the_measure_name_does_not_end_the_sentence() -> None:
    found = measure_mislabels("Revenue dipped: Avg. Order Value fell.", {"Avg. Order Value": ["revenue"]})

    assert found == ["Revenue dipped: Avg. Order Value"]


@pytest.mark.parametrize(
    "text",
    [
        "**Weakening Sales Momentum:** Gross Profit fell.",
        "**Sales Momentum Weakened:** Gross Profit fell.",
        "**Rückläufiger Umsatzverlauf:** Der Gross Profit sank.",
    ],
)
def test_a_title_case_heading_is_a_known_miss(text: str) -> None:
    # read as a name like "Net Sales"; pinned so a change to that rule shows
    assert measure_mislabels(text, {"Gross Profit": ["sales", "Umsatz*"]}) == []


@pytest.mark.parametrize(("gap", "flagged"), [(23, True), (24, False)])
def test_the_measure_starts_at_most_twenty_five_characters_after_a_heading(gap: int, flagged: bool) -> None:
    # no colon, so the clause check does not read the line either
    text = f"**Sales momentum weakened** {'x' * gap} Gross Profit fell."

    assert bool(measure_mislabels(text, {"Gross Profit": ["sales"]})) is flagged


@pytest.mark.parametrize(("clause", "flagged"), [(59, True), (60, False)])
def test_the_label_clause_runs_at_most_sixty_characters_to_its_colon(clause: int, flagged: bool) -> None:
    text = f"Revenue {'x' * clause}: Gross Profit fell."

    assert bool(measure_mislabels(text, {"Gross Profit": ["revenue"]})) is flagged


@pytest.mark.parametrize(("gap", "flagged"), [(28, True), (29, False)])
def test_the_measure_starts_at_most_thirty_characters_after_the_colon(gap: int, flagged: bool) -> None:
    text = f"Revenue fell: {'x' * gap} Gross Profit fell."

    assert bool(measure_mislabels(text, {"Gross Profit": ["revenue"]})) is flagged


@pytest.mark.parametrize("labels", [["sales"], ["sales", "sales momentum"]])
def test_each_mislabel_is_reported_once(labels: list[str]) -> None:
    for text in (
        "**Sales momentum weakened:** Gross Profit fell.",
        "Sales momentum weakened: Gross Profit fell.",
        "Overview:\nSales momentum weakened: Gross Profit fell.",
    ):
        assert len(measure_mislabels(text, {"Gross Profit": labels})) == 1


def test_an_item_without_measure_labels_gets_no_check() -> None:
    res = _passing_judges().evaluate(
        _item({"must_include": ["a"]}), ChatResult(text_response="**Sales fell:** Gross Profit fell.")
    )

    assert "dashboard_summary_measure_labels_correct" not in res.detail
    assert res.passed is True


@pytest.mark.parametrize(
    ("text", "raw"),
    [("", {}), ("   ", {}), ("**Sales fell:** Gross Profit fell.", {"noData": True})],
)
def test_an_answer_with_nothing_to_read_publishes_no_measure_label_check(text: str, raw: dict[str, Any]) -> None:
    res = _passing_judges().evaluate(
        _item({"must_include": ["a"], "measure_labels": _LABELS}), ChatResult(text_response=text, raw_response=raw)
    )

    assert "dashboard_summary_measure_labels_correct" not in res.detail


@pytest.mark.parametrize(
    ("measure_labels", "message"),
    [
        (["sales"], "must map distinct measure names"),
        ({}, "must map distinct measure names"),
        ({"Gross Profit": []}, "must map distinct measure names"),
        ({"Gross Profit": "sales"}, "must map distinct measure names"),
        ({"Gross Profit": ["sales", " "]}, "must map distinct measure names"),
        ({"Gross Profit": ["sales", "Sales"]}, "must map distinct measure names"),
        ({"Gross Profit": ["sales", 1]}, "must map distinct measure names"),
        ({"Gross Profit": [" sales"]}, "must map distinct measure names"),
        ({"Gross Profit": ["Um*satz"]}, "must map distinct measure names"),
        ({"Gross Profit": ["*"]}, "must map distinct measure names"),
        ({"Gross Profit": ["Umsatz**"]}, "must map distinct measure names"),
        ({" ": ["sales"]}, "must map distinct measure names"),
        ({" Gross Profit ": ["sales"]}, "must map distinct measure names"),
        ({"Gross Profit": ["sales"], "gross profit": ["revenue"]}, "must map distinct measure names"),
        ({"Net Sales": ["sales", "revenue"]}, r"\['sales'\] are part of the measure name 'Net Sales'"),
        ({"Net Sales": ["sal*"]}, r"\['sal\*'\] are part of the measure name 'Net Sales'"),
    ],
)
def test_validate_rejects_measure_labels_the_check_cannot_read(measure_labels: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        DashboardSummaryEvaluator.validate(_item({"must_include": ["a"], "measure_labels": measure_labels}))


def test_validate_rejects_measure_labels_beside_no_data() -> None:
    with pytest.raises(ValueError, match=r"\['measure_labels'\] would never be checked"):
        DashboardSummaryEvaluator.validate(_item({"no_data": True, "measure_labels": {"Gross Profit": ["sales"]}}))


def test_validate_accepts_measure_labels_and_still_needs_a_must_include() -> None:
    DashboardSummaryEvaluator.validate(_item({"must_include": ["a"], "measure_labels": _LABELS}))
    with pytest.raises(ValueError, match="states no must_include"):
        DashboardSummaryEvaluator.validate(_item({"measure_labels": _LABELS}))
