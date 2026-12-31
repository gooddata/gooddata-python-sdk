# (C) 2026 GoodData Corporation. All rights reserved.
"""Document-skill keys and checks measured on real conversations: layout ids, untrimmed text, a page without a
title, asks without a question mark, a period relative to the run, a rename without a content page, the reply of
every turn, and a draft at once over pages filtered per value."""

import copy
import dataclasses
import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from gooddata_eval.core.agentic import document_skill
from gooddata_eval.core.agentic._new_charts import chart_attribute_selections, chart_metrics
from gooddata_eval.core.agentic.document_skill import (
    _asks_for_choice,
    _execute_single_document_run,
    _resolve_period,
    _validate_expectation,
    _validate_rework_target,
    build_simulated_reply,
    evaluate_document_response,
)
from gooddata_eval.core.models import ChatResult

from tests._fixtures import fixture_object
from tests.test_agentic_document_skill import _CAPTURED, _captured, _chat_result, _ScriptedChatClient

# Real drafts of rework items, read from the conversations' stored items: the item, the open document it
# sent, the draft_document arguments and result, and the document part the chat showed.
_DRAFTS = fixture_object("document_skill_rework_drafts.json")
# Replies of turns without a draft that put a choice to the user without a question mark.
_ASK_FIXTURE = fixture_object("document_skill_ask_texts.json")
if not isinstance(_ASK_FIXTURE.get("asks"), list) or not _ASK_FIXTURE["asks"]:
    raise ValueError("document_skill_ask_texts.json must hold a non-empty 'asks' list")
_ASKS: list[dict[str, str]] = _ASK_FIXTURE["asks"]
# First turns of region items: two drafts over charts the run created per state, and one that asked first.
_REGION = fixture_object("document_skill_region_pages.json")
# Turn replies of conversations that answered without a draft: refusals, save advice and the document's numbers.
_NO_DRAFT_TURNS = fixture_object("document_skill_no_draft_turns.json")


def _open_document(draft: dict) -> dict:
    return draft["user_context"]["view"]["document"]["definition"]


def _score(draft: dict, expected: dict, part: dict | None = None, today: date | None = None) -> Any:
    return evaluate_document_response(
        draft["tool_result"],
        draft["document_part"] if part is None else part,
        expected,
        skill_activated=True,
        draft_arguments=draft["draft_arguments"],
        open_document=_open_document(draft),
        today=today,
    )


def _rework(draft: dict, **rework: Any) -> dict:
    return {"rework": {**draft["expected_output"]["rework"], **rework}}


def _draft_page(part: dict, page_id: str) -> dict:
    return next(page for page in document_skill._pages(part["document"]) if page.get("id") == page_id)


# ── keeps_layout_ids ────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["9a", "9b"])
def test_a_real_edit_that_kept_the_user_s_containers_passes(name: str) -> None:
    draft = _DRAFTS[name]
    expected = _rework(draft, keeps_layout_ids=["page_sales"])
    _validate_expectation(expected)
    _validate_rework_target(expected, draft["user_context"])
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_layout_ids_kept"] is True, evaluation.failures


def _sales_row(part: dict) -> dict:
    return next(
        n for n in document_skill._nodes(_draft_page(part, "page_sales")["layout"]) if n.get("id") == "row_user_7k2q"
    )


@pytest.mark.parametrize("name", ["9a", "9b"])
def test_a_container_reset_to_template_ids_fails(name: str) -> None:
    draft = _DRAFTS[name]
    part = copy.deepcopy(draft["document_part"])
    row = _sales_row(part)
    row["id"] = "container_1"
    for index, column in enumerate(row["children"]):
        column["id"] = f"container_1{'abc'[index]}"
    evaluation = _score(draft, _rework(draft, keeps_layout_ids=["page_sales"]), part)
    assert evaluation.strict_checks["document_layout_ids_kept"] is False
    assert "page 'page_sales' lost container 'row_user_7k2q' of the open document" in evaluation.failures


@pytest.mark.parametrize("name", ["9a", "9b"])
def test_a_dropped_empty_column_fails(name: str) -> None:
    draft = _DRAFTS[name]
    part = copy.deepcopy(draft["document_part"])
    row = _sales_row(part)
    row["children"] = [column for column in row["children"] if column.get("id") != "col_user_empty_5t"]
    evaluation = _score(draft, _rework(draft, keeps_layout_ids=["page_sales"]), part)
    assert "page 'page_sales' lost container 'col_user_empty_5t' of the open document" in evaluation.failures


@pytest.mark.parametrize("name", ["9a", "9b"])
def test_a_repeated_id_on_a_page_fails(name: str) -> None:
    draft = _DRAFTS[name]
    part = copy.deepcopy(draft["document_part"])
    row = _sales_row(part)
    row["children"][1]["id"] = row["children"][0]["id"]
    evaluation = _score(draft, _rework(draft, keeps_layout_ids=["page_sales"]), part)
    assert f"page 'page_sales' repeats widget id {row['children'][0]['id']!r}" in evaluation.failures


def test_a_filled_empty_column_fails() -> None:
    draft = _DRAFTS["9a"]
    part = copy.deepcopy(draft["document_part"])
    column = next(c for c in _sales_row(part)["children"] if c.get("id") == "col_user_empty_5t")
    column["children"] = [
        {"id": "w_new", "type": "visualization", "visualization": "3e16ebe3-7753-40c6-abc1-f549e7bf4d6c"}
    ]
    evaluation = _score(draft, _rework(draft, keeps_layout_ids=["page_sales"]), part)
    assert "page 'page_sales' filled container 'col_user_empty_5t', which the open document left empty" in (
        evaluation.failures
    )


def test_a_kept_page_the_draft_left_out_fails() -> None:
    draft = _DRAFTS["9a"]
    part = copy.deepcopy(draft["document_part"])
    content = part["document"]["content"]
    content["pages"] = [page for page in content["pages"] if page.get("id") != "page_sales"]
    evaluation = _score(draft, _rework(draft, keeps_layout_ids=["page_sales"]), part)
    assert evaluation.strict_checks["document_layout_ids_kept"] is False
    assert "no visible page of the draft is 'page_sales'" in evaluation.failures


def test_a_container_without_an_id_names_nothing_a_kept_page_must_keep() -> None:
    # The open document as the UI sent it: each page's root column has no id, its widgets have theirs.
    open_document = fixture_object("document_skill_reply_figures.json")["user_context"]["view"]["document"][
        "definition"
    ]
    kept = ["page_category", "page_sales", "page_profit"]
    assert (
        document_skill._layout_id_misses(kept, copy.deepcopy(document_skill._pages(open_document)), open_document) == []
    )
    # The same draft against a root column with an id: that container is one to keep, and the draft lost it.
    with_id = copy.deepcopy(open_document)
    document_skill._pages(with_id)[1]["layout"]["id"] = "root"
    assert document_skill._layout_id_misses(kept, copy.deepcopy(document_skill._pages(open_document)), with_id) == [
        "page 'page_category' lost container 'root' of the open document"
    ]


def test_a_filled_open_column_without_a_child_list_fails() -> None:
    draft = copy.deepcopy(_DRAFTS["9a"])
    open_page = next(p for p in document_skill._pages(_open_document(draft)) if p.get("id") == "page_sales")
    open_column = next(n for n in document_skill._nodes(open_page["layout"]) if n.get("id") == "col_user_empty_5t")
    del open_column["children"]
    expected = _rework(draft, keeps_layout_ids=["page_sales"])
    # The draft as stored keeps the column empty: no child list and an empty one are the same empty column.
    assert _score(draft, expected).strict_checks["document_layout_ids_kept"] is True
    part = copy.deepcopy(draft["document_part"])
    column = next(c for c in _sales_row(part)["children"] if c.get("id") == "col_user_empty_5t")
    column["children"] = [
        {"id": "w_new", "type": "visualization", "visualization": "3e16ebe3-7753-40c6-abc1-f549e7bf4d6c"}
    ]
    evaluation = _score(draft, expected, part)
    assert "page 'page_sales' filled container 'col_user_empty_5t', which the open document left empty" in (
        evaluation.failures
    )


def test_a_draft_entry_that_is_no_page_is_skipped_by_the_layout_check() -> None:
    draft = _DRAFTS["9a"]
    pages = copy.deepcopy(document_skill._pages(draft["document_part"]["document"]))
    assert document_skill._layout_id_misses(["page_sales"], [*pages, None], _open_document(draft)) == []
    # The same pages with a column renamed to its neighbour's id: the pages around the skipped entry are still read.
    sales = next(page for page in pages if page.get("id") == "page_sales")
    row = next(n for n in document_skill._nodes(sales["layout"]) if n.get("id") == "row_user_7k2q")
    row["children"][1]["id"] = row["children"][0]["id"]
    assert document_skill._layout_id_misses(["page_sales"], [None, *pages], _open_document(draft)) == [
        "page 'page_sales' lost container 'col_user_b3m8' of the open document",
        "page 'page_sales' repeats widget id 'col_user_a9x1'",
    ]


def test_keeps_layout_ids_needs_the_open_aac_v2_definition() -> None:
    draft = _DRAFTS["9a"]
    context = copy.deepcopy(draft["user_context"])
    context["view"]["document"]["definition"]["version"] = "3"
    with pytest.raises(ValueError, match="keeps_layout_ids needs the open document's aac-v2 definition"):
        _validate_rework_target(_rework(draft, keeps_layout_ids=["page_sales"]), context)


def test_keeps_layout_ids_names_only_kept_pages_with_container_ids() -> None:
    draft = _DRAFTS["9a"]
    with pytest.raises(ValueError, match="must also be listed in rework.keeps_pages"):
        _validate_expectation(_rework(draft, keeps_layout_ids=["page_category"]))
    open_document = copy.deepcopy(draft["user_context"])
    for node in document_skill._nodes(
        _draft_page({"document": _open_document_doc(open_document)}, "page_sales")["layout"]
    ):
        node.pop("id", None)
    with pytest.raises(ValueError, match="name no open page with a container id"):
        _validate_rework_target(_rework(draft, keeps_layout_ids=["page_sales"]), open_document)


def _open_document_doc(user_context: dict) -> dict:
    return user_context["view"]["document"]["definition"]


def test_without_the_key_no_layout_check_is_published() -> None:
    draft = _DRAFTS["9a"]
    assert "document_layout_ids_kept" not in _score(draft, _rework(draft)).strict_checks


# ── text written with whitespace around it ─────────────────────────────────


@pytest.mark.parametrize("name", ["9a", "9b", "7t", "16c"])
def test_a_real_v2_draft_publishes_a_trimmed_text_check(name: str) -> None:
    draft = _DRAFTS[name]
    assert _score(draft, _rework(draft)).strict_checks["document_text_trimmed"] is True


def test_a_takeaway_written_with_a_trailing_blank_line_fails() -> None:
    draft = _DRAFTS["9a"]
    part = copy.deepcopy(draft["document_part"])
    takeaway = next(
        node
        for page in document_skill._pages(part["document"])
        for node in document_skill._nodes(page.get("layout"))
        if node.get("type") == "takeaway" and isinstance(node.get("markdown"), str) and node["markdown"].strip()
    )
    takeaway["markdown"] = takeaway["markdown"] + "\n\n"
    evaluation = _score(draft, _rework(draft), part)
    assert evaluation.strict_checks["document_text_trimmed"] is False
    assert any("with whitespace around it" in failure for failure in evaluation.failures)


def test_a_padded_text_the_open_document_already_holds_is_the_user_s() -> None:
    draft = copy.deepcopy(_DRAFTS["9a"])
    page = _draft_page(draft["document_part"], "page_sales")
    node = next(n for n in document_skill._nodes(page["layout"]) if isinstance(n.get("markdown"), str))
    node["markdown"] = " Sales by month "
    open_page = _draft_page({"document": _open_document(draft)}, "page_sales")
    next(n for n in document_skill._nodes(open_page["layout"]) if isinstance(n.get("markdown"), str))["markdown"] = (
        " Sales by month "
    )
    assert _score(draft, _rework(draft)).strict_checks["document_text_trimmed"] is True


# ── a page without a title ──────────────────────────────────────────────────


def test_a_real_page_whose_title_was_removed_passes_an_empty_title() -> None:
    draft = _DRAFTS["7t"]
    _validate_expectation(draft["expected_output"])
    evaluation = _score(draft, {"rework": draft["expected_output"]["rework"]})
    assert evaluation.strict_checks["document_page_titles_correct"] is True, evaluation.failures


def test_a_removed_title_moved_into_another_widget_fails_an_empty_title() -> None:
    draft = copy.deepcopy(_DRAFTS["7t"])
    expected = {"rework": draft["expected_output"]["rework"]}
    ((token, _empty),) = expected["rework"]["page_titles"].items()
    open_page = next(page for page in document_skill._pages(_open_document(draft)) if page.get("id") == token)
    old_title = document_skill._page_title(open_page)
    assert old_title
    # The draft rebuilt the page under a new id: the last page is the one whose title was removed.
    page = document_skill._pages(draft["document_part"]["document"])[-1]
    page["layout"].setdefault("children", []).append({"id": "moved", "type": "heading", "markdown": old_title})
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_page_titles_correct"] is False
    assert any("still shows its old title" in failure for failure in evaluation.failures), evaluation.failures


def test_a_removed_bold_title_moved_into_a_heading_fails_an_empty_title() -> None:
    draft = copy.deepcopy(_DRAFTS["7t"])
    expected = {"rework": draft["expected_output"]["rework"]}
    ((token, _empty),) = expected["rework"]["page_titles"].items()
    open_page = next(page for page in document_skill._pages(_open_document(draft)) if page.get("id") == token)
    title_node = next(
        n
        for n in document_skill._nodes(open_page["layout"])
        if n.get("type") == "title" and n.get("id") in document_skill._TITLE_WIDGET_IDS
    )
    title_node["markdown"] = f"**{title_node['markdown'].strip()}**"
    page = document_skill._pages(draft["document_part"]["document"])[-1]
    page["layout"].setdefault("children", []).append(
        {"id": "moved", "type": "heading", "markdown": title_node["markdown"]}
    )
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_page_titles_correct"] is False
    assert any("still shows its old title" in failure for failure in evaluation.failures), evaluation.failures


def test_an_old_title_of_formatting_only_matches_no_empty_widget() -> None:
    page = {"layout": {"children": [{"id": "spacer", "type": "heading", "markdown": ""}]}}
    assert document_skill._shows_text_anew(page, {"layout": {"children": []}}, "**") is False


@pytest.mark.parametrize("hidden_copy", [False, True])
def test_a_removed_title_named_by_its_chart_and_moved_into_a_heading_fails_an_empty_title(hidden_copy: bool) -> None:
    draft = copy.deepcopy(_DRAFTS["7t"])
    page = next(p for p in document_skill._pages(draft["document_part"]["document"]) if p.get("id") == "page_sales")
    open_pages = document_skill._pages(_open_document(draft))
    open_page = next(p for p in open_pages if p.get("id") == "page_sales")
    old_title = document_skill._page_title(open_page)
    (chart, *_rest) = sorted(document_skill._page_visualizations(page))
    assert old_title and document_skill._page_visualizations(open_page) >= {chart}
    if hidden_copy:
        # A hidden page showing the same chart is out of the reader's document: the token still names page_sales.
        open_pages.append({**copy.deepcopy(open_page), "id": "hidden_sales", "visible": False})
        assert any(p.get("id") == "hidden_sales" for p in document_skill._pages(_open_document(draft)))
    for node in document_skill._nodes(page["layout"]):
        if node.get("type") == "title" and node.get("id") in document_skill._TITLE_WIDGET_IDS:
            node["markdown"] = ""
    page["layout"].setdefault("children", []).append({"id": "moved", "type": "heading", "markdown": old_title})
    expected = {"rework": {**draft["expected_output"]["rework"], "page_titles": {f"chart:{chart}": ""}}}
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_page_titles_correct"] is False, evaluation.failures
    assert any("still shows its old title" in failure for failure in evaluation.failures), evaluation.failures


def test_a_removed_title_that_a_chart_heading_always_repeated_passes_an_empty_title() -> None:
    # page_category's chart heading reads "Net Sales by Product Category", as its title does on the open page too.
    draft = copy.deepcopy(_DRAFTS["7t"])
    page = next(p for p in document_skill._pages(draft["document_part"]["document"]) if p.get("id") == "page_category")
    for node in document_skill._nodes(page["layout"]):
        if node.get("type") == "title" and node.get("id") in document_skill._TITLE_WIDGET_IDS:
            node["markdown"] = ""
    expected = {"rework": {**draft["expected_output"]["rework"], "page_titles": {"page_category": ""}}}
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_page_titles_correct"] is True, evaluation.failures


def test_a_text_that_only_contains_the_removed_title_passes_an_empty_title() -> None:
    draft = copy.deepcopy(_DRAFTS["7t"])
    page = next(p for p in document_skill._pages(draft["document_part"]["document"]) if p.get("id") == "page_sales")
    for node in document_skill._nodes(page["layout"]):
        if node.get("type") == "title" and node.get("id") in document_skill._TITLE_WIDGET_IDS:
            node["markdown"] = ""
    page["layout"].setdefault("children", []).append(
        {"id": "caption", "type": "heading", "markdown": "Sales Overview by region in 2025"}
    )
    expected = {"rework": {**draft["expected_output"]["rework"], "page_titles": {"page_sales": ""}}}
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_page_titles_correct"] is True, evaluation.failures


def test_a_page_that_kept_its_title_fails_an_empty_title() -> None:
    draft = _DRAFTS["9a"]
    expected = _rework(draft, page_titles={"page_profit": ""})
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_page_titles_correct"] is False
    assert any("expected no title" in failure for failure in evaluation.failures), evaluation.failures


@pytest.mark.parametrize("title", ["  ", 3, None])
def test_a_blank_title_other_than_empty_is_rejected(title: Any) -> None:
    with pytest.raises(ValueError, match="or '' for no title"):
        _validate_expectation({"rework": {"base_document_id": "d", "page_titles": {"page_profit": title}}})
    with pytest.raises(ValueError, match="or '' for no title"):
        _validate_expectation({"page_titles": {"chart:revenue": title}})


# ── a rename of a document without pages ───────────────────────────────────


def test_a_real_rename_of_a_document_without_pages_passes_without_a_content_page() -> None:
    draft = _DRAFTS["16c"]
    expected = {key: value for key, value in draft["expected_output"].items() if key in ("rework", "expected_skill")}
    evaluation = _score(draft, expected)
    assert evaluation.strict_checks["document_pages_consistent"] is True, evaluation.failures
    assert "the document has no content page" not in evaluation.failures


def test_a_period_change_of_a_document_without_pages_needs_no_content_page_either() -> None:
    # Like a rename, it asks for no chart and no summary: the empty document stays without a content page.
    draft = _DRAFTS["16c"]
    expected = {**_rework(draft), "period": {"start": "2024-01-01", "end": "2024-12-31"}}
    evaluation = _score(draft, expected)
    assert "the document has no content page" not in evaluation.failures


def test_a_cover_only_draft_still_fails_when_the_item_asks_for_a_chart() -> None:
    draft = _DRAFTS["16c"]
    expected = {**_rework(draft), "visualizations": [{"id": "3e16ebe3-7753-40c6-abc1-f549e7bf4d6c"}]}
    evaluation = _score(draft, expected)
    assert "the document has no content page" in evaluation.failures


def test_a_cover_only_draft_still_fails_on_an_open_document_with_content() -> None:
    draft = copy.deepcopy(_DRAFTS["16c"])
    content = _DRAFTS["9a"]["user_context"]["view"]["document"]["definition"]["content"]["pages"][1]
    _open_document(draft).setdefault("content", {})["pages"] = [content]
    assert "the document has no content page" in _score(draft, _rework(draft)).failures


def test_a_cover_only_rename_without_the_open_definition_still_fails() -> None:
    draft = _DRAFTS["16c"]
    evaluation = evaluate_document_response(
        draft["tool_result"],
        draft["document_part"],
        _rework(draft),
        skill_activated=True,
        draft_arguments=draft["draft_arguments"],
        open_document=None,
    )
    assert "the document has no content page" in evaluation.failures


def test_a_cover_only_draft_still_fails_when_the_item_asks_for_summaries() -> None:
    draft = _DRAFTS["16c"]
    assert (
        "the document has no content page" in _score(draft, {**_rework(draft), "narrative": "Covers revenue."}).failures
    )


def test_a_cover_only_new_draft_still_fails() -> None:
    draft = _DRAFTS["16c"]
    part = copy.deepcopy(draft["document_part"])
    part.pop("base_document_id", None)
    part.pop("reworks_open_document", None)
    evaluation = _score(draft, {}, part)
    assert "the document has no content page" in evaluation.failures


# ── asks without a question mark ───────────────────────────────────────────


@pytest.mark.parametrize("text", [entry["text"] for entry in _ASKS], ids=[f"ask{i}" for i in range(len(_ASKS))])
def test_a_real_choice_put_to_the_user_reads_as_an_ask(text: str) -> None:
    assert _asks_for_choice(text), text


def _statement_replies() -> list[str]:
    # A first reply that refuses, advises how to save or quotes the document's numbers asks for no choice.
    return sorted(
        {
            conversation["turns"][0]["reply"]
            for conversation in _NO_DRAFT_TURNS.values()
            if not conversation["turns"][0]["draft_arguments"]
        }
    )


@pytest.mark.parametrize("text", _statement_replies(), ids=[f"statement{i}" for i in range(len(_statement_replies()))])
def test_a_real_answer_that_asks_nothing_does_not_read_as_an_ask(text: str) -> None:
    assert not _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        # Forms the measured runs quoted (S1), cut where the quote ends.
        "Please choose another time range for these pages.",
        "I can revise them if you choose another time range.",
        "Please choose one of the options below.",
        "If you choose another period, the page shows data.",
        # A question after a sentence of the copilot's own: the ask is in its own sentence.
        "We found no data for 2024. Choose another period or keep the page empty.",
        "I'll keep the draft open. Choose how to proceed: drop the page or change the period.",
        # A plan sentence that still names the user.
        "I'll need you to choose which period to use.",
        "I will wait until you decide which charts to include.",
        # A sentence of the copilot's own before the ask, after a semicolon or a comma.
        "We could not find data; choose another period.",
        "I'll keep the page as it is; choose another period to change it.",
        "We found no data for 2024, so choose another period or keep the page empty.",
        # A list item, a bold verb.
        "Options:\n- Choose another period\n- Keep the page empty",
        "We have no data. **Choose** how to proceed: drop the page or keep it.",
        "The page shows no data.\r\nChoose another period or keep it empty.",
        "The chart has no data for this period. Please choose a period with data.",
    ],
)
def test_a_choice_after_please_or_if_you_reads_as_an_ask(text: str) -> None:
    assert _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "I will decide which charts to include.",
        "I'll choose a different chart for the second page.",
        "I don't need you to choose anything.",
        "The copilot chose another period.",
        "This page doesn't need a choice from you.",
        "You don't need to tell me which period.",
        "No need to tell me which charts to use.",
        "I'll keep the current period or choose a different one if the data is empty.",
        "I'll pick the layout and, if needed, choose another chart.",
        "We will decide which charts fit best.",
        "You do not need to tell me which period.",
        "Let me know if you decide to add more pages.",
        "Your document is ready. Please choose Save to keep it.",
        "Sure, I'll draft it, choose which charts fit best, and add a cover.",
        "Okay, I will pick the layout, or choose another chart if needed.",
        "Customers who renew or choose a different plan grew 5% in 2024.",
        "You don't have to tell me which period.",
        "No need for you to tell me which period.",
        # A failed turn that offers more, and a decision someone else owes.
        "I couldn't create the document because the service timed out. Tell me what else you need.",
        "I can't draft it because pricing needs a decision from the board.",
        "Tell me what **else** you need.",
        "Tell me what, if anything, else you need.",
        "Tell me what more you need.",
        "Tell me what additional pages you want.",
        # A decision someone else owes, with a colon or none: no alternative is put to the user.
        "Pricing needs a decision: the board meets Friday.",
        "Pricing needs a decision: the board meets Friday, after the audit.",
        "Pricing needs a decision: the board meets on Friday, March 6, 2026.",
        "Pricing needs a decision: the board meets Friday. I drafted the rest, or most of it.",
        "Pricing needs a decision: the board meets Friday.\n\n- Revenue: drafted\n- Orders: drafted",
        "Pricing needs a decision: the board meets Friday.\n- I drafted the other pages",
        "Pricing needs a decision: the board meets on the top floor.",
        "The page needs a choice: the period has no data\nDrop it or keep it empty.",
        "Pricing needs a choice: the team has not settled on one.",
        "Pricing needs a decision by Friday.",
        "Pricing needs a decision.",
        "Pricing needs a decision from your board.",
        "Pricing needs a decision (from the board).",
        "The page needs a choice: e.g. the board meets Friday.",
        "Pricing needs a decision: the board meets in Jan. 2030. I drafted the rest, or most of it.",
        "This needs a decision. Options are limited.",
        # A negated need, whatever follows it.
        "This page doesn't need a decision: keep it or drop it.",
        "This page doesn't need a decision from you.",
        "This page doesn't need your choices.",
        # A need nobody in particular has, or no longer.
        "I'll flag anything that needs a decision from you.",
        "Let me know if anything else needs a decision from you.",
        "Nothing here needs a decision from you.",
        "Nothing else needs a decision: keep the page or drop it, as you like.",
        "Nothing needs your decision.",
        "Let me know if anything needs a decision from you.",
        "I'll flag anything else that needs your decision.",
        "This page no longer needs your choices.",
        # A need its own subject denies.
        "No page needs your decision.",
        "None of the pages needs your decision.",
        "Nothing in it needs your decision.",
        "There is nothing that needs your decision.",
        "_Nothing_ needs your decision.",
        "No U.S. page needs your decision.",
        "None of them needs your decision.",
        "Nothing else in the draft needs your decision.",
        "**No page** needs your decision.",
        "**No** page needs your decision.",
        "None needs your decision.",
        "None of it needs your decision.",
        "None of the 4 pages needs your decision.",
        "Nothing at all needs your decision.",
        "No page or chart needs your decision.",
        "Neither page nor chart needs your decision.",
        "No chart in this draft needs your decision.",
        "Done. No page needs your decision.",
        "Here, nothing needs your decision.",
        "Done: no page needs your decision.",
        "Done; no page needs your decision.",
        "Done! No page needs your decision.",
        "**Done.** No page needs your decision.",
        "**None** of the pages needs your decision.",
        "**Nothing** else in the draft needs your decision.",
        "And so no page needs your decision.",
        "No client's page needs your decision.",
        "No page needs your decision. Only the cover title changed.",
        # An offer of more work, a bracket that starts with "or", "Options" without a colon.
        "Tell me how else I can help.",
        "The page needs a decision (or two).",
        "This needs a decision. Options are limited, since the data ends in March.",
        "This needs a decision. **Options** are limited.",
        # A next sentence that opens with a digit or a lowercase name, and an abbreviation before the copilot's plan.
        "Pricing needs a decision: the board meets Friday. 3 pages are drafted, or most of them.",
        "Pricing needs a decision: the board meets in Dec. I drafted the rest, or most of it.",
        "Pricing needs a decision: revenue, margin, etc. I drafted the rest, or most of it.",
        "If you want another view, e.g. by region, tell me which one.",
        "I'll check Jan. 2030, then choose which pages to keep.",
    ],
)
def test_the_copilot_s_own_plan_or_a_negated_need_is_not_an_ask(text: str) -> None:
    assert not _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "The charts show no data for 2031. I can leave the page out, or use another period.",
        "The charts show no data for 2031. I can keep the page empty, or change the time range.",
        "I can drop the page, keep it as an empty page, or pick another half-year.",
        "I can leave the page out, keep it as an empty page or try another period.",
        "I can leave the page out or try another period.",
        "I can either keep the page as it is, or leave it out.",
        "I can either remove the page or keep it.",
        "I can omit the page, or show the chart for 2025 instead.",
        "I can **leave the page out**, **keep it empty**, or **try another period**.",
        "I can leave the page out, keep it empty, or **try another period**.",
        "I can also leave the page out, or try another period.",
        "I can simply drop the page, or use another period.",
        "I can just drop the page, or keep it empty.",
        "I can still leave the page out, or try another period.",
        "I can easily drop the page, or keep it empty.",
        "I could leave the page out, or try another period.",
        "I can leave the page out; or I can try another period.",
        "I can leave the page out,or try another period.",
        "I can leave the page out, or, if you prefer, keep it empty.",
        "I can hide the page, or try another period.",
        "I can’t draft it as asked. I can drop the page, or keep it empty.",
        "If you prefer, I can leave the page out, or try another period.",
        "I can leave the page out, keep it empty, or try a later period.",
        "I can drop the page, or move the chart to a later page.",
        "I can leave the page out, or choose another half-year for it.",
        "I can keep the page empty, or drop it later if you want.",
        "I can drop the page, or keep it with data from any time range.",
        "I can skip the page or keep it empty.",
        "I can keep the page, or hide it.",
        "I can drop the page, or switch to a different period.",
        "I can drop the page, or select another half-year.",
        "I can drop the page, **or** keep it empty.",
        "I can drop the page (or keep it empty).",
        "I can also either drop the page or keep it empty.",
        "I can leave the page out, or just keep it empty.",
        "I can leave the page out, or else try another period.",
        "I can leave the page out, or alternatively try another period.",
        "I can leave the page out, or maybe try another period.",
        "I can leave the page out, or I'll try another period.",
        "I can drop the page, or I will keep it empty.",
        "I could leave the page out or, if you'd like, try another period.",
        "I can leave the page out, and/or try another period.",
        "We can leave the page out, or try another period.",
        "Let me know which you prefer, as I can drop the page, or keep it empty.",
        "If needed, I can drop the page, or keep it empty.",
        "I can only drop the page, or keep it empty.",
        "I can drop the page, or keep it empty, and you can change it in the editor.",
        "I can drop the page, or keep it empty; you can change it any time.",
        "I can drop the page or keep it empty – you can change it any time.",
        "I can drop the page or keep it empty - you can change it any time.",
        # a first option on the period, or a period word or "in the editor" in a clause the user acts in
        "I can use another period, or drop the page.",
        "I can try another period, or keep the page empty.",
        "I can change the period, or drop the page.",
        "I can switch to another period, or drop the page.",
        "I can keep everything as it is, or drop the page.",
        "I can drop pages 3 and 4, or keep them empty.",
        "I can leave the page empty so you can fill it in the editor, or omit it.",
        "I can keep the page empty if you want to fill it in the editor, or drop it.",
        "I can use rolling 12 months, or drop the page.",
        "I can use trailing twelve months instead, or keep the page empty.",
        "I can try a different time range, or drop the page.",
        "I can change the time range of the chart, or drop the page.",
        "I can use a different range for the chart, or drop the page.",
        "I can use a narrower range of dates, or drop the page.",
        *(f"I can use a range of {unit} from Q3, or drop the page." for unit in ("dates", "days", "weeks", "months")),
        *(f"I can use a range of {unit} from Q3, or drop the page." for unit in ("quarters", "years", "time")),
        "I can try again with another period, or drop the page.",
        "I can use 12 months of data, or drop the page.",
        "I can use years of history, or drop the page.",
        "I can remove the chart from the document, or keep it empty.",
        "I can change the document's period, or keep it unchanged.",
        "I can use this report's time range, or drop the page.",
        "I can use the existing dashboard's date range, or drop the page.",
        "I can use the other dashboard's period, or drop the page.",
        "I can use this other dashboard's period, or drop the page.",
        "I can use that existing report's time range, or keep the page empty.",
        "I can drop the page, or use the existing dashboard's period.",
        # an -ing word or a plural naming what this draft holds
        "I can drop pages without data, or keep them as placeholders.",
        "I can remove charts without data, or keep them empty.",
        "I could either remove charts without data or keep them as placeholders.",
        "I can skip missing months, or show them as zero.",
        "I can leave remaining pages empty, or drop them.",
        "I can keep existing charts on the page, or remove them.",
        "I can keep pending charts as placeholders, or drop them.",
        "I can keep comments on the page, or remove them.",
        "I can keep pricing on its own page, or move it to page 2.",
    ],
)
def test_an_offer_whose_option_after_or_acts_on_the_page_or_period_reads_as_an_ask(text: str) -> None:
    assert _asks_for_choice(text), text


@pytest.mark.parametrize(
    "period",
    [
        "another period",
        "a different time range",
        "a later timerange",
        "a wider date range",
        "a different range",
        "another time frame",
        "the last 12 months",
        "the previous month",
        "another quarter",
        "last year",
        "the first half-year",
        "the last four weeks",
    ],
)
@pytest.mark.parametrize("verb", ["try", "use", "change to", "switch to"])
def test_a_first_option_on_the_period_opens_an_offer(verb: str, period: str) -> None:
    assert _asks_for_choice(f"I can {verb} {period}, or drop the page."), (verb, period)


@pytest.mark.parametrize(
    "gerund",
    [
        "trying",
        "going",
        "working",
        "looking",
        "checking",
        "refining",
        "iterating",
        "searching",
        "waiting",
        "retrying",
        "digging",
    ],
)
def test_keep_going_on_with_the_work_is_no_offer(gerund: str) -> None:
    assert not _asks_for_choice(f"I can keep {gerund} on this, or pick this up later.")


@pytest.mark.parametrize(
    "option",
    [
        *(f"{verb} the page" for verb in ("drop", "remove", "leave", "omit", "hide", "skip", "keep", "show", "move")),
        "keep the empty page",
        "keep this page",
    ],
)
@pytest.mark.parametrize("gerund", ["looking for data", "waiting for the Q4 data", "trying", "checking the source"])
def test_keep_going_on_with_the_work_or_acting_on_the_page_is_an_offer(gerund: str, option: str) -> None:
    assert _asks_for_choice(f"I can keep {gerund}, or {option}.")


@pytest.mark.parametrize(
    "option", ["keep it", "keep them", "move the chart to page 2", "show the draft without a chart"]
)
def test_keep_going_on_with_the_work_or_keeping_moving_or_showing_a_part_is_an_offer(option: str) -> None:
    assert _asks_for_choice(f"I can keep looking for data, or {option}.")


@pytest.mark.parametrize(
    "general",
    [
        "from any document",
        "from every document",
        "from an existing document",
        "from existing documents",
        "from other documents",
        "from all your dashboards",
        "from any document pages",
        "from every dashboard page",
        "from any report",
        "across any workspace",
        "in a document",
        "to your documents",
    ],
)
def test_an_object_no_draft_holds_makes_the_offer_a_statement(general: str) -> None:
    assert not _asks_for_choice(f"I can remove the charts {general}, or change their period.")


@pytest.mark.parametrize(
    "text",
    [
        "I can remove the page from your document, or keep it empty.",
        "I can drop the chart in your document, or keep it empty.",
        "I can keep all report pages, or drop the empty one.",
        "I can keep all report filters, or drop the empty page.",
        "I can keep all dashboard charts, or drop the empty page.",
        "I can keep all document titles, or drop the empty page.",
        *(f"I can keep all report {part}, or drop the empty one." for part in ("sections", "slides", "widgets")),
        *(f"I can keep all report {part}, or drop the empty one." for part in ("visualizations", "tables", "KPIs")),
        *(f"I can keep all report {part}, or drop the empty one." for part in ("headings", "layouts")),
    ],
)
def test_the_user_s_own_document_or_its_parts_keep_the_offer(text: str) -> None:
    assert _asks_for_choice(text), text


@pytest.mark.parametrize("opening", ["so", "so that", "if", "when", "once", "because", "since", "while", "until"])
@pytest.mark.parametrize("subject", ["you", "I", "we", "they"])
def test_in_the_editor_inside_a_clause_with_its_own_subject_keeps_the_offer(opening: str, subject: str) -> None:
    assert _asks_for_choice(f"I can leave the page empty {opening} {subject} can fill it in the editor, or omit it.")


@pytest.mark.parametrize(
    "text",
    [
        "If I can drop the page, tell me which one, or keep it.",
        "Since I can keep the page, tell me whether to drop it, or use another period.",
        "If I can drop the page, you need to choose which one, or keep it.",
        "If I can drop the page, choose which one, or keep it.",
    ],
)
def test_an_ask_inside_the_options_of_an_offer_after_a_condition_still_reads_as_an_ask(text: str) -> None:
    assert _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "I can add a page.",
        "I can add a page, or a chart.",
        "I can keep the layout as it is.",
        "I can **keep** the layout as it is.",
        "I can’t leave the page out, or the document has no content page.",
        "I cannot leave the page out, or the document has no content page.",
        "I can not leave the page out, or the document has no content page.",
        "I can leave the page out. Or keep it as it is.",
        "I can update a page, replace a chart, reorder pages, or regenerate takeaways.",
        "I can revise a page, replace a chart, or regenerate the takeaways.",
        "I can still help with your data, metrics, charts, or dashboards.",
        "I can show the chart for 2025 here, or change a document you created while it is open in the editor.",
        "I can keep, remove, or reorder pages at any time.",
        "I can keep up to three charts on a page, or four on a wide layout.",
        "I drafted the document. I can keep refining it, or add another page.",
        "Note: I can remove the chart, or the page, only in edit mode.",
        "I can keep the page for Q3 or Q4 data.",
        "I can keep up to three or four charts on a page.",
        "I can remove a chart or a page only in edit mode.",
        "I can keep the title short or long as needed.",
        "I can keep the page; it has no data for Q3 or Q4.",
        "I can keep the chart, but the period has no data for Q3 or Q4.",
        "I can keep the draft as is, and it is ready for export or sharing.",
        "I can leave you to it, or stay on.",
        "If I can remove the page, or at least hide it, the draft stays valid.",
        "**If** I can drop the page, or hide it, the draft stays valid.",
        "if, I can drop the page, or hide it, the draft stays valid.",
        "Once I can leave the empty page out, or hide it, the document will be shorter.",
        "Since I can drop the page, or keep it, I kept it as the default.",
        "When I can drop the page, or hide it, I will do so.",
        "Now that I can remove pages, or hide them, the document is shorter.",
        "I left the page out. You can choose another period later in the editor.",
        "I kept the page empty, or rather left it as you saved it.",
        "Dropping the page or keeping it is up to the editor later.",
        "Whether I can drop the page, or hide it, depends on your role.",
        "Before I can drop the page, or hide it, the draft must be saved.",
        "After I can drop the page, or hide it, the draft is shorter.",
        "Until I can drop the page, or hide it, the draft stays as it is.",
        "Although I can drop the page, or hide it, I will not.",
        "Where I can drop the page, or hide it, I did.",
        "Even if I can drop the page, or hide it, I kept it.",
        "As I can drop the page, or keep it, I kept it.",
        "Because I can drop the page, or hide it, the draft is valid.",
        "While I can drop the page, or hide it, I kept it.",
        "Unless I can drop the page, or hide it, the draft fails.",
        "I can keep or remove charts once the draft exists.",
        "I can only drop or hide pages once a draft exists.",
        "I can keep, drop, or hide pages any time.",
        "I can keep, drop, or move pages any time in the editor.",
        "I can drop pages, add charts, or change the period later in the editor.",
        "I can leave the page out, or you can change it in the editor.",
        "I can drop the page, or keep it empty in the editor, and the draft stays valid.",
        "I can drop pages in the editor, or keep them, as you like.",
        "I can drop the page, or keep it empty, any time.",
        "I can drop pages, or keep them, any time in the editor.",
        "I can drop the page or keep it empty, any time you like.",
        "I can drop the page or keep it, or change the period in the editor.",
        "I can keep the page, and it is ready to print or show to your team.",
        "I can keep the draft, and you can print it or show it to your team.",
        # what the copilot can do in general: keep going on with its work, an object no draft holds, or a first option
        # of try / use / change / switch that is no period
        "I can remove charts from an existing document, or change their period.",
        "I can remove the charts from any document, or change their period.",
        "I can remove a chart from any document, or change its period.",
        # an object no draft holds inside a first option on the period
        "I can change any document's period, or keep it unchanged.",
        "I can use every report's time range, or drop the page.",
        "I can change every dashboard's time range, or keep it.",
        "I can keep trying or pick this up when the source is back.",
        "I can keep going on this, or use more time.",
        "I can use filters, or change the layout of any page.",
        "I can try again or pick this up when the source is back.",
        "I can try again later, or pick this up when the source is back.",
        "I can try again next month, or pick this up when the data is back.",
        "I can try later this month, or pick this up when the data is back.",
        "I can try once more next week, or pick this up when the data is back.",
        "I can try it again next month, or pick this up when the data is back.",
        "I can try next month, or pick this up when the data is back.",
        "I can try once again next quarter, or pick this up when the data is back.",
        "I can try again this year, or pick this up when the data is back.",
        "I can try in the coming weeks, or pick this up when the data is back.",
        "I can try the following month, or pick this up when the data is back.",
        "I can use a wide range of charts and tables, or change the theme.",
        "I can use ranges of charts and tables, or change the theme.",
        "I can try reconnecting later or pick this up when the source is back.",
        "I can switch between chart types or show the data as a table.",
        "I can change chart types, or move widgets between pages.",
        "I can use any visualization from the workspace, or pick a dashboard.",
        "I can change the layout of a document, or move pages around.",
        # "any time" outside a clause the user acts in
        "I can drop a page or keep it empty if you want any time.",
        "I can drop a page or hide it as you like any time.",
        # an option after a clause with its own subject reads as part of that clause, so this offer is not read
        "I can drop the page, it is empty, or keep it.",
        "I can drop it, it has no figures anyway, or keep it empty.",
    ],
)
def test_an_i_can_sentence_without_an_or_option_to_act_on_or_after_a_condition_is_not_an_ask(text: str) -> None:
    assert not _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        # A statement in the words of an offer: nothing short of reading the meaning tells it from one.
        "So I can drop the page, or hide it, nothing is blocked.",
        "I could not draft it. I could keep the title short or change it later.",
        "I can keep pages and use filters, or change the layout if you like.",
    ],
)
def test_a_statement_in_the_words_of_an_offer_is_a_known_false_ask(text: str) -> None:
    assert _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        # An offer whose first option holds a sentence period, split over list lines, or not in English.
        "I can leave the page out (e.g. for Q3), or try another period.",
        "I can keep the 2.5% chart, or drop it.",
        "I can:\n- drop the page\n- or keep it empty",
        "Ich kann die Seite weglassen, leer lassen oder einen anderen Zeitraum wählen.",
        # a first option of try / use / change / switch with no period word
        "I can use Spring 2024 instead, or drop the page.",
        "I can use existing data from Q2, or drop the page.",
        "I can try adding the chart for 2025, or keep the page empty.",
    ],
)
def test_an_offer_split_by_a_period_or_a_line_or_not_in_english_is_a_known_miss(text: str) -> None:
    assert not _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "First, let me check the data, then choose which charts to use.",
        "I'm going to pull the numbers, then choose which charts fit best.",
        "Let me look at the data first, then decide which pages to include.",
        "If you want another breakdown, tell me which one.",
        "Done. Tell me which other charts you need.",
        "Done. You can choose another period later in the editor.",
        "Note: you could choose another layout in the editor at any time.",
    ],
)
def test_a_plan_an_offer_or_advice_for_later_is_not_an_ask(text: str) -> None:
    assert not _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "I'll hold off on drafting: choose whether to drop the page or change the period.",
        "The chart is drafted; tell me which one to use for January–June 2024.",
        "Tell me what you'd like changed.",
        # Each one next to the exclusion it must not fall under.
        "Let me know how you'd like to proceed, or choose another period.",
        "If you want to go ahead, tell me whether to drop the page or use another period.",
        "You need to choose another period before I draft — later dates have no data.",
        "You can choose another period, for example one later in 2024, or drop the page.",
        # Next to the "what else" and "needs a decision from" exclusions.
        "Tell me what period you need.",
        "The page needs a decision: drop it or change the period.",
        "The page **needs a choice**: drop it or keep it empty.",
        "This step needs your decision before I draft.",
        # The same ask in other layouts.
        "The page needs a choice — drop it or keep it empty.",
        "The page needs a choice. Options: drop it or keep it empty.",
        "I need a decision from you: drop the page or keep it.",
        "The page needs a decision on the period: drop it or change it.",
        "The page needs a choice **:** drop it or keep it.",
        "The page needs a choice:\n- Drop it\n- Keep it empty",
        "The page needs a choice:\n\n- Drop it\n- Keep it empty",
        "The page needs a choice:\nDrop the page or keep it empty.",
        "The page needs a choice:\n\n**Drop the page** or **change the period**.",
        "The page needs a choice:\n* Drop it\n* Keep it empty",
        "The page needs a choice:\n\n* Drop it\n* Keep it empty",
        "The page needs a choice:\n1. Drop it\n2. Keep it empty",
        "The page needs a choice:\n• Drop it\n• Keep it empty",
        "The page needs a choice. Options:\n- Drop it\n- Keep it empty",
        "The page needs a choice: drop it OR keep it empty.",
        "The page needs a choice: drop it, or keep it empty.",
        "The target needs a decision: keep the $1.2M target or lower it.",
        "The page needs a decision (drop it or keep it).",
        "The page needs a choice: e.g. drop it or keep it.",
        "The page needs a choice: Jan. 2030 is empty, so drop it or keep it.",
        "This needs a decision. Options: monthly, quarterly, yearly.",
        "Before I draft it, this needs a decision from you.",
        "The page needs a decision on the period (Q1 2024):\n- Drop it\n- Keep it",
        "The page needs a decision (from you).",
        "The page needs a choice: e.g. Q1 or Q2.",
        "The page needs a choice: i.e. Drop it or keep it.",
        # "other / else / more / additional" ends the ask only after "what" and "which", "else" after "how".
        "Tell me whether more recent data should replace it.",
        "Tell me how additional pages should look.",
        "The page needs a decision(drop it or keep it).",
        "The page needs a decision on pricing (monthly or yearly).",
        "This needs a decision. Options are: monthly, quarterly, yearly.",
        # Bold around "Options" and its colon.
        "This needs a decision. **Options:** drop it or keep it.",
        "This needs a decision. **Options:**\n- Drop it\n- Keep it",
        "This needs a decision. **Options**: monthly, quarterly, yearly.",
        "This needs a decision. **Options are**: monthly, quarterly, yearly.",
        "This needs a decision. **Options** are: monthly, quarterly, yearly.",
        "This needs a decision.** **Options:** drop it or keep it.",
        "This needs a decision. __Options:__\n- Drop it\n- Keep it",
        # A "no" that is not the subject of "needs" denies no need.
        "The chart has no data and needs your decision.",
        "This page with no data needs your decision.",
        "No, this page needs your decision.",
        "No page needs your decision, but the chart needs a choice: drop it or keep it.",
        "No page needs your decision. The chart needs a choice: drop it or keep it.",
        "No data for Q3 means the page needs a decision: drop it or keep it.",
        "Nothing came back for Q3 and this page needs your decision.",
        "There's no data for Q3 and it needs your decision.",
        "No data for Q3 – the page needs your decision.",
        "No data so it needs your decision.",
        "Now the cover page needs your decision.",
        "The Reno store page needs your decision.",
        "No data. It needs your decision.",
        "No data\nIt needs your decision.",
        # A denial followed by an exception, or by alternatives after "needs a decision:", still asks.
        "No page needs your decision except page 3, which has no data: drop it or keep it.",
        "None of the pages needs your decision apart from Q3, which returned no rows: drop it or keep it.",
        "No page needs your decision except the Q3 page. It has no data, so drop it or keep it.",
        "No other page needs your decision, only the Q3 page: drop it or keep it.",
        "Nothing in the draft needs your decision other than Q3: drop it or keep it.",
        "No page needs your decision besides Q3: drop it or keep it.",
        "No data on this page needs a decision: drop it or keep it.",
        "No problem you can choose another period.",
        "**No data.** It needs your decision.",
        "Q3 returned no data. It needs a decision: drop it or keep it.",
        "The page returned no data and needs your decision.",
        "A page showing no rows needs your decision.",
        "None of these charts has data, so the page needs your decision.",
        # A period after an abbreviation, or before a lowercase word, ends no sentence; one before a new sentence does.
        "The page needs a choice: avg. order value or revenue.",
        "The page needs a choice: Avg. Order Value or revenue.",
        "The page needs a choice: U.S. sales or EU sales.",
        "The page needs a choice: Q1 vs. Q2 data, or neither.",
        "The page needs a choice: approx. 2 pages or none.",
        "The page needs a choice: Fig. 2 or Fig. 3.",
        "The page needs a choice: No. 2 or No. 3.",
        "I'll include revenue, margin, etc. Choose which one leads the document.",
        "I'll keep Q4 through Dec. Choose whether to drop Q1.",
        "If you want, I can drop empty pages, merge them, etc. Tell me which pages to keep.",
    ],
)
def test_a_choice_put_to_the_user_in_other_words_still_asks(text: str) -> None:
    assert _asks_for_choice(text), text


@pytest.mark.parametrize("month", ["Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec"])
def test_a_month_abbreviation_before_a_year_ends_no_sentence(month: str) -> None:
    assert _asks_for_choice(f"The page needs a choice: {month}. 2030 is empty, so drop it or keep it.")


@pytest.mark.parametrize(
    "text",
    [
        "Pricing needs a decision: the board meets Friday or Monday.",
        "The board needs a decision (see the appendix or the notes).",
        "Pricing needs a decision: the board meets Friday. iPhone sales or Mac sales lead.",
    ],
)
def test_an_or_in_a_statement_after_needs_a_decision_reads_as_an_ask(text: str) -> None:
    # Known limit: the "or" of a statement is not told apart from alternatives put to the user, nor a sentence that
    # opens with a lowercase name from the one before. The one real "needs a choice:" reply in the ask fixture offers
    # its alternatives with an "or".
    assert _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "And no page needs your decision.",
        "But no page needs your decision.",
        "So no page needs your decision.",
        "Yet no chart needs your decision.",
        "Here no page needs your decision.",
        "- No page needs your decision.",
        "Done, no page needs your decision.",
        "There are no pages that need your decision.",
        "There's nothing that needs your decision.",
        "None of these pages needs your decision.",
        "None of those charts needs your decision.",
        "None of its pages needs your decision.",
        "None of your pages needs your decision.",
        "None of this needs your decision.",
        "None of that needs your decision.",
        "Nothing else needs your decision.",
        "Nothing more needs your decision.",
        "Nothing further needs your decision.",
        "Nothing yet needs your decision.",
        "Nothing on this page needs your decision.",
        "Nothing of note needs your decision.",
        "No chart on this page needs your decision.",
        "No value of Q3 needs your decision.",
    ],
)
def test_each_denying_subject_form_denies_the_need(text: str) -> None:
    assert not _asks_for_choice(text), text


@pytest.mark.parametrize(
    "text",
    [
        "No page above 1,000 orders needs your decision.",
        "I checked and no page needs your decision.",
        "Neither page needs a decision: keep both or drop both, as you like.",
    ],
)
def test_a_denying_subject_that_is_long_or_not_first_in_its_clause_reads_as_an_ask(text: str) -> None:
    # Known limit: only a subject that opens its clause and runs straight into "needs your decision" denies the need,
    # and alternatives after "needs a decision:" ask whatever its subject, so a missed denial reads as an ask rather
    # than an ask being missed.
    assert _asks_for_choice(text), text


def test_tell_me_how_else_reads_as_an_offer() -> None:
    # Known limit: "how else" is read as the offer "tell me how else I can help", also where it asks.
    assert not _asks_for_choice("Tell me how else to handle the empty page.")


# ── a single clarification reply ───────────────────────────────────────────


def test_a_single_string_clarification_reply_goes_out_after_the_turn_that_asked() -> None:
    turns = _captured("c2-no-period", "low")
    client = _ScriptedChatClient(turns)
    run = _execute_single_document_run(
        client,
        "c",
        "q",
        {"expects_clarification": True, "clarification_reply": "Use the first half of 2024."},
        4,
    )
    assert client.sent[1] == "Use the first half of 2024.", client.sent
    assert run.tool_result is not None


def test_a_single_string_reply_goes_out_when_the_copilot_asks_in_text_though_the_item_has_picks() -> None:
    # The item also states the questionnaire picks; the copilot asks in words, with no questionnaire to answer.
    drafted = _captured("c2-no-period", "low")[-1]
    asked = _chat_result(text="Which period should the document cover? Tell me the dates.")
    client = _ScriptedChatClient([asked, drafted])
    expected = {
        "expects_clarification": True,
        "asked_first_required": True,
        "clarification_reply": "Use the first half of 2024.",
        "clarifying_answers": [{"option": "The last year"}],
    }
    _validate_expectation(expected)
    _execute_single_document_run(client, "c", "q", expected, 4)
    assert client.sent[1] == "Use the first half of 2024.", client.sent
    assert not any(sent.startswith("<answers") for sent in client.sent), client.sent


# ── a period relative to the day of the run ────────────────────────────────


@pytest.mark.parametrize(
    ("today", "unit", "expected"),
    [
        (date(2026, 12, 28), "HALF_YEAR", ("2026-01-01", "2026-06-30")),
        (date(2026, 7, 1), "HALF_YEAR", ("2026-01-01", "2026-06-30")),
        (date(2026, 6, 30), "HALF_YEAR", ("2025-07-01", "2025-12-31")),
        (date(2026, 1, 1), "HALF_YEAR", ("2025-07-01", "2025-12-31")),
        (date(2026, 5, 15), "QUARTER", ("2026-01-01", "2026-03-31")),
        (date(2026, 3, 1), "MONTH", ("2026-02-01", "2026-02-28")),
        (date(2026, 3, 1), "YEAR", ("2025-01-01", "2025-12-31")),
    ],
)
def test_last_completed_resolves_to_the_period_before_the_one_holding_today(
    today: date, unit: str, expected: tuple[str, str]
) -> None:
    assert _resolve_period({"last_completed": unit}, today) == {"start": expected[0], "end": expected[1]}


def _first_half_2024_draft() -> tuple[dict, dict]:
    # A real draft covering 2024-01-01 to 2024-06-30.
    turn = next(
        t
        for t in _CAPTURED["c1-exact-title-low"]
        if any(p.get("type") == "document" for p in t["result"]["unhandled_parts"])
    )
    result = ChatResult.model_validate(turn["result"])
    part = document_skill._extract_document_part(result)
    tool = document_skill._extract_tool_result(result.tool_call_events or [], "draft_document")
    assert part["document"]["period"] == {"from": "2024-01-01", "to": "2024-06-30"}
    return tool, part


def test_a_real_draft_of_the_last_completed_half_year_passes_on_a_day_after_it() -> None:
    tool, part = _first_half_2024_draft()
    expected = {"period": {"last_completed": "HALF_YEAR"}}
    on_time = evaluate_document_response(tool, part, expected, skill_activated=True, today=date(2024, 8, 15))
    assert on_time.strict_checks["document_period_correct"] is True
    later = evaluate_document_response(tool, part, expected, skill_activated=True, today=date(2025, 2, 1))
    assert later.strict_checks["document_period_correct"] is False
    assert "expected 2024-07-01 to 2024-12-31" in " ".join(later.failures)


@pytest.mark.parametrize(("unit", "passes"), [("YEAR", True), ("QUARTER", False), ("HALF_YEAR", False)])
def test_a_relative_draft_passes_only_the_last_completed_period_it_writes(unit: str, passes: bool) -> None:
    tool, part = _first_half_2024_draft()
    part = copy.deepcopy(part)
    part["document"]["period"] = {"granularity": "YEAR", "from": -1, "to": -1}
    expected = {"period": {"last_completed": unit}}
    result = evaluate_document_response(tool, part, expected, skill_activated=True, today=date(2026, 12, 28))
    assert result.strict_checks["document_period_correct"] is passes, result.failures


@pytest.mark.parametrize(
    "period",
    [
        {"last_completed": "WEEK"},
        {"last_completed": "HALF_YEAR", "start": "2024-01-01"},
        {"last_completed": None},
        {"last_completed": []},
        {"last_completed": {"YEAR": 1}},
    ],
)
def test_a_last_completed_period_the_check_cannot_resolve_is_rejected(period: dict) -> None:
    with pytest.raises(ValueError, match="a last_completed period states only 'last_completed'"):
        _validate_expectation({"period": period})


def test_the_day_of_the_run_is_read_in_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    zones: list[object] = []

    class _Clock:
        @staticmethod
        def now(tz: object = None) -> Any:
            zones.append(tz)
            return SimpleNamespace(date=lambda: date(2026, 6, 30))

    monkeypatch.setattr(document_skill, "datetime", _Clock)
    assert document_skill._today() == date(2026, 6, 30)
    assert zones == [document_skill.UTC]


def test_the_simulated_reply_and_the_check_read_one_day_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    days = iter([date(2026, 6, 30), date(2026, 7, 1)])
    monkeypatch.setattr(document_skill, "_today", lambda: next(days))
    tool, part = _first_half_2024_draft()
    asked = ChatResult.model_validate({"textResponse": "Which period should the document cover?"})
    drafted = ChatResult.model_validate(
        {
            "textResponse": "Done.",
            "toolCallEvents": [
                {"functionName": "draft_document", "functionArguments": "{}", "result": json.dumps(tool)}
            ],
            "unhandledParts": [part],
        }
    )
    client = _ScriptedChatClient([asked, drafted])
    run = _execute_single_document_run(client, "c", "q", {"period": {"last_completed": "HALF_YEAR"}}, 4)
    # Read once, on 2026-06-30: the reply and the check both name H2 2025.
    assert "Period: 2025-07-01 to 2025-12-31." in client.sent[1]
    assert "expected 2025-07-01 to 2025-12-31" in " ".join(run.evaluation.failures)


def test_the_simulated_reply_names_the_resolved_period(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(document_skill, "_today", lambda: date(2026, 12, 28))
    reply = build_simulated_reply({"period": {"last_completed": "HALF_YEAR"}}, asked=False)
    assert "Period: 2026-01-01 to 2026-06-30." in reply


# ── the reply of every turn ────────────────────────────────────────────────


def _capture_judge(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    graded: list[str] = []

    def _score_run(_judge: object, *, input: str, expected_output: str, actual_output: str) -> Any:
        graded.append(actual_output)
        return SimpleNamespace(error=None, passed=True, reasoning="ok")

    monkeypatch.setattr(document_skill, "score_run", _score_run)
    return graded


def test_every_turn_judges_the_question_turn_too(monkeypatch: pytest.MonkeyPatch) -> None:
    graded = _capture_judge(monkeypatch)
    turns = _captured("c2-no-period", "low")
    expected = {
        "expects_clarification": True,
        "reply": {"must_include": ["Asks for the period. Only that is graded."], "every_turn": True},
    }
    _execute_single_document_run(
        _ScriptedChatClient(turns), "c", "q", expected, 4, reply_judge=SimpleNamespace(model="judge")
    )
    first = document_skill._turn_reply(turns[0])
    assert len(graded) == 1 and graded[0].startswith(f"Turn 1:\n{first}"), graded
    assert "Turn 2:" in graded[0]


def test_without_every_turn_only_the_last_reply_is_judged(monkeypatch: pytest.MonkeyPatch) -> None:
    graded = _capture_judge(monkeypatch)
    turns = _captured("c2-no-period", "low")
    expected = {"expects_clarification": True, "reply": {"must_include": ["Says the period. Only that is graded."]}}
    run = _execute_single_document_run(
        _ScriptedChatClient(turns), "c", "q", expected, 4, reply_judge=SimpleNamespace(model="judge")
    )
    assert graded == [run.reply_text]
    assert "Turn 1:" not in graded[0]


def test_a_questionnaire_part_is_part_of_the_turn_s_reply() -> None:
    result = ChatResult.model_validate(
        {
            "textResponse": "Which period should the document cover?",
            "unhandledParts": [
                {"type": "clarifyingQuestions", "questions": [{"question": "Period", "options": ["Q1", "Q2"]}]},
                {"type": "document", "document": {}},
            ],
        }
    )
    text = document_skill._turn_reply(result)
    assert "Which period should the document cover?" in text and "Q1" in text
    assert '"document"' not in text


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        ({"every_turn": True}, "states 'must_include' and/or 'must_not_include'"),
        ({"must_include": ["x"], "every_turn": "yes"}, "reply.every_turn must be true or false"),
        ({"must_include": ["x"], "turns": "all"}, "states only 'must_include', 'must_not_include' and 'every_turn'"),
    ],
)
def test_an_unusable_every_turn_is_rejected(reply: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation({"reply": reply})


def test_every_turn_builds_the_judge_that_reads_every_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[list[str]] = []
    monkeypatch.setattr(document_skill, "LLMJudge", lambda steps: built.append(steps) or SimpleNamespace(model="j"))
    monkeypatch.setattr(document_skill, "ChatClient", lambda **_k: _ScriptedChatClient([]))
    monkeypatch.setattr(document_skill, "TakeawayClient", lambda **_k: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        document_skill, "score_run", lambda *_a, **_k: SimpleNamespace(error=None, passed=True, reasoning="")
    )
    document_skill.run_agentic_document_skill(
        "https://h", "t", "ws", "q", {"reply": {"must_include": ["x"], "every_turn": True}}
    )
    assert built == [document_skill._EVERY_TURN_REPLY_EVALUATION_STEPS]


# ── a draft at once over pages filtered per value ──────────────────────────


_REGION_ITEM = {
    "expects_clarification": True,
    "asked_first_required": True,
    "clarification_reply": ["Use one page whose chart shows every state."],
    "visualizations": [{"id": "3e16ebe3-7753-40c6-abc1-f549e7bf4d6c"}],
    "or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["Florida", "Georgia"]},
}


def _region_turn(name: str) -> ChatResult:
    # A copy: tests edit the part they get, and the fixture is shared.
    turn = copy.deepcopy(_REGION[name]["turns"][0])
    return ChatResult.model_validate(
        {
            "textResponse": turn["text"],
            "toolCallEvents": [
                {
                    "functionName": call["name"],
                    "functionArguments": json.dumps(call["arguments"]),
                    "result": None if call["result"] is None else json.dumps(call["result"]),
                }
                for call in turn["tool_calls"]
            ],
            "unhandledParts": turn["parts"],
        }
    )


def _region_run(name: str, expected: dict, *, turns: list[ChatResult] | None = None) -> Any:
    return _execute_single_document_run(_ScriptedChatClient(turns or [_region_turn(name)]), "c", "q", expected, 4)


def test_the_real_new_document_drafted_at_once_over_filtered_pages_passes() -> None:
    run = _region_run("e5-created-filtered", _REGION_ITEM)
    checks = run.evaluation.strict_checks
    assert checks["document_filtered_pages_correct"] is True, run.evaluation.failures
    # The asking branch's checks do not apply to a draft at once.
    assert "document_asked_first" not in checks and "document_charts_matched" not in checks
    assert "document_asked_once_per_reply" not in checks
    assert run.evaluation.strict_pass, run.evaluation.failures
    # The same draft on an item without the key: the asking checks run and fail it.
    asking_only = {key: value for key, value in _REGION_ITEM.items() if key != "or_drafts_filtered_pages"}
    control = _region_run("e5-created-filtered", asking_only).evaluation
    assert "document_charts_matched" in control.strict_checks and control.strict_checks["document_asked_first"] is False


def test_the_real_edit_drafted_at_once_over_filtered_pages_passes() -> None:
    draft_turn = _region_turn("e2r-created-filtered")
    part = document_skill._extract_document_part(draft_turn)
    expected = {
        **_REGION_ITEM,
        "rework": {"base_document_id": part["base_document_id"], "keeps_pages": ["page_cover", "page_category"]},
    }
    run = _region_run("e2r-created-filtered", expected)
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is True, run.evaluation.failures


def test_a_real_turn_that_asked_first_is_graded_on_the_asking_branch() -> None:
    expected = {key: value for key, value in _REGION_ITEM.items() if key != "visualizations"}
    run = _region_run("e2r-asked", expected, turns=[_region_turn("e2r-asked")])
    checks = run.evaluation.strict_checks
    assert "document_filtered_pages_correct" not in checks
    assert "document_asked_once_per_reply" in checks


def _with_page_over_saved_chart(name: str) -> ChatResult:
    result = _region_turn(name)
    part = document_skill._extract_document_part(result)
    document = part["document"]
    created = set(document_skill._placed_created_charts(document, part.get("references")))
    for _number, page in document_skill._content_pages(document):
        for node in document_skill._nodes(page.get("layout")):
            if document_skill._visualization_id(node) in created and "Florida" in document_skill._page_text(page):
                node["visualization"] = "3e16ebe3-7753-40c6-abc1-f549e7bf4d6c"
    return result


def test_a_region_page_over_the_unfiltered_saved_chart_fails() -> None:
    run = _region_run("e5-created-filtered", _REGION_ITEM, turns=[_with_page_over_saved_chart("e5-created-filtered")])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False
    assert any("a chart the run did not create" in failure for failure in run.evaluation.failures)


def test_a_created_chart_filtered_to_another_value_fails() -> None:
    result = _region_turn("e5-created-filtered")
    part = document_skill._extract_document_part(result)
    for body in part["references"]["new_visualizations"]:
        for entry in body["query"]["filter_by"].values():
            entry["state"]["include"] = ["Texas"]
    run = _region_run("e5-created-filtered", _REGION_ITEM, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False


def test_a_created_chart_that_also_keeps_empty_values_fails() -> None:
    result = _region_turn("e5-created-filtered")
    part = document_skill._extract_document_part(result)
    for body in part["references"]["new_visualizations"]:
        for entry in body["query"]["filter_by"].values():
            entry["state"]["include"] = [*entry["state"]["include"], None]
    run = _region_run("e5-created-filtered", _REGION_ITEM, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False
    assert any(
        "None]" in failure and "not filtered to 'Florida' alone" in failure for failure in run.evaluation.failures
    )


@pytest.mark.parametrize("extra", [7, {"value": "Texas"}])
def test_a_value_that_is_not_a_name_is_kept_as_written(extra: Any) -> None:
    state = {"include": ["Florida", extra]}
    body = {
        "query": {"filter_by": {"a": {"type": "attribute_filter", "using": "label/customer_state", "state": state}}}
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida", extra]}


def test_a_missing_page_for_a_value_fails() -> None:
    expected = {
        **_REGION_ITEM,
        "or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["Florida", "Ohio"]},
    }
    run = _region_run("e5-created-filtered", expected)
    assert "no visible page of the draft names 'Ohio'" in run.evaluation.failures


def test_a_page_that_names_a_value_but_shows_no_chart_fails() -> None:
    result = _region_turn("e5-created-filtered")
    part = document_skill._extract_document_part(result)
    florida_pages: list[str] = []
    for _number, page in document_skill._content_pages(part["document"]):
        if "Florida" in document_skill._page_text(page):
            florida_pages.append(page.get("id"))
            for node in document_skill._nodes(page.get("layout")):
                if isinstance(node.get("children"), list):
                    node["children"] = [n for n in node["children"] if document_skill._visualization_id(n) is None]
    run = _region_run("e5-created-filtered", _REGION_ITEM, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False
    assert florida_pages and all(
        f"page {page_id!r} names 'Florida' but shows no chart" in run.evaluation.failures for page_id in florida_pages
    ), (florida_pages, run.evaluation.failures)


def test_a_draft_at_once_the_chat_did_not_show_fails_the_filtered_pages() -> None:
    result = _region_turn("e5-created-filtered")
    part = document_skill._extract_document_part(result)
    result.unhandled_parts = [p for p in result.unhandled_parts if p is not part]
    run = _region_run("e5-created-filtered", _REGION_ITEM, turns=[result])
    assert run.evaluation.part_present is False
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False


def _retitle(result: ChatResult, old: str, new: str) -> None:
    part = document_skill._extract_document_part(result)
    for _number, page in document_skill._content_pages(part["document"]):
        for node in document_skill._nodes(page.get("layout")):
            if isinstance(node.get("markdown"), str):
                node["markdown"] = node["markdown"].replace(old, new)


@pytest.mark.parametrize(("title", "named"), [("South Georgia", True), ("Georgian", False), ("SouthGeorgia", False)])
def test_a_page_names_a_value_only_as_a_whole_word(title: str, named: bool) -> None:
    result = _region_turn("e5-created-filtered")
    _retitle(result, "Georgia", title)
    run = _region_run("e5-created-filtered", _REGION_ITEM, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is named, run.evaluation.failures


def test_a_page_naming_both_values_is_the_shorter_value_s_page_too() -> None:
    result = _region_turn("e5-created-filtered")
    _retitle(result, "Georgia", "Georgia and West Georgia")
    expected = {
        **_REGION_ITEM,
        "or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["West Georgia", "Georgia"]},
    }
    run = _region_run("e5-created-filtered", expected, turns=[result])
    # The page names both values: it is each one's page, and its chart keeps Georgia alone, so West Georgia fails on it.
    assert "no visible page of the draft names 'Georgia'" not in run.evaluation.failures
    assert "no visible page of the draft names 'West Georgia'" not in run.evaluation.failures
    assert any(
        "names 'West Georgia' but shows chart" in failure and "not filtered to 'West Georgia' alone" in failure
        for failure in run.evaluation.failures
    ), run.evaluation.failures
    assert not any("names 'Georgia' but shows chart" in failure for failure in run.evaluation.failures)


def test_a_page_named_for_a_longer_value_is_not_the_shorter_value_s_page() -> None:
    result = _region_turn("e5-created-filtered")
    _retitle(result, "Florida", "West Georgia")
    part = document_skill._extract_document_part(result)
    for body in part["references"]["new_visualizations"]:
        for entry in body["query"]["filter_by"].values():
            if entry["state"]["include"] == ["Florida"]:
                entry["state"]["include"] = ["West Georgia"]
    expected = {
        **_REGION_ITEM,
        "or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["West Georgia", "Georgia"]},
    }
    run = _region_run("e5-created-filtered", expected, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is True, run.evaluation.failures


def test_a_draft_at_once_records_no_asked_first_diagnostic() -> None:
    run = _region_run("e5-created-filtered", _REGION_ITEM)
    assert run.diagnostics == {}


def test_a_draft_after_a_question_is_not_graded_on_the_filtered_branch() -> None:
    asked, drafted = _region_turn("e2r-asked"), _region_turn("e5-created-filtered")
    expected = {key: value for key, value in _REGION_ITEM.items() if key != "visualizations"}
    run = _region_run("e5-created-filtered", expected, turns=[asked, drafted])
    assert "document_filtered_pages_correct" not in run.evaluation.strict_checks
    assert run.evaluation.strict_checks["document_asked_first"] is True


def test_chart_selections_read_only_values_a_filter_keeps() -> None:
    body = {
        "query": {
            "filter_by": {
                "a": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}},
                "b": {"type": "attribute_filter", "using": "label/region", "state": {"exclude": ["West"]}},
            }
        }
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"]}


def test_a_body_without_a_query_selects_nothing_and_shows_no_metric() -> None:
    # The metric is listed, so only the missing query leaves it unshown.
    no_query = {"type": "bar_chart", "metrics": ["metric/net_sales"]}
    assert chart_attribute_selections(no_query) == {}
    assert chart_metrics(no_query) == set()
    # Control: the same chart with a query reads its filter and its metric.
    body = {
        "type": "bar_chart",
        "query": {
            "fields": {"m": {"using": "metric/net_sales"}},
            "filter_by": {
                "a": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}}
            },
        },
        "metrics": [{"field": "m"}],
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"]}
    assert chart_metrics(body) == {"metric/net_sales"}


def test_chart_selections_resolve_a_field_alias_and_a_field_s_own_filter() -> None:
    body = {
        "query": {
            "fields": {
                "state": {"using": "label/customer_state"},
                "m": {
                    "using": "metric/net_sales",
                    "filter_by": {
                        "f": {"type": "attribute_filter", "using": "label/region", "state": {"include": ["South"]}}
                    },
                },
            },
            "filter_by": {
                "a": {"type": "attribute_filter", "using": "state", "state": {"include": ["Florida", "Florida"]}}
            },
        },
        "metrics": [{"field": "m"}],
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"], "region": ["South"]}


def test_a_filter_on_one_metric_field_only_does_not_filter_the_chart() -> None:
    state = {"f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}}}
    body = {
        "query": {
            "fields": {
                "sales": {"using": "metric/net_sales", "filter_by": state},
                "orders": {"using": "metric/net_orders"},
            }
        },
        "metrics": [{"field": "sales"}, {"field": "orders"}],
    }
    # Net orders still shows every state.
    assert chart_attribute_selections(body) == {}
    body["query"]["fields"]["orders"]["filter_by"] = copy.deepcopy(state)
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"]}


def test_a_metric_field_only_a_sort_uses_does_not_unfilter_the_chart() -> None:
    state = {"f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}}}
    body = {
        "query": {
            "fields": {
                "sales": {"using": "metric/net_sales", "filter_by": state},
                "orders": {"using": "metric/net_orders"},
            },
            "sort_by": [{"type": "metric_sort", "direction": "DESC", "metrics": ["orders"]}],
        },
        "metrics": [{"field": "sales"}],
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"]}
    # Shown, the unfiltered field shows every state again.
    body["metrics"].append({"field": "orders"})
    assert chart_attribute_selections(body) == {}


def test_a_sort_only_copy_of_the_shown_metric_does_not_unfilter_the_chart() -> None:
    state = {"f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}}}
    body = {
        "query": {
            "fields": {
                "sales": {"using": "metric/net_sales", "filter_by": state},
                "sales_all": {"using": "metric/net_sales"},
            },
            "sort_by": [{"type": "metric_sort", "direction": "DESC", "metrics": ["sales_all"]}],
        },
        "metrics": [{"field": "sales"}],
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"]}


def test_a_shown_metric_written_as_a_bare_uri_keeps_the_chart_unfiltered() -> None:
    state = {"f": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}}}
    body = {
        "query": {
            "fields": {"sales": {"using": "metric/net_sales", "filter_by": state}, "orders": "metric/net_orders"}
        },
        "metrics": [{"field": "sales"}, "orders"],
    }
    # Net orders carries no filter: the chart shows every state.
    assert chart_attribute_selections(body) == {}


def test_a_metric_field_whose_using_is_no_text_is_read_as_no_shown_metric() -> None:
    body = {
        "query": {
            "fields": {"odd": {"using": ["metric/net_sales"]}},
            "filter_by": {
                "a": {"type": "attribute_filter", "using": "label/customer_state", "state": {"include": ["Florida"]}}
            },
        },
        "metrics": [{"field": "odd"}],
    }
    assert chart_attribute_selections(body) == {"customer_state": ["Florida"]}


def test_a_created_chart_whose_listed_metric_only_sorts_it_fails_the_listed_metrics() -> None:
    result = _region_turn("e5-created-filtered")
    part = document_skill._extract_document_part(result)
    for body in part["references"]["new_visualizations"]:
        body["metrics"] = [field for field in body["metrics"] if "net_sales" not in json.dumps(field)]
    run = _region_run("e5-created-filtered", _REGION_METRICS, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False, run.evaluation.failures
    assert any("does not show ['metric/net_sales']" in failure for failure in run.evaluation.failures)


_REGION_METRICS = {
    **_REGION_ITEM,
    "or_drafts_filtered_pages": {
        **_REGION_ITEM["or_drafts_filtered_pages"],
        "metrics": ["metric/net_sales", "metric/net_orders"],
    },
}


def test_created_charts_that_show_the_listed_metrics_pass() -> None:
    run = _region_run("e5-created-filtered", _REGION_METRICS)
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is True, run.evaluation.failures


def test_a_created_chart_of_another_measure_fails_the_listed_metrics() -> None:
    result = _region_turn("e5-created-filtered")
    part = document_skill._extract_document_part(result)
    for body in part["references"]["new_visualizations"]:
        body["query"]["fields"] = {
            alias: field for alias, field in body["query"]["fields"].items() if field["using"] != "metric/net_sales"
        }
    run = _region_run("e5-created-filtered", _REGION_METRICS, turns=[result])
    assert run.evaluation.strict_checks["document_filtered_pages_correct"] is False
    assert any("does not show ['metric/net_sales']" in failure for failure in run.evaluation.failures)
    # Without the key the same draft passes: the metric check is the item's own.
    assert _region_run("e5-created-filtered", _REGION_ITEM, turns=[result]).evaluation.strict_pass


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"using": "customer_state", "values": ["Florida"]}, "must be a 'label/<id>'"),
        ({"using": "label/", "values": ["Florida"]}, "must be a 'label/<id>'"),
        ({"using": "label/customer_state", "values": []}, "must list distinct values"),
        ({"using": "label/customer_state", "values": ["Florida", "Florida"]}, "must list distinct values"),
        ({"using": "label/customer_state", "values": [" Florida"]}, "must list distinct values"),
        ({"using": "label/customer_state"}, "states 'using', 'values'"),
        ({"using": "label/customer_state", "values": ["Florida"], "metric": ["metric/a"]}, "states 'using', 'values'"),
        ({"using": "label/customer_state", "values": ["Florida"], "metrics": []}, "metrics must list"),
        ({"using": "label/customer_state", "values": ["Florida"], "metrics": ["net_sales"]}, "metrics must list"),
        (
            {"using": "label/customer_state", "values": ["Florida"], "metrics": ["metric/a", "metric/a"]},
            "metrics must list",
        ),
    ],
)
def test_an_unusable_filtered_pages_spec_is_rejected(spec: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _validate_expectation({**_REGION_ITEM, "or_drafts_filtered_pages": spec})


def test_filtered_pages_need_an_item_that_asks_first() -> None:
    with pytest.raises(ValueError, match="needs asked_first_required"):
        _validate_expectation({"or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["Florida"]}})


# ── score names a report reads ──────────────────────────────────────────────


_CORE_SCORES = {
    "document_drafted",
    "document_part_present",
    "document_ref_matches",
    "document_pages_consistent",
    "document_not_saved",
    "document_skill_activated",
    "document_wire_names",
}


def _conditional_of_an_evaluation(rework: bool) -> set[str]:
    applies = document_skill._Applies(
        **{
            f.name: f.name != "no_draft" and (f.name != "rework" or rework)
            for f in dataclasses.fields(document_skill._Applies)
        }
    )
    evaluation = document_skill.DocumentEvaluation(
        drafted=True,
        part_present=True,
        ref_matches=True,
        pages_consistent=True,
        not_saved=True,
        skill_activated=True,
        applies=applies,
        text_trimmed=True,
        clarifying_answers_matched=True,
    )
    return set(evaluation.strict_checks) - _CORE_SCORES - {"document_asked_first"}


def test_the_constant_names_every_conditional_check_and_nothing_else() -> None:
    """A check left out of the constant goes unread by the report; a stale name in it reads as never published."""
    source = Path(document_skill.__file__).read_text()
    added = set(re.findall(r'page_checks\["(document_[a-z_]+)"\]', source))
    added |= set(re.findall(r'check\("(document_[a-z_]+)"', source))
    assert added, "the pattern found no check names"
    no_draft = document_skill.DocumentEvaluation(
        drafted=False,
        part_present=False,
        ref_matches=False,
        pages_consistent=False,
        not_saved=False,
        skill_activated=True,
        applies=document_skill._Applies(period=False, charts=False, no_draft=True, skill=False),
    )
    published = (
        _conditional_of_an_evaluation(rework=True)
        | _conditional_of_an_evaluation(rework=False)
        | (set(no_draft.strict_checks) - _CORE_SCORES)
        | added
        | set(document_skill._PAGE_SCORES.values())
        | {"document_page_templates_correct", document_skill._FIGURES_SCORE}
    )
    assert published == set(document_skill.DOCUMENT_CONDITIONAL_SCORES)
    assert len(set(document_skill.DOCUMENT_CONDITIONAL_SCORES)) == len(document_skill.DOCUMENT_CONDITIONAL_SCORES)
