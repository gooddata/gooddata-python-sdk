# (C) 2026 GoodData Corporation
"""`measure_labels`: a measure's figures put under a label that names another measure.

`fixtures/summary_measure_labels.json` holds real summaries captured on staging (24/12 and 28/12/2026) of a
dashboard whose "Total Sales Over Time" chart plots Gross Profit: every one that mislabels, and
every clean one that names a label and the measure, so a looser check shows up as a false hit. The
"negative control" ones were asked for the mislabel by a format hint in the request.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.evaluators._measure_labels import _NO_SENTENCE_END, measure_mislabels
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
    assert len(mislabelled) == 22
    assert len(_CAPTURED) - len(mislabelled) == 55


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
        # an opener starting the heading is no part of a name; a heading before a new sentence or a full stop
        ("**Monthly sales weakened:** Gross Profit fell.", 1),
        ("**Declining sales trend:** Gross Profit fell.", 1),
        ("July sales weakened: Gross Profit fell.", 1),
        ("**Sales momentum weakened** Gross Profit fell.", 1),
        ("1. **Sales momentum weakened.** Gross Profit fell.", 1),
        # a word before a comma leaves the label its clause's subject
        ("Despite the holiday, sales weakened: Gross Profit fell.", 1),
        # a word like "than" or "no" further back in the clause leaves the label its subject
        ("**Lower than expected sales:** Gross Profit fell from $2.6 M to $2.4 M.", 1),
        ("No improvement in sales: Gross Profit fell.", 1),
        ("**Not a strong quarter for sales:** Gross Profit fell.", 1),
        ("The quarter did not end well and sales weakened: Gross Profit fell.", 1),
        # the chart's title between the label and the measure is no other measure
        ("Sales weakened in the Sales Over Time chart: Gross Profit fell from $2.6 M to $2.4 M.", 1),
        # a heading in a table cell
        ("| **Sales momentum weakened** | Gross Profit fell from $2.6 M |", 1),
        ("| Region | **Sales momentum weakened** | Gross Profit fell. |", 1),
        # a label quoted after "says" goes on with a verb of its own; "relative" alone is no "relative to"
        ("The title says sales weakened: Gross Profit fell from $2.6 M to $2.4 M.", 1),
        ("Analysts said sales fell sharply: Gross Profit dropped.", 1),
        ("Analysts said sales, despite strong demand, fell: Gross Profit dropped.", 1),
        ("Analysts said “sales” weakened: Gross Profit fell.", 1),
        ("Analysts said sales' growth slowed: Gross Profit fell.", 1),
        ("The report mentions sales weakened: Gross Profit fell.", 1),
        ("This refers to sales, which fell sharply: Gross Profit dropped.", 1),
        ("**The chart mentions sales, which weakened:** Gross Profit fell.", 1),
        ("**Our relative sales position weakened:** Gross Profit fell.", 1),
        # a figure in the measure's own cell is the measure's
        ("| **Sales momentum weakened:** | At $2.4 M, Gross Profit fell. |", 1),
        ("**Revenue weakened:** Gross Profit fell from July to September.", ["**Revenue weakened:** Gross Profit"]),
        # "alongside" or "followed" takes the subject away only from a label right after it or one linking
        # word after it, and a dot after "followed" or "not" ends its sentence
        (
            "**Sales fell alongside costs:** Gross Profit fell from $2.6 M to $2.4 M.",
            ["**Sales fell alongside costs:** Gross Profit"],
        ),
        ("Revenue fell alongside costs: Gross Profit declined.", ["Revenue fell alongside costs: Gross Profit"]),
        ("**Sales followed the market down:** Gross Profit fell.", 1),
        ("Alongside weaker demand, sales fell: Gross Profit declined.", 1),
        ("**Demand followed the holidays, and sales weakened:** Gross Profit fell.", 1),
        ("**Costs rose and margins followed. Sales weakened.** Gross Profit fell.", 1),
        ("**Costs rose and margins moved alongside. Sales weakened.** Gross Profit fell.", 1),
        ("**Costs followed the holidays and sales weakened:** Gross Profit fell.", 1),
        ("**Margins moved alongside costs and sales weakened:** Gross Profit fell.", 1),
        ("**Costs fell, but margins did not. Sales weakened.** Gross Profit fell.", 1),
        ("**Costs rose faster than. Sales weakened.** Gross Profit fell.", 1),
        # the verb before its subject: an adverb opens the clause
        ("**Then followed sales weakness:** Gross Profit fell.", ["**Then followed sales weakness:** Gross Profit"]),
        ("**Then followed a sales slump:** Gross Profit fell.", 1),
        ("**Then followed the sales slump:** Gross Profit fell.", 1),
        ("**Costs rose, then followed sales weakness:** Gross Profit fell.", 1),
        ("**Costs rose; then followed sales weakness:** Gross Profit fell.", 1),
        ("- Then followed sales weakness: Gross Profit fell.", 1),
        ("> Then followed sales weakness: Gross Profit fell.", 1),
        ("| Q3 | Then followed sales weakness: Gross Profit fell. |", 1),
        # an adverb set off by a comma still opens the clause
        ("**Then, followed sales weakness:** Gross Profit fell.", ["**Then, followed sales weakness:** Gross Profit"]),
        ("**Then, as usual, followed sales weakness:** Gross Profit fell.", 1),
        ("**Then, as expected, too, followed sales weakness:** Gross Profit fell.", 1),
        ("**Costs rose; then, followed sales weakness:** Gross Profit fell.", 1),
        ("**Q3: then, followed sales weakness:** Gross Profit fell.", 1),
        ("**Costs rose – then, followed sales weakness:** Gross Profit fell.", 1),
        ("| Q3 | Then, followed sales weakness: Gross Profit fell. |", 1),
        ("- Then, followed sales weakness: Gross Profit fell.", 1),
        # a listed aside set off by dashes, as by commas
        ("**Then – as expected – followed sales weakness:** Gross Profit fell.", 1),
        ("**Then—as usual—followed sales weakness:** Gross Profit fell.", 1),
        ("**Then -- too -- followed sales weakness:** Gross Profit fell.", 1),
        ("**Costs rose – then – as expected – followed sales weakness:** Gross Profit fell.", 1),
        ("Then – as expected – followed sales weakness: Gross Profit fell.", 1),
        ("**Costs rose – as expected – then followed sales weakness:** Gross Profit fell.", 1),
        ("**Then – too – as expected – followed sales weakness:** Gross Profit fell.", 1),
        # only the verb's own sentence opens its clause
        ("**Margins stabilized. Then followed sales weakness** Gross Profit fell.", 1),
        ("**Margins stabilized. Then, as usual, followed sales weakness** Gross Profit fell.", 1),
        ("Margins stabilized. Then followed sales weakness: Gross Profit fell.", 1),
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
        "net sales slipped 2.1 percent: Gross Profit fell.",
        "net sales reached 15,800,000: Gross Profit fell.",
        "net sales reached USD 15.8 m: Gross Profit fell.",
        "net sales reached USD 15.8: Gross Profit fell.",
        "net sales reached 15.8 bn: Gross Profit fell.",
        "net sales reached 15,800,000, but margins slipped: Gross Profit fell.",
        # bold inside a table cell's text is no heading
        "| Region | Stable **sales** | Gross Profit fell. |",
        # a table's header row, a lone label naming a column or row, a cell with the label's own figure
        "| Period | **Sales momentum** | **Gross Profit** |\n|---|---|---|\n| Q3 | $15.8 M | $7.5 M |",
        "| July | **Revenue** | Gross Profit $2.6 M |",
        "| Region | **Sales momentum** | $15.8 M | Gross Profit | $7.5 M |",
        # bold before a lowercase word goes on with its sentence: no heading
        "The quarter saw stable **sales** and Gross Profit fell.",
        "**Sales** exceeded Gross Profit by $8 M.",
        # a label after a word that makes it no subject of its clause
        "**Cost efficiency versus sales:** Gross Profit fell.",
        "**Cost efficiency versus “sales”:** Gross Profit fell.",
        "The chart does not plot sales: it shows Gross Profit.",
        "Higher margins than sales: Gross Profit rose.",
        "**Profitability relative to sales:** Gross Profit was 47%.",
        "**Profitability relative to the sales trend:** Gross Profit was 47%.",
        "**Profitability softened alongside sales.** Gross Profit decreased from $2.6 M to $2.4 M.",
        "**Profitability weakened alongside sales:** Gross Profit fell.",
        "Profitability weakened alongside sales: Gross Profit fell.",
        "**Profitability followed the sales decline:** Gross Profit fell from $2.6 M to $2.4 M.",
        "**Profitability followed sales:** Gross Profit fell.",
        "**Profitability followed a sales decline:** Gross Profit fell.",
        "**Costs rose, and margins followed the sales decline:** Gross Profit fell.",
        "**In September, margins followed the sales decline:** Gross Profit fell.",
        # an English subject after a phrase with a preposition, or before an aside
        "**In Q3 profitability followed sales:** Gross Profit fell.",
        "**During Q3 profitability followed the sales decline:** Gross Profit fell.",
        "**An uptick in margins followed the sales decline:** Gross Profit fell.",
        "**Profitability, too, followed sales:** Gross Profit fell.",
        "**Margins, then, followed sales:** Gross Profit fell.",
        "**Then, margins, too, followed sales:** Gross Profit fell.",
        "**Next, profitability, as usual, followed the sales decline:** Gross Profit fell.",
        "**Then, also margins, followed sales:** Gross Profit fell.",
        "**Profitability – as usual – followed sales:** Gross Profit fell.",
        "**Profitability—too—followed sales:** Gross Profit fell.",
        "**Profitability – too – as usual – followed sales:** Gross Profit fell.",
        "**Followed sales weakness?** Gross Profit fell.",
        "**Margins stabilized. Profitability followed sales** Gross Profit fell.",
        "**Then margins stabilized. Profitability followed sales** Gross Profit fell.",
        "**Margins vs. sales:** Gross Profit fell.",
        # an opener does not make a name a label: "Net sales" is another measure
        "**Monthly Net Sales:** Gross Profit fell.",
        "The Monthly sales chart shows: Gross Profit by month.",
        # an opener before a capitalized label is a measure's name
        "Annual Revenue held steady: Gross Profit fell 4%.",
        "**Quarterly Revenue:** Gross Profit lagged.",
        # bold inside a line, its full stop or a colon in it, is no heading
        "The quarter closed with weaker **sales.** Gross Profit fell 4%.",
        # another measure named between the heading and the measure
        "**Sales weakened:** Net Sales and Gross Profit fell.",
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


@pytest.mark.parametrize(
    "text",
    [
        "Der Umsatz sank um 2,1 Prozent: Gross Profit fiel.",
        "Der Umsatz lag bei 15,8 Millionen: Gross Profit fiel.",
        "Der Umsatz lag bei 2,1 Mrd.: Gross Profit fiel.",
    ],
)
def test_a_german_figure_in_the_label_clause_is_its_own(text: str) -> None:
    assert measure_mislabels(text, {"Gross Profit": ["Umsatz*"]}) == []


@pytest.mark.parametrize(
    "verb",
    [
        *("says", "said", "reads", "mentions", "mentioned", "refers to", "is referred to", "references", "cites"),
        *("is called", "is named", "is titled", "is labeled"),
    ],
)
@pytest.mark.parametrize(
    "quoted", ["sales, but", "sales, while", "sales, and", "sales, so", "“sales”, but", '"sales" and', "“sales” –"]
)
def test_a_label_quoted_as_a_name_is_no_subject(verb: str, quoted: str) -> None:
    text = f"The title {verb} {quoted} the data differs: Gross Profit is plotted."

    assert measure_mislabels(text, {"Gross Profit": ["sales"]}) == []


@pytest.mark.parametrize(
    "text",
    ["Marge im Verhältnis zum Umsatz: Gross Profit stieg.", "**Marge im Verhältnis zu Umsatz:** Gross Profit stieg."],
)
def test_a_german_label_after_verhaeltnis_is_no_subject(text: str) -> None:
    assert measure_mislabels(text, {"Gross Profit": ["Umsatz*"]}) == []


_GERMAN_LABELS = {
    "Gross Profit": ["Umsatz*", "Erlös", "revenue"],
    "Bruttogewinn": ["Umsatz*", "Erlös", "revenue"],
}


@pytest.mark.parametrize(
    "text",
    [
        "**Profitabilität folgt dem Umsatz:** Der Gross Profit sank.",
        "**Gross Profit folgt dem Umsatzrückgang:** Der Gross Profit fiel.",
        "- **Bruttogewinn folgte dem Umsatzrückgang:** Der Bruttogewinn fiel.",
        "Profitabilität folgt dem Umsatz: Der Gross Profit sank.",
        "**Die Marge folgt dem Erlös:** Der Bruttogewinn sank.",
        "**Die Marge folgt den Umsatzzahlen:** Der Bruttogewinn sank.",
        "**Die Marge folgt der Umsatzentwicklung:** Der Bruttogewinn sank.",
        "**Die Marge folgt Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge – wie üblich – folgt Umsatz:** Der Bruttogewinn sank.",
        "**Folgte dem Umsatzrückgang ein Gewinnrückgang?** Der Bruttogewinn sank.",
        "**Die Marge, wie erwartet, folgt dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge, danach, folgte Umsatz:** Der Bruttogewinn sank.",
        "**Im September, die Marge, wie erwartet, folgte Umsatz:** Der Bruttogewinn sank.",
        "**Dann, auch die Marge, folgte Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte diesem Umsatz:** Der Bruttogewinn sank.",
        # after "dem" / "den" / "diesem" in a clause with "folgt" / "folgte", the label is what is followed
        "**Im September folgte die Marge dem Umsatz:** Der Bruttogewinn sank.",
        "**Profitabilität folgt, wie üblich, dem Umsatz:** Der Bruttogewinn sank.",
        "**Dem Umsatz folgte die Marge:** Der Bruttogewinn sank.",
        "**Auf den Umsatzrückgang folgte die Margenschwäche:** Der Bruttogewinn sank.",
        "Dem Umsatz folgte die Marge: Der Bruttogewinn sank.",
        "**Dem Umsatz – wie erwartet – folgte die Marge:** Der Bruttogewinn sank.",
        "**Dem Umsatz (wie erwartet) folgte die Marge:** Der Bruttogewinn sank.",
        "**Profitabilität folgt, wie üblich, auch, dem Umsatz:** Der Bruttogewinn sank.",
        # the label's own sentence holds the verb when another sentence comes before or after it
        "**Die Kosten stiegen. Dem Umsatz folgte die Marge:** Der Bruttogewinn sank.",
        "**Die Marge folgte dem Umsatz. Danach stiegen die Kosten:** Der Bruttogewinn sank.",
        # "diese" before a noun that is no time opens the subject
        "**Diese Marge folgt Umsatz:** Der Bruttogewinn sank.",
        # "auf" of "folgen auf" opening the clause or after the verb, past lowercase or time words
        "**Auf den Umsatzrückgang folgte die Marge:** Der Bruttogewinn sank.",
        "**Auf dem Umsatz folgte die Marge:** Der Bruttogewinn sank.",
        "**Die Marge folgte auf den Umsatzrückgang:** Der Bruttogewinn sank.",
        "**Die Marge folgte dann auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte im September auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte im 3. Quartal auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte Ende Juli auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte in Q3 auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte nach zwei Monaten auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte, wie erwartet, auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte – wie erwartet – auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte (wie erwartet) auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte – wie erwartet – dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte mit Verzögerung auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte nach dem Einbruch auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte in KW 12 auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte in H2 auf den Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte mit zwei Monaten Verzögerung auf den Umsatz:** Der Bruttogewinn sank.",
        "**Unmittelbar auf den Umsatz folgte die Marge:** Der Bruttogewinn sank.",
        "**Auf diesen Umsatz folgte die Marge:** Der Bruttogewinn sank.",
        # a preposition of an idiom or adverb after the verb
        "**Die Marge folgte nach wie vor dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte nach und nach dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte ab und zu dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte erst nach dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte dicht hinter dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte gemeinsam mit dem Umsatz:** Der Bruttogewinn sank.",
        "**Die Marge folgte Montag auf den Umsatz:** Der Bruttogewinn sank.",
    ],
)
def test_a_german_label_after_folgt_is_no_subject(text: str) -> None:
    assert measure_mislabels(text, _GERMAN_LABELS) == []


# A phrase per token of `_NO_SENTENCE_END`: its dot stands between "folgte" and the label.
_NO_SENTENCE_END_PHRASES = {
    "z": "z. B. im Juli",
    "b": "z. B. Ende Juli",
    "z.b": "z.B. Ende Juli",
    "ca": "ca. 3 Monate später",
    "ggü": "ggü. Vorjahr",
    "inkl": "inkl. Rabatten",
    "exkl": "exkl. Rabatten",
    "zzgl": "zzgl. Steuern",
    "abzgl": "abzgl. Rabatten",
    "bzw": "bzw. Absatz",
    "vgl": "vgl. Vorjahr",
    "vs": "in Q3 vs. Q2",
}
_MONTHS = (
    *("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November"),
    "Dezember",
)
_TIME_NOUNS = ("Woche", "Monat", "Quartal", "Halbjahr", "Jahr", "Sommer", "Winter", "Frühling", "Frühjahr", "Herbst")
_CURRENCIES = ("Euro", "EUR", "USD", "US-Dollar", "Dollar", "CHF", "Franken", "GBP", "Pfund")


def test_every_token_whose_dot_ends_no_sentence_has_a_phrase() -> None:
    assert set(_NO_SENTENCE_END_PHRASES) == _NO_SENTENCE_END


@pytest.mark.parametrize(
    "phrase",
    [
        *_NO_SENTENCE_END_PHRASES.values(),
        # an ordinal before a month or time noun, a scale before a currency
        *(f"am {day}. März" for day in range(1, 32)),
        *(f"am 5. {month}" for month in _MONTHS if month != "März"),
        *(
            f"am 3. {month}."
            for month in ("Jan", "Feb", "Mär", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Okt", "Nov", "Dez")
        ),
        *(
            f"{opener} 3. März"
            for opener in ("zum", "vom", "bis", "ab", "seit", "des", "der", "dem", "den", "beim", "zur")
        ),
        *(f"{opener} 3. März" for opener in ("Ende", "Anfang", "Mitte")),
        "am 03. März",
        "am 1. Werktag",
        "am 3. Tag",
        "im 3. Geschäftsquartal",
        "Anfang des 3. Quartals",
        "in der 12. Kalenderwoche",
        *(
            f"im 3. {noun}"
            for noun in (*_TIME_NOUNS, "Monatsende", "Quartalsende", "Jahresende", "Kalenderwoche", "KW")
        ),
        *(f"in {scale}. {currency}" for scale in ("Mio", "Mrd", "Tsd") for currency in _CURRENCIES),
        *(f"in Mio. {unit}" for unit in ("CZK", "Kč", "Kronen", "Krone", "JPY", "Yen", "PLN", "Zloty", "SEK", "NOK")),
        *(f"in Mio. {unit}" for unit in ("DKK", "HUF", "Forint", "CNY", "Yuan", "Stück", "Einheiten")),
    ],
)
def test_a_dot_of_an_ordinal_or_abbreviation_keeps_folgt_in_the_label_s_sentence(phrase: str) -> None:
    before = f"**Dem Umsatz {phrase} folgte die Marge:** Der Bruttogewinn sank."
    after = f"**Die Marge folgte {phrase} dem Umsatz** Der Gross Profit sank."

    assert measure_mislabels(before, _GERMAN_LABELS) == []
    assert measure_mislabels(after, _GERMAN_LABELS) == []


@pytest.mark.parametrize(
    "text",
    [
        "**Sales held steady:** They peaked in week 12. Gross Profit fell.",
        "Sales slowed after March 31. Overview: Gross Profit fell.",
        "**Sales held steady:** They peaked on day 1. Gross Profit fell.",
        # a word that only starts like a month or time noun, or an English month after an English date
        "**Sales held steady:** They peaked on day 3. Maintenance: Gross Profit fell.",
        "**Sales held steady:** They peaked on day 3. Juniors: Gross Profit fell.",
        "**Sales held steady:** They peaked on day 3. Jahrbuch: Gross Profit fell.",
        *(f"Sales slowed after March 31. {month}: Gross Profit fell." for month in ("September", "August", "Winter")),
        # after a German ordinal, a word that only starts like a month
        "**Umsatz schwach:** Am 3. Mainzer Gross Profit fiel.",
    ],
)
def test_a_number_s_dot_before_a_new_sentence_ends_the_sentence(text: str) -> None:
    assert measure_mislabels(text, _LABELS) == []


@pytest.mark.parametrize(
    "text",
    [
        *(f"**Die Marge folgte am {day}. Dem Umsatz fehlte Schwung** Gross Profit fiel." for day in (1, 12, 31)),
        *(
            f"**Die Marge folgte in {scale}. Dem Umsatz fehlte Schwung** Gross Profit fiel."
            for scale in ("Mio", "Mrd", "Tsd")
        ),
        "**Die Marge folgte im 3. Dem Umsatz fehlte Schwung** Gross Profit fiel.",
    ],
)
def test_an_ordinal_or_scale_dot_before_another_word_ends_the_verb_s_sentence(text: str) -> None:
    assert len(measure_mislabels(text, _GERMAN_LABELS)) == 1


@pytest.mark.parametrize(
    ("text", "hits"),
    [
        ("**Umsatz folgt dem Trend:** Der Gross Profit sank.", ["**Umsatz folgt dem Trend:** Der Gross Profit"]),
        ("**Umsatz rückläufig:** Der Bruttogewinn sank.", ["**Umsatz rückläufig:** Der Bruttogewinn"]),
        ("**Erlös rückläufig:** Der Gross Profit sank.", ["**Erlös rückläufig:** Der Gross Profit"]),
        ("Der Umsatz folgte dem Vormonat: Der Bruttogewinn sank.", ["Umsatz folgte dem Vormonat: Der Bruttogewinn"]),
        ("Umsatz folgt dem Trend: Der Gross Profit sank.", ["Umsatz folgt dem Trend: Der Gross Profit"]),
        # "dem" / "den" with no "folgt" in the clause: the label is the topic
        ("**Druck auf den Umsatz:** Der Gross Profit sank.", ["**Druck auf den Umsatz:** Der Gross Profit"]),
        ("**Rückgang bei dem Umsatz:** Der Bruttogewinn sank.", 1),
        ("**Schwäche bei diesem Umsatz:** Der Bruttogewinn sank.", 1),
        ("Druck auf den Umsatz: Der Gross Profit sank.", 1),
        ("**Druck auf den Umsatz, die Marge folgte:** Der Gross Profit sank.", 1),
        ("**Die Marge folgte, Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Wie erwartet folgte, Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Folgt man dem Trend, Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Druck auf den Umsatz (die Marge folgte):** Der Gross Profit sank.", 1),
        ("**Druck auf den Umsatz; die Marge folgte:** Der Gross Profit sank.", 1),
        ("**Die Marge folgte, Druck, wie erwartet, auf den Umsatz:** Der Gross Profit sank.", 1),
        # "dem" / "den" after a preposition holds the label in a phrase of another word, with "folgte" in the clause too
        ("**Im September folgte Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Druck auf den Umsatz folgte im Oktober:** Der Gross Profit sank.", 1),
        ("**Im September folgte der Druck für den Umsatz:** Der Gross Profit sank.", 1),
        ("**Im September folgte der Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        # a noun right before the preposition reads as holding the label, also where it is the subject of "folgen auf",
        # as on master
        ("**Im September folgte die Marge auf den Umsatz:** Der Bruttogewinn sank.", 1),
        ("**Druck – wie erwartet – auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Die Marge folgt und folgte Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Die Marge folgte – Druck auf den Umsatz:** Der Gross Profit sank.", 1),
        ("**Im September folgte Druck auf dem Umsatz:** Der Gross Profit sank.", 1),
        ("**Im September folgte Druck auf diesem Umsatz:** Der Gross Profit sank.", 1),
        *(
            (f"**Im September folgte Druck {preposition} den Umsatz:** Der Gross Profit sank.", 1)
            for preposition in (
                *("für", "über", "gegen", "um", "durch", "an", "bei", "mit", "nach", "von", "zu", "unter", "vor"),
                *("hinter", "neben", "zwischen", "in", "aus", "seit", "während", "bis", "ab"),
            )
        ),
        # "folgt" / "folgte" in another sentence than the label
        ("**Druck auf den Umsatz. Danach folgte eine Erholung:** Der Gross Profit sank.", 1),
        ("**Druck auf den Umsatz. Danach folgte eine Erholung** Der Gross Profit sank.", 1),
        ("**Druck auf den Umsatz im Jahr 2024. Danach folgte eine Erholung** Gross Profit fiel.", 1),
        ("**Druck auf den Umsatz. Danach folgte eine Erholung** Gross Profit fiel.", 1),
        ("**Die Marge folgte. Druck auf den Umsatz** Gross Profit fiel.", 1),
        # two linking words after a no-subject word read as a subject, as on master
        ("**Marge verglichen mit dem Umsatz:** Der Gross Profit sank.", 1),
        # a dot after "folgte" ends its sentence
        ("**Die Kosten stiegen, die Marge folgte. Umsatz schwächer.** Der Gross Profit sank.", 1),
    ],
)
def test_a_german_label_that_is_its_clause_s_subject_is_flagged(text: str, hits: list[str] | int) -> None:
    found = measure_mislabels(text, _GERMAN_LABELS)

    assert (len(found) if isinstance(hits, int) else found) == hits


@pytest.mark.parametrize(
    "text",
    [
        # the verb before its subject: an adverb or any part but the subject opens the clause
        "**Im September folgte der Umsatzrückgang:** Der Gross Profit fiel.",
        "**Danach folgte die Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Danach folgte das Umsatzplus:** Der Gross Profit fiel.",
        "**Im September folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "Im September folgte Umsatzschwäche: Der Bruttogewinn sank.",
        "**Dann folgt der Umsatzrückgang:** Der Gross Profit fiel.",
        "**Im September folgten Umsatzrückgänge:** Der Bruttogewinn sank.",
        "**Nach dem Hoch im August folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Für die Marge folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Dem Höchststand folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Auf den Höchststand folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Danach, folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Danach, wie erwartet, folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Dem folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Diesem folgte der Umsatzrückgang:** Der Gross Profit fiel.",
        "**Den folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Diesem Trend folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Im September, folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        # a time adverb or phrase opens the clause
        "**Ende September folgte der Umsatzrückgang:** Der Gross Profit sank.",
        "**Anfang Juli folgte der Umsatzrückgang:** Der Gross Profit sank.",
        "**Mitte August folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Letzten Monat folgte der Umsatzrückgang:** Der Gross Profit sank.",
        "**Vergangene Woche folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Diesen Monat folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Zuletzt folgte der Umsatzrückgang:** Der Gross Profit sank.",
        "**Zunächst folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Seitdem folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "**Kurz darauf folgte Umsatzschwäche:** Der Bruttogewinn sank.",
        "Ende September folgte Umsatzschwäche: Der Bruttogewinn sank.",
        # a question opens with its verb: "der" / "die" / "das" after it opens the subject
        "**Folgte der Umsatzrückgang?** Der Gross Profit fiel.",
        "**Folgte die Umsatzschwäche?** Der Bruttogewinn sank.",
    ],
)
def test_a_german_label_after_a_verb_before_its_subject_counts(text: str) -> None:
    assert len(measure_mislabels(text, _GERMAN_LABELS)) == 1


@pytest.mark.parametrize(
    "opener",
    [
        *("Zuletzt", "Zunächst", "Anfangs", "Seitdem", "Seither", "Kürzlich", "Inzwischen", "Mittlerweile", "Gestern"),
        *("Heute", "Zuvor", "Vorher", "Damals", "Kurz darauf", "Kurz danach", "September", "Oktober 2025", "März"),
        *(
            "Letzte Woche",
            "Letzten Monat",
            "Vorletzten Monat",
            "Vorigen Monat",
            "Vergangenes Quartal",
            "Dieses Halbjahr",
        ),
        *("Letztes Jahr", "Diesen Sommer", "Diesen Winter", "Letzten Frühling", "Dieses Frühjahr", "Letzten Herbst"),
        *("Vergangenes Monatsende", "Dieses Quartalsende", "Letztes Jahresende", "Zwei Monate später"),
        *("Drei Wochen danach", "Einen Tag darauf", "Ein Jahr später", "Zwei Quartale danach", "Bereits im Juli"),
        *("Erst im Oktober", "Schon im Mai", "Noch im Dezember", "Ende September", "Anfang Juli", "Mitte August"),
        *("Gegen Ende September", "Gegen Monatsende", "Durch den Preisdruck", "Wegen der Saison", "Trotz des Hochs"),
        *("Innerhalb des Quartals", "Zwischen Juli und August", "Binnen eines Monats", "Dank der Aktion"),
    ],
)
def test_a_german_time_or_listed_opener_puts_the_verb_before_its_subject(opener: str) -> None:
    text = f"**{opener} folgte Umsatzschwäche:** Der Bruttogewinn sank."
    assert len(measure_mislabels(text, _GERMAN_LABELS)) == 1, text


@pytest.mark.parametrize(
    ("text", "measure_labels"),
    [
        ("**Plötzlich folgte Umsatzschwäche:** Der Bruttogewinn sank.", _GERMAN_LABELS),
        ("**Suddenly followed a sales slump:** Gross Profit fell.", {"Gross Profit": ["sales"]}),
        # English keeps its subject after a phrase with a preposition, so the rare verb first there is missed
        ("In September followed the sales slump: Gross Profit fell.", {"Gross Profit": ["sales"]}),
    ],
)
def test_an_opener_not_listed_before_followed_or_folgt_is_a_known_miss(
    text: str, measure_labels: dict[str, list[str]]
) -> None:
    # read as the subject before the verb; pinned so a change to the opener lists shows
    assert measure_mislabels(text, measure_labels) == []


@pytest.mark.parametrize(
    ("text", "measure_labels"),
    [
        *(
            (f"**Then, {aside}, followed sales weakness:** Gross Profit fell.", {"Gross Profit": ["sales"]})
            for aside in ("too", "also", "again", "once more", "in turn", "predictably", "as usual", "as expected")
        ),
        ("**Then, as before, followed sales weakness:** Gross Profit fell.", {"Gross Profit": ["sales"]}),
        *(
            (f"**Danach, {aside}, folgte Umsatzschwäche:** Der Bruttogewinn sank.", _GERMAN_LABELS)
            for aside in ("auch", "ebenfalls", "erneut", "wieder", "wie erwartet", "wie üblich", "wie gewohnt")
        ),
        ("**Danach – wie erwartet – folgte Umsatzschwäche:** Der Bruttogewinn sank.", _GERMAN_LABELS),
    ],
)
def test_an_opener_followed_by_a_listed_aside_still_opens_the_clause(
    text: str, measure_labels: dict[str, list[str]]
) -> None:
    assert len(measure_mislabels(text, measure_labels)) == 1


@pytest.mark.parametrize(
    ("text", "measure_labels"),
    [
        ("**Then, as it happens, followed sales weakness:** Gross Profit fell.", {"Gross Profit": ["sales"]}),
        ("**Costs rose, then, followed sales weakness:** Gross Profit fell.", {"Gross Profit": ["sales"]}),
        ("**Then – as it happens – followed sales weakness:** Gross Profit fell.", {"Gross Profit": ["sales"]}),
        ("**Danach, wie man sieht, folgte Umsatzschwäche:** Der Bruttogewinn sank.", _GERMAN_LABELS),
    ],
)
def test_an_opener_among_asides_before_followed_or_folgt_is_a_known_miss(
    text: str, measure_labels: dict[str, list[str]]
) -> None:
    # an unlisted aside, set off by commas or dashes, or a clause before the opener reads as a subject and its
    # asides, the form of "Then, margins, too, followed sales:"; pinned so a change shows
    assert measure_mislabels(text, measure_labels) == []


@pytest.mark.parametrize(
    ("measure_labels", "text"),
    [
        ({"Gross-Profit": ["sales"]}, "**Sales weakened:** Gross Profit fell."),
        ({"Gross Profit": ["net  sales"]}, "**Net sales weakened:** Gross Profit fell."),
        ({"Gross Profit": ["net-sales"]}, "**Net sales weakened:** Gross Profit fell."),
        ({"# of Orders": ["sales"]}, "Sales fell: # of Orders dropped."),
    ],
)
def test_a_hyphen_or_double_space_in_a_name_still_matches(measure_labels: dict[str, list[str]], text: str) -> None:
    assert len(measure_mislabels(text, measure_labels)) == 1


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
    # no colon, so the clause check does not read the line either; a new sentence after the heading
    text = f"**Sales momentum weakened** {('In the third quarter ' * 2)[:gap]} Gross Profit fell."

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
        ({"Gross Profit": ["sales:"]}, "must map distinct measure names"),
        ({"Gross Profit": ["net sales", "net  sales"]}, "must map distinct measure names"),
        ({"Gross Profit": ["net sales", "net-sales"]}, "must map distinct measure names"),
        ({"Gross Profit": ["sales"], "Gross-Profit": ["revenue"]}, "must map distinct measure names"),
        ({"Net  Sales": ["net sales"]}, r"\['net sales'\] are part of the measure name 'Net  Sales'"),
        ({" ": ["sales"]}, "must map distinct measure names"),
        ({" Gross Profit ": ["sales"]}, "must map distinct measure names"),
        ({"Gross Profit": ["sales"], "gross profit": ["revenue"]}, "must map distinct measure names"),
        ({"Net Sales": ["sales", "revenue"]}, r"\['sales'\] are part of the measure name 'Net Sales'"),
        ({"Net Sales": ["sal*"]}, r"\['sal\*'\] are part of the measure name 'Net Sales'"),
        ({"Net-Sales": ["sales"]}, r"\['sales'\] are part of the measure name 'Net-Sales'"),
    ],
)
def test_validate_rejects_measure_labels_the_check_cannot_read(measure_labels: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        DashboardSummaryEvaluator.validate(_item({"must_include": ["a"], "measure_labels": measure_labels}))


def test_validate_rejects_measure_labels_beside_no_data() -> None:
    with pytest.raises(ValueError, match=r"\['measure_labels'\] would never be checked"):
        DashboardSummaryEvaluator.validate(_item({"no_data": True, "measure_labels": {"Gross Profit": ["sales"]}}))


@pytest.mark.parametrize("measure", ["# of Orders", "Margin %", "Revenue (USD)", "Presales Revenue"])
def test_validate_accepts_a_measure_name_with_a_symbol_at_its_edge_or_a_label_inside_a_word(measure: str) -> None:
    DashboardSummaryEvaluator.validate(_item({"must_include": ["a"], "measure_labels": {measure: ["sales"]}}))


def test_validate_accepts_measure_labels_and_still_needs_a_must_include() -> None:
    DashboardSummaryEvaluator.validate(_item({"must_include": ["a"], "measure_labels": _LABELS}))
    with pytest.raises(ValueError, match="states no must_include"):
        DashboardSummaryEvaluator.validate(_item({"measure_labels": _LABELS}))
