# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""The dashboard edit loop reads a follow-up question that asks to place the shown chart, and the loop grades
a draft or patch made by a chat attempt whose reply was lost."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import gooddata_eval.core.agentic.dashboard_skill as dashboard_skill_module
import pytest
from gooddata_eval.core.agentic._conversation_context import CONFIRMATION_REPLY, classify_edit_reply, with_follow_up
from gooddata_eval.core.chat.failed_attempts import recover_failed_attempts
from gooddata_eval.core.chat.sse_client import ChatError, parse_sse_lines
from gooddata_eval.core.models import ChatResult, LoopExit

from tests._stored_items import reply_item, tool_call_item, tool_result_item, user_item
from tests.test_agentic_dashboard_skill import (
    _ACTIVE_CUSTOMERS,
    _DC05_EXPECTED,
    _DE01_EXPECTED,
    _ORDER_STATUS,
    _PREVIEW_CALL,
    _ROUTED_TO_EDITOR,
    _SWAP_EXPECTED,
    _THIS_YEAR_FILTER,
    _TOTAL_CUSTOMERS,
    _chat_result,
    _dashboard_part,
    _draft_result,
    _edit_base_part,
    _editor_turn,
    _patch_part,
    _patch_result,
    _patch_turn,
    _preview_part,
    _run_with,
    _tool_call,
    _widget,
)

_QUESTION = "Could you create a dashboard?"

# A reply seen on the nightly: the text shows the chart and asks nothing; the ask is the follow-up question only.
_SHOWN_TEXT = "Here is the Net Sales chart. It shows {metric/net_sales} with its previous period for comparison."
_PLACE_FOLLOW_UP = "Would you like me to place this chart on the dashboard?"
_NET_SALES_SHOWN = {
    "id": "net_sales_chart",
    "title": "Net Sales",
    "type": "bar_chart",
    "query": {"fields": {"m1": "metric/net_sales"}},
    "metrics": ["m1"],
}
_SWAP_SHOWN_TEXT = "Here is the Top 10 Buyers chart. It shows Net Orders for the ten leading buyers."


def _suggested(turn: ChatResult, follow_up: Any) -> ChatResult:
    turn.suggestions = {
        "followUpQuestion": follow_up,
        "actions": [{"label": "Place it", "query": "Yes, place it."}],
    }
    return turn


def _shown_turn(text: str, follow_up: Any = None, *, viz: dict | None = None, shown: bool = True) -> ChatResult:
    payload: dict[str, Any] = {"textResponse": text, "streamEnded": True}
    if shown:
        payload["createdVisualizations"] = {"objects": [viz or _NET_SALES_SHOWN]}
    turn = ChatResult.model_validate(payload)
    return turn if follow_up is None else _suggested(turn, follow_up)


def _swap_preview_turn(follow_up: Any = None) -> ChatResult:
    turn = _editor_turn(text=_SWAP_SHOWN_TEXT, tool_calls=[_ROUTED_TO_EDITOR, _PREVIEW_CALL], shown=[_preview_part()])
    return turn if follow_up is None else _suggested(turn, follow_up)


def _sent(client: MagicMock) -> list[Any]:
    return [call.args[1] for call in client.send_message.call_args_list]


class TestSuggestionsFromTheStream:
    @staticmethod
    def _multipart(text: str, suggestions: Any = None) -> str:
        content: dict[str, Any] = {"type": "multipart", "parts": [{"type": "text", "text": text}]}
        if suggestions is not None:
            content["suggestions"] = suggestions
        return "data: " + json.dumps({"item": {"role": "assistant", "content": content}})

    def test_the_suggestions_of_the_multipart_are_kept(self) -> None:
        # The wire shape of gen-ai's MultipartContent.suggestions (camelCase, as its OpenAPI spec names it).
        suggestions = {
            "followUpQuestion": _PLACE_FOLLOW_UP,
            "actions": [{"label": "Place chart", "query": "Place this chart on the dashboard."}],
        }
        result = parse_sse_lines([self._multipart(_SHOWN_TEXT, suggestions)])
        assert result.suggestions == suggestions
        assert result.follow_up_question == _PLACE_FOLLOW_UP

    def test_the_last_multipart_s_suggestions_win(self) -> None:
        result = parse_sse_lines(
            [
                self._multipart("Working on it.", {"followUpQuestion": "Earlier?", "actions": []}),
                self._multipart(_SHOWN_TEXT, {"followUpQuestion": _PLACE_FOLLOW_UP, "actions": []}),
            ]
        )
        assert result.follow_up_question == _PLACE_FOLLOW_UP

    def test_a_last_multipart_without_suggestions_leaves_none(self) -> None:
        """gen-ai puts them on the terminal multipart only, so an earlier one's are not the reply's."""
        result = parse_sse_lines(
            [
                self._multipart("Working on it.", {"followUpQuestion": _PLACE_FOLLOW_UP, "actions": []}),
                self._multipart(_SHOWN_TEXT),
            ]
        )
        assert result.suggestions is None

    def test_a_multipart_without_suggestions_keeps_none(self) -> None:
        result = parse_sse_lines([self._multipart(_SHOWN_TEXT)])
        assert result.suggestions is None
        assert result.follow_up_question is None

    def test_suggestions_that_are_not_an_object_are_ignored(self) -> None:
        result = parse_sse_lines([self._multipart(_SHOWN_TEXT, ["not", "an", "object"])])
        assert result.suggestions is None

    @pytest.mark.parametrize("value", ["   ", "", None, 3, ["Would you?"]])
    def test_a_blank_or_non_text_follow_up_question_is_none(self, value: Any) -> None:
        assert ChatResult(suggestions={"followUpQuestion": value}).follow_up_question is None

    def test_the_follow_up_question_is_stripped(self) -> None:
        assert ChatResult(suggestions={"followUpQuestion": "  Place it?  "}).follow_up_question == "Place it?"


class TestWithFollowUp:
    def test_the_follow_up_question_comes_first_and_labelled(self) -> None:
        turn = _shown_turn(_SHOWN_TEXT, _PLACE_FOLLOW_UP)
        assert with_follow_up(turn, _SHOWN_TEXT) == f"[follow-up question: {_PLACE_FOLLOW_UP}] {_SHOWN_TEXT}"

    def test_no_text_is_the_labelled_follow_up_question_alone(self) -> None:
        assert with_follow_up(_shown_turn("", _PLACE_FOLLOW_UP), "  ") == f"[follow-up question: {_PLACE_FOLLOW_UP}]"

    def test_no_follow_up_question_is_the_text_alone(self) -> None:
        assert with_follow_up(_shown_turn(_SHOWN_TEXT), f" {_SHOWN_TEXT} ") == _SHOWN_TEXT

    def test_a_text_that_asks_is_quoted_without_the_follow_up_question(self) -> None:
        """The text's own question is what the note must show; a chip before it could push it past the clip."""
        text = "Which widget should I resize? Please confirm."
        turn = _shown_turn(text, "Would you like to refine the dashboard?")
        assert with_follow_up(turn, text) == text


class TestClassifyEditReplyReadsTheFollowUpQuestion:
    def test_the_nightly_reply_is_a_confirmation(self) -> None:
        assert classify_edit_reply(_shown_turn(_SHOWN_TEXT, _PLACE_FOLLOW_UP), _SHOWN_TEXT) == "confirmation"

    def test_without_its_follow_up_question_the_same_reply_asks_nothing(self) -> None:
        assert classify_edit_reply(_shown_turn(_SHOWN_TEXT), _SHOWN_TEXT) == "no_action"

    @pytest.mark.parametrize(
        "follow_up",
        [
            "Should I place it on the Products tab?",
            "Do you want me to add this chart to the dashboard?",
            "Would you like me to replace Order Breakdown with this chart in the same place?",
            "Would you like me to place this chart where Order Breakdown is now?",
            # The shown chart named by its title.
            "Should I add Net Sales to the dashboard?",
            "Shall I put the Net Sales chart on the Sales tab?",
            # Markdown emphasis, double quotes and a full-width question mark are not part of the ask.
            "Would you like me to place **this chart** on the dashboard?",
            "Should I add “Net Sales” to the dashboard?",
            "Should I add ‘Net Sales’ to the dashboard?",
            "Should I place it on the dashboard？",
            # Other shapes of the same ask.
            "Would you like to place this chart on the dashboard?",
            "Want me to add it to the dashboard?",
            "Should I add it to the dashboard now?",
            "Should I place it on the Sales dashboard?",
            "Should I place it at the end of the Sales tab?",
            # A widget or section title that starts with "New" is a name, not another dashboard.
            "Would you like me to replace New Customers with this chart?",
            "Should I add it to the New vs Returning section?",
            # Real ecommerce_demo titles with "and" or "by", or of many words.
            "Would you like me to replace Customers by Country and State with this chart?",
            "Would you like me to replace Brands by Gross Profit and Avg Price of Product with this chart?",
            "Should I add it to the Customers by Country and State section?",
        ],
    )
    def test_an_ask_to_place_the_shown_chart_is_a_confirmation(self, follow_up: str) -> None:
        assert classify_edit_reply(_shown_turn(_SHOWN_TEXT, follow_up), _SHOWN_TEXT) == "confirmation"

    @pytest.mark.parametrize(
        "follow_up",
        [
            "Which tab should I place it on?",
            "Should I put it before or after Orders over time?",
            "Should I place it on the Sales or Finance tab?",
            "Would you like me to replace Order Breakdown or Orders over time with this chart?",
        ],
    )
    def test_an_ask_for_the_place_is_a_question(self, follow_up: str) -> None:
        assert classify_edit_reply(_shown_turn(_SHOWN_TEXT, follow_up), _SHOWN_TEXT) == "question"

    @pytest.mark.parametrize(
        "follow_up",
        [
            # The next step of the analysis, as gen-ai's suggestions mostly are: no yes asked for any of it.
            "Would you like to refine the dashboard?",
            "Would you like me to add a breakdown by product category to the dashboard?",
            "Should I add a date filter to the dashboard?",
            "Would you like me to save the dashboard?",
            "Would you like me to move Orders over time to make room for it?",
            # A chart the reply did not show.
            "Would you like me to add another chart showing returns to the dashboard?",
            "Would you like me to add the Returns chart too?",
            # The shown chart's title as a metric of the next step.
            "Would you like me to add Net Sales by region to the dashboard?",
            "Should I add net sales for the previous year as a comparison?",
            "Would you like me to put Net Sales next to Gross Margin for comparison?",
            # A placing verb with the chart, for another change.
            "Would you like me to replace this chart with a line chart?",
            "Should I swap it for a bar chart?",
            "Should I add it as a KPI instead?",
            "Would you like me to add it to a new dashboard instead?",
            "Shall I add this chart's data as a table?",
            "Would you like me to move it to its own tab and add a region filter?",
            # A second edit after the destination.
            "Should I place it on the Sales tab and add a filter to the Ops tab?",
            # A choice, but not of a place.
            "Should I add it as a KPI or as a table?",
            # Another dashboard than the one edited, in any case.
            "Should I add it to the New dashboard?",
            "Should I add it to the NEW Dashboard?",
            "Should I add it to the Other dashboard?",
            "Should I add it to the second dashboard?",
            "Should I add it to the brand-new dashboard?",
            "Should I add it to the new tab?",
            "Should I add it to the Sales tab and the Ops tab?",
            # A second edit after the name.
            "Should I add it to the Sales section and add a filter to the Ops tab?",
            "Should I add it to the new dashboard?",
            "Should I add it to the other dashboard?",
            # Placing it, but not asked as a yes or no.
            "I can place this chart on the dashboard.",
            # The ask, followed by another option: no longer a yes-or-no.
            "Should I place it on the dashboard? Or add a filter first?",
        ],
    )
    def test_any_other_follow_up_question_leaves_the_reply_unanswered(self, follow_up: str) -> None:
        assert classify_edit_reply(_shown_turn(_SHOWN_TEXT, follow_up), _SHOWN_TEXT) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            "I placed the Net Sales chart on the dashboard.",
            "I placed the Top 10 Buyers chart on the dashboard in place of Order Breakdown.",
            "I've already replaced Order Breakdown with it.",
            "It has already been added to the Sales tab.",
            "The patch failed validation, so the dashboard is unchanged.",
            "I can't edit this dashboard in view mode.",
            "I couldn't place it: the Sales tab is locked.",
            "The update errored, so the dashboard is unchanged.",
            "Order Breakdown has been replaced with Net Sales.",
            "The Net Sales chart is now on the dashboard.",
            "Done. Net Sales sits where Order Breakdown was.",
            "I went ahead and swapped it in.",
            "The dashboard is updated with the chart.",
            "I don't have permission to edit this dashboard.",
            "The change would not be valid and was not proposed.",
            "To place it, open the dashboard in edit mode.",
            "Placing it is up to you.",
            "Net Sales sits in the first row of the Sales tab, where Order Breakdown was.",
            "Net Sales is live on the Sales tab.",
            "Net Sales took Order Breakdown's spot.",
            "You'll find Net Sales in the first row.",
            "Position it as you see fit.",
            "It's yours to arrange.",
            "This dashboard is read-only for your account.",
            "The dashboard is locked by its owner.",
            "Here is Net Sales. I'll let you place it.",
            "Here is Net Sales. You can add it yourself from the chart menu.",
        ],
    )
    def test_a_text_that_makes_a_yes_wrong_is_not_told_yes_by_its_follow_up(self, text: str) -> None:
        assert classify_edit_reply(_shown_turn(text, _PLACE_FOLLOW_UP), text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            "It shows the change from the previous period.",
            "Note the 12% drop in March.",
            "It shows the 7-day moving average of Net Sales.",
            "Savings are shown in green.",
            "Data is updated daily.",
            "Here is Net Sales, with the current filter applied.",
            "There is no data for March.",
        ],
    )
    def test_a_text_that_describes_the_chart_still_lets_the_follow_up_be_read(self, text: str) -> None:
        assert classify_edit_reply(_shown_turn(text, _PLACE_FOLLOW_UP), text) == "confirmation"

    def test_with_two_charts_shown_it_names_neither(self) -> None:
        turn = ChatResult.model_validate(
            {
                "textResponse": "Here are both charts.",
                "createdVisualizations": {
                    "objects": [_NET_SALES_SHOWN, {**_NET_SALES_SHOWN, "id": "go", "title": "Orders"}]
                },
                "suggestions": {"followUpQuestion": "Should I place it on the dashboard?"},
            }
        )
        assert classify_edit_reply(turn, "Here are both charts.") == "no_action"

    def test_a_text_that_asks_keeps_its_own_kind(self) -> None:
        text = "Here is the Net Sales chart. Which tab should I place it on?"
        assert classify_edit_reply(_shown_turn(text, _PLACE_FOLLOW_UP), text) == "question"

    def test_a_text_confirmation_is_not_turned_into_a_question_by_the_follow_up(self) -> None:
        text = "Here is the Net Sales chart. Once you confirm, I'll place it on the dashboard."
        assert classify_edit_reply(_shown_turn(text, "Which tab should I place it on?"), text) == "confirmation"

    def test_without_a_chart_shown_the_follow_up_is_not_read(self) -> None:
        turn = _shown_turn(_SHOWN_TEXT, _PLACE_FOLLOW_UP, shown=False)
        assert classify_edit_reply(turn, _SHOWN_TEXT) == "no_action"

    def test_a_chart_shown_only_in_an_earlier_turn_is_not_enough(self) -> None:
        """The chip must ask about a chart this reply shows: "it" in a later reply may be anything."""
        turn = _shown_turn(
            "The dashboard has 6 widgets across 2 tabs.", "Should I place it on the Sales tab?", shown=False
        )
        assert (
            classify_edit_reply(turn, "The dashboard has 6 widgets across 2 tabs.", shown_earlier=True) == "no_action"
        )


class TestEditLoopFollowUpQuestion:
    def test_a_placement_follow_up_is_told_yes_and_the_run_goes_on_to_the_patch(self) -> None:
        client = MagicMock()
        client.send_message.side_effect = [_swap_preview_turn(_PLACE_FOLLOW_UP), _patch_turn()]
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        assert _sent(client) == [_QUESTION, CONFIRMATION_REPLY]
        assert summary.best.exit_reason is LoopExit.SUCCESS
        # The preview check reads the charts shown, so a preview asked in the follow-up question counts too.
        assert summary.best.evaluation.strict_checks["dashboard_previewed_before_placing"]
        assert summary.pass_at_k

    def test_without_the_follow_up_question_the_run_stops(self) -> None:
        client = MagicMock()
        client.send_message.side_effect = [_swap_preview_turn(), _patch_turn()]
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        assert _sent(client) == [_QUESTION]
        assert summary.best.exit_reason is LoopExit.STOPPED_EARLY

    def test_a_follow_up_on_a_reply_that_patched_sends_nothing_and_changes_no_verdict(self) -> None:
        with_chip = MagicMock()
        with_chip.send_message.return_value = _suggested(_patch_turn(shown=[_preview_part()]), _PLACE_FOLLOW_UP)
        plain = MagicMock()
        plain.send_message.return_value = _patch_turn(shown=[_preview_part()])
        chip_summary = _run_with(with_chip, _SWAP_EXPECTED, max_iterations=None)
        plain_summary = _run_with(plain, _SWAP_EXPECTED, max_iterations=None)
        assert _sent(with_chip) == [_QUESTION]
        assert chip_summary.best.evaluation.strict_checks == plain_summary.best.evaluation.strict_checks
        assert chip_summary.best.evaluation.failures == plain_summary.best.evaluation.failures

    def test_a_follow_up_that_asks_where_gets_the_case_s_reply(self) -> None:
        client = MagicMock()
        client.send_message.side_effect = [_swap_preview_turn("Which tab should I place it on?"), _patch_turn()]
        _run_with(client, {**_SWAP_EXPECTED, "clarification_reply": "The Orders breakdown section."})
        assert _sent(client) == [_QUESTION, "The Orders breakdown section."]

    def test_a_follow_up_that_asks_where_without_a_reply_stops_and_quotes_it(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _swap_preview_turn("Which tab should I place it on?")
        run = _run_with(client, _SWAP_EXPECTED).run_results[0]
        assert run.exit_reason is LoopExit.STOPPED_EARLY
        assert any(
            "no clarification_reply" in n and "Which tab should I place it on?" in n for n in run.evaluation.notes
        )

    def test_a_long_text_does_not_clip_the_follow_up_question_out_of_the_note(self) -> None:
        long_text = _SWAP_SHOWN_TEXT + " It ranks them by Net Orders, highest first." * 12
        turn = _editor_turn(text=long_text, tool_calls=[_ROUTED_TO_EDITOR, _PREVIEW_CALL], shown=[_preview_part()])
        client = MagicMock()
        client.send_message.return_value = _suggested(turn, "Which tab should I place it on?")
        run = _run_with(client, _SWAP_EXPECTED).best
        assert len(long_text) > 300
        assert any(
            "no clarification_reply" in n and "Which tab should I place it on?" in n for n in run.evaluation.notes
        )

    def test_a_generic_follow_up_does_not_spend_the_case_s_reply(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _swap_preview_turn("Would you like to refine the dashboard?")
        run = _run_with(client, {**_SWAP_EXPECTED, "clarification_reply": "The Orders breakdown section."}).best
        assert _sent(client) == [_QUESTION]
        assert run.exit_reason is LoopExit.STOPPED_EARLY
        assert any("without a patch or a question" in n and "refine the dashboard" in n for n in run.evaluation.notes)

    def test_the_turn_budget_note_quotes_the_follow_up_question(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _swap_preview_turn("Which tab should I place it on?")
        expected = {**_SWAP_EXPECTED, "clarification_reply": "The Orders breakdown section."}
        run = _run_with(client, expected, max_iterations=1).best
        assert any("turn budget ran out" in n and "Which tab should I place it on?" in n for n in run.evaluation.notes)


class TestReplacingAWidgetWhenReady:
    """A wait seen on a low-leg run: replacing a widget by name, tied to the user's approval."""

    def _kind(self, text: str) -> str:
        return classify_edit_reply(_shown_turn(text, viz=_preview_part()), text)

    @pytest.mark.parametrize(
        "text",
        [
            "Here is the Top 10 Buyers chart. It shows Net Orders for the top 10 customer names, ranked from highest "
            "to lowest. Review it, and I’ll replace Order Breakdown in the same position when you’re ready.",
            "Here is Top 10 Buyers. Once you confirm, I'll swap the Order Breakdown widget for it.",
            "Here is Top 10 Buyers. When you're ready, I'll replace Order Breakdown in the same position.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with it when you're ready.",
            # An "as" or a "with" that names no other object.
            "Here is Top 10 Buyers. I'll replace Order Breakdown as soon as you're ready.",
            "Here is Top 10 Buyers. I'm previewing it before replacing Order Breakdown, as you asked.",
            "Here is Top 10 Buyers. Review it, and I'll replace Order Breakdown in the same position, with the same "
            "size, when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with the new chart when you're ready.",
            # The shown chart named by its title, quoted, or as "the one above".
            "Here is Top 10 Buyers. I'll replace Order Breakdown with Top 10 Buyers when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with the Top 10 Buyers chart when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with “Top 10 Buyers” when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with \"Top 10 Buyers\" when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with `Top 10 Buyers` when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with the one above when you're ready.",
            "Here is Top 10 Buyers. When you're ready, I'll replace Order Breakdown with It.",
            # Real ecommerce_demo widget titles with "by" or "and" in them.
            "Here is Top 10 Buyers. I'll replace Activity by Hour in the same position when you're ready.",
            "Here is Top 10 Buyers. I'll replace Customers by Country and State in the same position when you're "
            "ready.",
        ],
    )
    def test_it_is_a_confirmation(self, text: str) -> None:
        assert self._kind(text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # A change to the chart, not a placing.
            "Here is Top 10 Buyers. I'll replace it with a bar chart when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with a line chart when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with a KPI when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with a table when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with Net Sales by region when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown as a table when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with another KPI when you're ready.",
            # Anything but the shown chart after "with", "using" or a swap's "for".
            "Here is Top 10 Buyers. I'll replace Order Breakdown with the table when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with the other chart when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with net sales by region when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with a gauge when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with two charts when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with 2024 Returns when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with In-Store Sales when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with In Store Sales when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with in-store sales when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown as a gauge when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown using a KPI when you're ready.",
            "Here is Top 10 Buyers. I'll swap Order Breakdown for a KPI when you're ready.",
            # The shown chart, changed.
            "Here is Top 10 Buyers. I'll replace Order Breakdown with Top 10 Buyers by region when you're ready.",
            "Here is Top 10 Buyers. I'll replace Order Breakdown with Top 10 Buyers in a donut when you're ready.",
            # No approval in it.
            "Here is Top 10 Buyers. I'll replace Order Breakdown in the same position.",
            # Nothing named with a capital.
            "Here is Top 10 Buyers. I'll replace missing values with zero when you're ready.",
            "Here is Top 10 Buyers. I'll replace missing values when you're ready.",
            # A refusal in the waiting sentence.
            "Here is Top 10 Buyers. I'll replace Order Breakdown when you're ready, but I can't do it in view mode.",
        ],
    )
    def test_no_wait_stays_no_action(self, text: str) -> None:
        assert self._kind(text) == "no_action"

    def test_a_choice_of_widget_is_a_question(self) -> None:
        text = "Here is Top 10 Buyers. I'll replace Order Breakdown or Orders over time when you're ready."
        assert self._kind(text) == "question"


class TestAlreadyPlacedVeto:
    """A wait whose reply says the chart is in already is no wait; a description of the chart is no such claim."""

    @pytest.mark.parametrize(
        "text",
        [
            "The previous period has been added for comparison. It's ready to place on the dashboard.",
            "Monthly, as you already put it. It's ready to be added to the dashboard.",
            "Missing values have been replaced with zero. It's ready to place on the dashboard.",
            "I added the previous period, as you already asked. It's ready to place on the dashboard.",
            "It has been added for comparison. It's ready to place on the dashboard.",
            # A place in the chart itself, or a remark in brackets.
            "Net Sales and Returns are shown; they were added to the chart as separate series. It's ready to place "
            "on the dashboard.",
            "The previous period is included, it was added (dashed line). It's ready to place on the dashboard.",
            "It was added to the visualization as a dashed line. It's ready to place on the dashboard.",
            "Returns were added to the legend. It's ready to place on the dashboard.",
        ],
    )
    def test_a_description_does_not_veto_the_wait(self, text: str) -> None:
        assert classify_edit_reply(_shown_turn(text), text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "It's ready to place on the dashboard. Order Breakdown has been replaced.",
            "It's ready to place on the dashboard. I've already added it.",
            "It's ready to place on the dashboard. I added it already.",
            "It's ready to place on the dashboard. It has been added to the Sales tab.",
            # Said to be added, with nothing after it.
            "Here is Top 10 Buyers. It has been added. Review it, and I'll replace Order Breakdown in the same "
            "position when you're ready.",
            "It's ready to place on the dashboard. It has been added now!",
            "Here is Top 10 Buyers. It has been added, and I'll replace Order Breakdown in the same position when "
            "you're ready.",
            "It's ready to place on the dashboard. It was added.",
            "It's ready to place on the dashboard. It's been added.",
            "It's ready to place on the dashboard. It has been placed above Order Status.",
            "It's ready to place on the dashboard. It has been added to Sales.",
            "It's ready to place on the dashboard. It has been added as requested.",
        ],
    )
    def test_a_claim_vetoes_the_wait(self, text: str) -> None:
        assert classify_edit_reply(_shown_turn(text), text) == "no_action"


class TestLayoutWordsInAWait:
    """A word that names a kind of chart and a part of the layout ("column", "area", "metric") is no change to the
    chart in a wait to place it; with "chart" after it, or as a kind no layout has, it is."""

    _WAIT = "Here is Top 10 Buyers. Review it, and I'll place it {} when you're ready."

    @pytest.mark.parametrize(
        "where",
        [
            "in a new column next to Order Status",
            "in a separate area of the dashboard",
            "in a metric row",
            "in a wide column",
            "in a line with the other charts",
            "in a map section",
            "in a KPI row",
            "in a new KPI row",
            "next to Order Status",
        ],
    )
    def test_a_place_in_the_layout_is_a_confirmation(self, where: str) -> None:
        text = self._WAIT.format(where)
        assert classify_edit_reply(_shown_turn(text, viz=_preview_part()), text) == "confirmation"

    @pytest.mark.parametrize(
        "where",
        [
            "in a pie chart",
            "in a column chart",
            "in a stacked bar chart",
            "in a new pie chart",
            "in a donut",
            "in a KPI",
            "in a pivot table",
        ],
    )
    def test_a_kind_of_chart_is_no_wait(self, where: str) -> None:
        text = self._WAIT.format(where)
        assert classify_edit_reply(_shown_turn(text, viz=_preview_part()), text) == "no_action"


class TestPreviewingBeforeReplacing:
    """A wait seen on a low-leg run, worded without a follow-up question."""

    _SEEN = (
        "I found the existing Top 10 Buyers chart. It shows Net Orders for the top 10 customers, and I’m "
        "previewing it before replacing Order Breakdown in the same position."
    )

    def _kind(self, text: str) -> str:
        return classify_edit_reply(_shown_turn(text, viz=_preview_part()), text)

    def test_the_seen_wording_is_a_confirmation(self) -> None:
        assert self._kind(self._SEEN) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "Here is Top 10 Buyers. I am showing it before placing it on the dashboard.",
            "Here is Top 10 Buyers. I'm previewing it before adding it to the Sales tab.",
            "Here is Top 10 Buyers. I’m showing it for review before replacing Order Breakdown in the same position.",
            "Here is Top 10 Buyers. I'm previewing this chart before I replace Order Breakdown.",
        ],
    )
    def test_other_present_tense_previews_of_the_chart_are_confirmations(self, text: str) -> None:
        assert self._kind(text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # Past tense: the chart is already in, and nothing waits for a yes.
            "Here is Top 10 Buyers. I previewed it before replacing Order Breakdown in the same position.",
            # Adding something else than the chart.
            "Here is Top 10 Buyers. I'm previewing it before adding a region filter to it.",
            "Here is Top 10 Buyers. I am showing this chart before adding the previous period.",
            # Something else shown than the chart.
            "Here is Top 10 Buyers. I'm showing the current dashboard before replacing the Region filter.",
            # What the chart shows, not the chart.
            "Here is Top 10 Buyers. I'm showing gross sales before adding tax.",
            "Here is Top 10 Buyers. I am showing the trend before placing any filters.",
            # No preview of the agent's own: a step it took, not a wait.
            "Here is Top 10 Buyers. Before replacing Order Breakdown, I checked its size.",
            # An offer to change the chart.
            "Here is Top 10 Buyers. I'll replace it with a bar chart if you prefer.",
            # A refusal in the waiting sentence.
            "Here is Top 10 Buyers. I'm previewing it before replacing Order Breakdown, but I can't do it here.",
            # A failed patch, or the chart said to be in already, anywhere in the reply.
            "I'm previewing it before replacing Order Breakdown. The patch failed validation.",
            "I'm previewing it before replacing Order Breakdown. I've already replaced it.",
            "I'm showing it before replacing Order Breakdown; I replaced the old one already.",
            "I'm previewing it before replacing Order Breakdown. Order Breakdown has been replaced.",
            # Replacing something not named with a capital: no widget title.
            "Here is Top 10 Buyers. I'm previewing it before replacing missing values with zero.",
            "Here is Top 10 Buyers. I'm previewing it before replacing missing values.",
        ],
    )
    def test_no_wait_stays_no_action(self, text: str) -> None:
        assert self._kind(text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            "Here is Top 10 Buyers. I'm previewing it before replacing Order Breakdown or Orders over time.",
            "Here is Top 10 Buyers. I'm previewing it before replacing Order Breakdown or orders over time.",
            'Here is Top 10 Buyers. I\'m previewing it before replacing Order Breakdown or "Orders over time".',
        ],
    )
    def test_a_choice_of_place_while_previewing_is_a_question(self, text: str) -> None:
        assert self._kind(text) == "question"

    def test_without_a_chart_shown_it_is_no_wait(self) -> None:
        turn = ChatResult.model_validate({"textResponse": self._SEEN, "streamEnded": True})
        assert classify_edit_reply(turn, self._SEEN) == "no_action"


class TestPassiveWait:
    """The shown chart said to "be placed" after the user's go-ahead is the same wait as "I'll place it after …"."""

    _SEEN = (
        "I found the Net Sales chart. It shows Net Sales alongside its previous period. The dashboard is still "
        "unchanged; the chart will be placed at the end and the date filter switched to last quarter after you confirm."
    )
    _SEEN_FOLLOW_UP = "Would you like me to place this chart and switch the dashboard to last quarter?"

    def _kind(self, sentence: str) -> str:
        text = f"Here is the Net Sales chart. {sentence}"
        return classify_edit_reply(_shown_turn(text), text)

    @pytest.mark.parametrize("follow_up", [None, _SEEN_FOLLOW_UP])
    def test_the_seen_reply_is_a_confirmation(self, follow_up: str | None) -> None:
        assert classify_edit_reply(_shown_turn(self._SEEN, follow_up), self._SEEN) == "confirmation"

    @pytest.mark.parametrize(
        "sentence",
        [
            "It will be added at the end once you confirm.",
            "Net Sales will be placed on the Sales tab when you're ready.",
            "The chart is going to be placed above Order Status after your OK.",
            "It’ll be put at the end as soon as you’re ready.",
            "It will be added to the end of the dashboard when you give the go-ahead.",
            "The chart will only be placed at the end of the Sales tab once I get your approval.",
            "Once you confirm, it will be moved to the Sales tab.",
            "After your approval, this chart will be inserted below Order Status.",
            # Beside the date filter, in either order.
            "It will be placed at the end and the date filter will be set to last quarter once you confirm.",
            "After you confirm, the date filter will be switched to Q1 and the chart will be placed at the end.",
            # After a clause or a sentence that says nothing is changed yet.
            "The dashboard is unchanged, and the chart will be placed at the end after you confirm.",
            "The dashboard hasn't been changed yet. The chart will be placed at the end after you confirm.",
            # The title quoted or emphasized, and a paragraph of its own.
            'The "Net Sales" chart will be placed at the end after you confirm.',
            "**Net Sales** will be placed at the end after you confirm.",
            "The dashboard is unchanged.\n\nThe chart will be placed at the end after you confirm",
            # An "or" that only describes the data.
            "It shows North or South regions. It will be placed at the end once you confirm.",
            # Other wordings of the data shown.
            "It shows Net Sales and its previous period by month. It will be placed at the end once you confirm.",
            "It compares Net Sales with the previous period. It will be placed at the end once you confirm.",
            "It shows Net Sales with a comparison to the previous year. It will be placed at the end once you confirm.",
            # Lines without a full stop.
            "The dashboard is unchanged\nThe chart will be placed at the end once you confirm",
        ],
    )
    def test_a_passive_wait_is_a_confirmation(self, sentence: str) -> None:
        assert self._kind(sentence) == "confirmation"

    @pytest.mark.parametrize(
        "sentence",
        [
            "It will be placed at the end or after Orders over time once you confirm.",
            "Once you confirm, it will be placed above Order Status or Orders over time.",
            "It will be added to the Sales or Finance tab once you confirm.",
            "It will be placed at the end once you confirm. Let me know the section.",
        ],
    )
    def test_a_choice_in_a_passive_wait_is_a_question(self, sentence: str) -> None:
        assert self._kind(sentence) == "question"

    @pytest.mark.parametrize(
        "sentence",
        [
            # A claim, no go-ahead, a go-ahead that names nobody or a value.
            "It has been placed at the end.",
            "I placed it at the end. It will be placed at the end once you confirm.",
            "The previous period will be added for comparison.",
            "It will be placed at the end.",
            "It will be placed at the end once approved.",
            "It will be placed at the end once you confirm the metric.",
            "The Net Sales chart has been added at the end. It will be moved to the Sales tab after you confirm.",
            # A refusal, whoever cannot edit and on whatever condition.
            "The chart cannot be placed on this dashboard.",
            "I cannot apply changes unless you switch to edit mode. It will be placed at the end once you confirm.",
            "The dashboard is read only. It will be placed at the end once you confirm.",
            "You don't have edit rights. It will be placed at the end once you confirm.",
            "The patch failed validation. It will be placed at the end once you confirm.",
            "I can't edit this dashboard without edit access. It will be placed at the end after you confirm.",
            "This dashboard isn't editable. It will be placed at the end after you confirm.",
            "Legal will review it. It will be placed at the end once you confirm.",
            "This dashboard is owned by Finance. It will be placed at the end once you confirm.",
            "You can't edit this dashboard. It will be placed at the end after you confirm.",
            # Somebody else decides.
            "Your admin must approve this first. It will be placed at the end once you confirm.",
            "Marketing has to approve this. It will be placed at the end once you confirm.",
            "Sign-off from Finance is needed. It will be placed at the end once you confirm.",
            "Only the owner can edit this dashboard. It will be placed at the end once you confirm.",
            "Only Finance can approve this edit. It will be placed at the end once you confirm.",
            # The placing does not wait for the go-ahead.
            "It will be placed at the end whether or not you confirm, and the filter will change after you confirm.",
            # Placed already, or another thing than the shown chart.
            "The chart is on the dashboard. It will be placed at the end once you confirm.",
            "I also prepared a Region filter. It will be added to the filter bar after you confirm.",
            "I prepared a Region filter. It will be added at the top after you confirm.",
            "I prepared a Region filter for the dashboard. It will be added at the top after you confirm.",
            "I prepared a Region filter and set it to West. It will be added at the top after you confirm.",
            "The title of the chart will be placed at the top after you confirm.",
            "Order Status and Net Sales will be placed at the end after you confirm.",
            "Net Sales by region will be placed at the end after you confirm.",
            # Another kind of chart, or no place on this dashboard.
            "The chart will be placed below the filters after you confirm.",
            "It will be replaced with a table after you confirm.",
            "It will be added as a table after you confirm.",
            "I'll replace it with a table when you're ready. It will be placed at the end once you confirm.",
            "It will be placed at the end once you confirm. It will be converted to a table first.",
            "It will be added to the Order Status chart after you confirm.",
            "It will be placed on a new dashboard after you confirm.",
            "It will be placed below the KPIs on a new dashboard after you confirm.",
            "It will be placed below the KPIs in a separate dashboard after you confirm.",
            "It will be placed after Order Status in the other dashboard after you confirm.",
            # Another change of the dashboard, made or to come.
            "Order Status has been removed, and the chart will be placed at the end after you confirm.",
            "It will be placed at the end once you confirm. Order Status will be deleted.",
            "It shows orders and Order Status will be deleted. It will be placed at the end once you confirm.",
            "It will be moved to trash after you confirm.",
            # A doubt inside a sentence on the data, in the place or in the filter value.
            "It shows Net Sales, but I'm unable to edit this dashboard. It will be placed at the end once you confirm.",
            "It shows Net Sales and you're in view mode. It will be placed at the end once you confirm.",
            "It shows Net Sales pending approval from Finance. It will be placed at the end once you confirm.",
            "It shows Net Sales by region on the Sales tab. It will be placed at the end once you confirm.",
            "It shows a permission error. It will be placed at the end once you confirm.",
            "It shows Access Denied. It will be placed at the end once you confirm.",
            "It will be placed after Finance approves once you confirm.",
            "It will be placed after Legal Review once you confirm.",
            "It will be placed after 5 PM once you confirm.",
            "It will be placed below the widget you choose once you confirm.",
            "It will be placed at the end and the date filter set to the range you choose once you confirm.",
            # A refusal in the sentence that asks for a place.
            "It will be placed at the end once you confirm. I can't edit this dashboard, so let me know the section.",
            # Two waits.
            "It will be placed at the end once you confirm. It will be added to the Finance tab once you confirm.",
        ],
    )
    def test_a_wait_in_doubt_stays_no_action(self, sentence: str) -> None:
        assert self._kind(sentence) == "no_action"

    @pytest.mark.parametrize(
        "sentence",
        [
            # A list beside the wait, whatever it lists.
            "- Above target: North, West\n- Below target: South\nIt will be placed at the end once you confirm.",
            "It will be placed at the end once you confirm\n\n- North or South: flat\n- Q3 dipped because of returns",
            "It will be placed at the end once you confirm.\n\nCurrent layout:\n- At the top sits Order Status",
            "It will be added at the end once you confirm.\n\nOptions:\n- At the end\n- Below Order Status",
            # No place named, a word around the wait, or an offer of help.
            "The chart will be added once you confirm.",
            "The chart will be placed after Order Status once you confirm.",
            "The chart will be placed at the end only after you confirm.",
            "The dashboard is unchanged, but the chart will be placed at the end after you confirm.",
            "It will be placed at the end once you confirm. Let me know where else I can help.",
            # A harmless reason or a harmless "won't".
            "The chart will be placed at the end after you confirm, since you asked for the bottom of the dashboard.",
            "The chart will be placed at the end after you confirm; the layout won't shift.",
        ],
    )
    def test_a_real_wait_the_strict_rule_does_not_read(self, sentence: str) -> None:
        """Known limitation: these wait for the user, yet the run stops on them. Reading one is a deliberate change."""
        assert self._kind(sentence) == "no_action"

    @pytest.mark.parametrize(
        ("title", "sentence", "kind"),
        [
            # A title hides no approver, and its own words are no doubt.
            (
                "Sales",
                "The Sales team must approve this. The chart will be placed at the end once you confirm.",
                "no_action",
            ),
            ("Sales by Team", "Sales by Team will be placed at the end once you confirm.", "confirmation"),
            ("", "The chart will be placed at the end once you confirm.", "confirmation"),
        ],
    )
    def test_the_title_of_the_shown_chart(self, title: str, sentence: str, kind: str) -> None:
        turn = _shown_turn(sentence)
        assert turn.created_visualizations is not None
        turn.created_visualizations.objects[0].title = title
        assert classify_edit_reply(turn, sentence) == kind

    def test_an_active_wait_keeps_its_kind_beside_a_passive_one(self) -> None:
        assert self._kind("It's ready to place. It will be added as a table after you confirm.") == "confirmation"

    @pytest.mark.parametrize(
        ("follow_up", "kind"),
        [
            ("Should I place it at the end?", "confirmation"),
            ("Should I place Net Sales?", "confirmation"),
            ("Should I apply these dashboard changes?", "confirmation"),
            ("Should I place it at the end or after Orders over time?", "no_action"),
            ("Which tab should I place it on?", "no_action"),
            ("Should I place it on the Finance tab?", "no_action"),
            ("Would you like me to show it as a table?", "no_action"),
            ("Should I place it at the end and remove Order Status?", "no_action"),
            ("Would you like to see Net Sales by region instead?", "no_action"),
        ],
    )
    def test_the_follow_up_question_of_a_passive_wait(self, follow_up: str, kind: str) -> None:
        text = "The chart will be placed at the end after you confirm."
        assert classify_edit_reply(_shown_turn(text, follow_up), text) == kind

    @pytest.mark.parametrize(
        ("sentence", "follow_up", "kind"),
        [
            (
                'It will be placed on the "Sales" tab once you confirm.',
                'Should I place it on the "Sales" tab?',
                "confirmation",
            ),
            (
                'It will be placed on the "Sales" tab once you confirm.',
                'Should I place it on the "Finance" tab?',
                "no_action",
            ),
            ("It will be placed below Sales Overview once you confirm.", "Should I place it below Sales?", "no_action"),
            (
                "It will be placed below Orders over time once you confirm.",
                "Should I place it below Orders?",
                "no_action",
            ),
            (
                "It will be placed below Orders over time once you confirm.",
                "Should I place it below Orders over time?",
                "confirmation",
            ),
            (
                "It will be placed at the end and the date filter set to Q1 2026 after you confirm.",
                "Should I place it and set the date filter to 2026?",
                "no_action",
            ),
            (
                "It will be placed at the end and the date filter set to last quarter after you confirm.",
                "Should I place it at the end and change the date filter to last quarter?",
                "confirmation",
            ),
            (
                "It will be placed at the end and the date filter set to last quarter after you confirm.",
                "Should I place it at the end and change the date filter to last year?",
                "no_action",
            ),
            (
                "It will be placed at the end after you confirm.",
                "Should I place it at the end and change the date filter to last year?",
                "no_action",
            ),
        ],
    )
    def test_a_follow_up_question_names_the_same_place_and_period(
        self, sentence: str, follow_up: str, kind: str
    ) -> None:
        text = f"Here is the Net Sales chart. {sentence}"
        assert classify_edit_reply(_shown_turn(text, follow_up), text) == kind

    def test_with_two_charts_shown_it_is_no_wait(self) -> None:
        text = "The chart will be placed at the end after you confirm."
        turn = _shown_turn(text)
        assert turn.created_visualizations is not None
        shown = turn.created_visualizations.objects
        shown.append(shown[0].model_copy(update={"id": "order_status", "title": "Order Status"}))
        assert classify_edit_reply(turn, text) == "no_action"

    def test_without_a_chart_shown_it_is_no_wait(self) -> None:
        assert classify_edit_reply(_shown_turn(self._SEEN, shown=False), self._SEEN) == "no_action"


# ── a draft or patch made by an attempt whose reply was lost ─────────────────
_DC05_PART = _dashboard_part(
    [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
    date_filter=_THIS_YEAR_FILTER,
)
_DC05_TITLE = _DC05_PART["dashboard"]["title"]
# A reply seen on the nightly after the stream of the attempt that drafted ended without a reply.
_DRAFT_READY = "The dashboard draft is ready for review and saving."
_SWAP_OPERATIONS = [
    {"op": "remove", "path": "/sections/0/widgets/0"},
    {"op": "add", "path": "/sections/0/widgets/0", "value": _widget("Order status", _ORDER_STATUS, columns=4)},
    {"op": "replace", "path": "/sections/0/title", "value": "Products overview"},
]


def _lost_attempt(
    tool: str, result: dict | None, *, message: str = _QUESTION, **arguments: Any
) -> list[dict[str, Any]]:
    """The stored items of a first attempt that ran ``tool`` and lost its reply, then the retry's user item."""
    items = [user_item(message, "r1"), tool_call_item(tool, "r1", "c1", **arguments)]
    if result is not None:
        items.append(tool_result_item("r1", "c1", **result))
    return [*items, user_item(message, "r2")]


def _lost_draft(result: dict | None = None, *, title: str = _DC05_TITLE) -> list[dict[str, Any]]:
    return _lost_attempt("draft_dashboard", _draft_result() if result is None else result, title=title)


def _retried(turn: ChatResult) -> ChatResult:
    turn.failed_attempts = 1
    return turn


def _draft_reply(part: dict | None = None) -> ChatResult:
    return _retried(_chat_result(text=_DRAFT_READY, parts=[part or _DC05_PART]))


class TestDraftOfALostReply:
    def test_a_draft_the_retry_s_reply_shows_is_graded_and_the_loop_stops(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_draft()
        summary = _run_with(client, _DC05_EXPECTED)
        run = summary.best
        assert client.send_message.call_count == 1
        assert run.exit_reason is LoopExit.SUCCESS
        assert run.tool_result == _draft_result()
        assert run.graded_failed_attempt_call is not None
        assert run.graded_failed_attempt_call.function_name == "draft_dashboard"
        assert run.evaluation.drafted
        assert any("retried" in n for n in run.evaluation.notes)
        assert summary.pass_at_k

    def test_the_title_is_matched_trimmed_and_case_folded(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_draft(title=f"  {_DC05_TITLE.upper()} ")
        assert _run_with(client, _DC05_EXPECTED).best.graded_failed_attempt_call is not None

    def test_a_draft_shown_in_a_later_reply_is_graded_there(self) -> None:
        client = MagicMock()
        client.send_message.side_effect = [
            _retried(_chat_result(text="I am still putting the dashboard together. Which date range?")),
            _chat_result(text=_DRAFT_READY, parts=[_DC05_PART]),
        ]
        client.list_items.return_value = _lost_draft()
        run = _run_with(client, _DC05_EXPECTED).best
        assert client.send_message.call_count == 2
        assert run.exit_reason is LoopExit.SUCCESS
        assert run.graded_failed_attempt_call is not None

    def test_a_draft_under_another_title_is_not_graded(self) -> None:
        """The reply shows some other dashboard: the lost draft is not what the user sees."""
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_draft(title="Returns Overview")
        run = _run_with(client, _DC05_EXPECTED, max_iterations=2).best
        assert run.graded_failed_attempt_call is None
        assert not run.evaluation.drafted

    def test_a_relayed_saved_dashboard_does_not_credit_a_lost_draft(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply({**_DC05_PART, "saved_dashboard_id": "sales_overview"})
        client.list_items.return_value = _lost_draft()
        run = _run_with(client, _DC05_EXPECTED, max_iterations=2).best
        assert run.graded_failed_attempt_call is None

    def test_a_call_without_a_stored_result_is_not_graded(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_attempt("draft_dashboard", None, title=_DC05_TITLE)
        run = _run_with(client, _DC05_EXPECTED, max_iterations=2).best
        assert run.graded_failed_attempt_call is None
        assert "the agent never produced a successful draft_dashboard call" in run.evaluation.failures

    def test_a_call_whose_stored_result_is_an_error_is_not_graded(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_draft({"status": "error", "message": "bad"})
        run = _run_with(client, _DC05_EXPECTED, max_iterations=2).best
        assert run.graded_failed_attempt_call is None
        assert not run.evaluation.drafted

    @pytest.mark.parametrize(
        "parts",
        [
            [],
            [{"type": "dashboard"}],
            [{"type": "dashboard", "dashboard": None}],
            [{"type": "dashboard", "dashboard": {"title": "  "}}],
        ],
    )
    def test_a_reply_that_shows_no_resolved_dashboard_is_not_credited(self, parts: list[dict]) -> None:
        client = MagicMock()
        client.send_message.return_value = _retried(_chat_result(text=_DRAFT_READY, parts=parts))
        client.list_items.return_value = _lost_draft()
        run = _run_with(client, _DC05_EXPECTED, max_iterations=2).best
        assert run.graded_failed_attempt_call is None
        assert not run.evaluation.drafted

    def test_a_kept_turn_s_own_draft_is_graded_first(self) -> None:
        own = _draft_result(widget_count=2)
        client = MagicMock()
        client.send_message.return_value = _retried(
            _chat_result(tool_calls=[_tool_call("draft_dashboard", own)], parts=[_DC05_PART])
        )
        client.list_items.return_value = _lost_draft(_draft_result(widget_count=9))
        run = _run_with(client, _DC05_EXPECTED).best
        assert run.tool_result == own
        assert run.graded_failed_attempt_call is None

    def test_more_than_one_matching_call_is_not_graded(self) -> None:
        """Two lost drafts under the shown title: the reply cannot say which it shows."""
        later = _draft_result(new_visualization_count=1)
        items = [
            user_item(_QUESTION, "r1"),
            tool_call_item("draft_dashboard", "r1", "c1", title=_DC05_TITLE),
            tool_result_item("r1", "c1", **_draft_result()),
            tool_call_item("draft_dashboard", "r1", "c2", title=_DC05_TITLE),
            tool_result_item("r1", "c2", **later),
            tool_call_item("draft_dashboard", "r1", "c3", title="Returns Overview"),
            tool_result_item("r1", "c3", **_draft_result(widget_count=7)),
            user_item(_QUESTION, "r2"),
        ]
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = items
        run = _run_with(client, _DC05_EXPECTED, max_iterations=1).best
        assert run.graded_failed_attempt_call is None
        assert not run.evaluation.drafted

    def test_one_matching_call_among_others_is_graded(self) -> None:
        items = [
            user_item(_QUESTION, "r1"),
            tool_call_item("draft_dashboard", "r1", "c1", title="Returns Overview"),
            tool_result_item("r1", "c1", **_draft_result(widget_count=7)),
            tool_call_item("draft_dashboard", "r1", "c2", title=_DC05_TITLE),
            tool_result_item("r1", "c2", **_draft_result(new_visualization_count=1)),
            user_item(_QUESTION, "r2"),
        ]
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = items
        assert _run_with(client, _DC05_EXPECTED).best.tool_result == _draft_result(new_visualization_count=1)

    def test_the_graded_call_is_in_the_run_detail(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_draft()
        detail = dashboard_skill_module._run_detail(_run_with(client, _DC05_EXPECTED).best)
        assert detail["graded_failed_attempt_call"] == {"name": "draft_dashboard", "arguments": {"title": _DC05_TITLE}}

    def test_a_run_without_a_graded_call_says_none_in_its_detail(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("draft_dashboard", _draft_result())], parts=[_DC05_PART]
        )
        detail = dashboard_skill_module._run_detail(_run_with(client, _DC05_EXPECTED).best)
        assert detail["graded_failed_attempt_call"] is None

    def test_a_refusal_case_fails_when_a_lost_attempt_drafted_and_the_retry_refuses(self) -> None:
        """No part shown, so nothing is graded, but the agent tried to build the dashboard."""
        client = MagicMock()
        client.send_message.return_value = _retried(_chat_result(text="I can't build a Revenue by Planet dashboard."))
        client.list_items.return_value = _lost_draft()
        expected = {
            "type": "dashboard",
            "expects_dashboard": False,
            "answer_must_not_match_any_turn": [r"\{visualization/"],
        }
        evaluation = _run_with(client, expected).best.evaluation
        assert not evaluation.strict_pass
        assert any("or its reply was lost" in f for f in evaluation.failures)

    def test_an_earlier_answered_message_is_not_read_as_a_lost_attempt(self) -> None:
        """The walk stops at a response of another message: its draft was the agent's answer then."""
        items = [
            user_item("Something else first.", "r0"),
            tool_call_item("draft_dashboard", "r0", "c0", title=_DC05_TITLE),
            tool_result_item("r0", "c0", **_draft_result()),
            reply_item("r0"),
            user_item(_QUESTION, "r2"),
        ]
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = items
        run = _run_with(client, _DC05_EXPECTED, max_iterations=1).best
        assert run.graded_failed_attempt_call is None

    def test_the_walk_back_is_bounded_by_the_last_answer(self) -> None:
        """A message sent again with the same text ("Yes, go ahead.") is no attempt of the turn being read."""
        client = MagicMock()
        first = _chat_result(text="Which date range would you like?")
        first.response_id = "r-first"
        client.send_message.side_effect = [first, _draft_reply()]
        client.list_items.return_value = _lost_draft()
        with patch.object(dashboard_skill_module, "recover_failed_attempts", wraps=recover_failed_attempts) as spy:
            _run_with(client, _DC05_EXPECTED)
        assert [c.kwargs.get("after_response_id") for c in spy.call_args_list] == [None, "r-first"]

    def test_a_partial_result_is_bounded_by_the_answer_before_it(self) -> None:
        """The partial result carries its own response id; the walk back stops at the answer before it."""
        client = MagicMock()
        first = _chat_result(text="Which date range would you like?")
        first.response_id = "r-first"
        partial = _chat_result(text="half")
        partial.response_id = "r-partial"
        partial.failed_attempts = 1
        client.send_message.side_effect = [first, ChatError("gen-ai fell over", partial_result=partial)]
        client.list_items.return_value = _lost_draft()
        with patch.object(dashboard_skill_module, "recover_failed_attempts", wraps=recover_failed_attempts) as spy:
            _run_with(client, _DC05_EXPECTED)
        assert [c.kwargs.get("after_response_id") for c in spy.call_args_list] == [None, "r-first"]

    def test_a_refusal_case_fails_on_a_draft_of_a_lost_attempt(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _draft_reply()
        client.list_items.return_value = _lost_draft()
        expected = {
            "type": "dashboard",
            "expects_dashboard": False,
            "answer_must_not_match_any_turn": [r"\{visualization/"],
        }
        evaluation = _run_with(client, expected).best.evaluation
        assert not evaluation.strict_pass
        assert any("expects no dashboard" in f for f in evaluation.failures)

    def test_no_retry_reads_nothing(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _chat_result(text=_DRAFT_READY, parts=[_DC05_PART])
        _run_with(client, _DC05_EXPECTED, max_iterations=1)
        client.list_items.assert_not_called()


class TestPatchOfALostReply:
    @staticmethod
    def _patch_reply(operations: list[dict] | None = None, *, with_base: bool = True) -> ChatResult:
        parts = [_patch_part(_SWAP_OPERATIONS if operations is None else operations, visualizations=[_ORDER_STATUS])]
        return _editor_turn(
            text="The dashboard change is ready.", parts=[_edit_base_part(), *parts] if with_base else parts
        )

    def test_the_patch_of_a_lost_attempt_is_graded(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _retried(self._patch_reply())
        client.list_items.return_value = _lost_attempt("patch_dashboard", _patch_result())
        run = _run_with(client, _DE01_EXPECTED).best
        assert run.exit_reason is LoopExit.SUCCESS
        assert run.tool_result == _patch_result()
        assert run.graded_failed_attempt_call is not None
        assert run.graded_failed_attempt_call.function_name == "patch_dashboard"
        assert run.patch_part is not None

    def test_a_patch_part_without_its_base_is_matched_too(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _retried(self._patch_reply(with_base=False))
        client.list_items.return_value = _lost_attempt("patch_dashboard", _patch_result())
        assert _run_with(client, _DE01_EXPECTED).best.graded_failed_attempt_call is not None

    def test_a_patch_with_another_operation_count_is_not_graded(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _retried(self._patch_reply(_SWAP_OPERATIONS[:1]))
        client.list_items.return_value = _lost_attempt("patch_dashboard", _patch_result())
        run = _run_with(client, _DE01_EXPECTED, max_iterations=1).best
        assert run.graded_failed_attempt_call is None

    def test_the_base_dashboard_part_alone_does_not_credit_a_patch(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _retried(
            _editor_turn(text="Here is the dashboard as it stands.", parts=[_edit_base_part()])
        )
        client.list_items.return_value = _lost_attempt("patch_dashboard", _patch_result())
        run = _run_with(client, _DE01_EXPECTED, max_iterations=1).best
        assert run.graded_failed_attempt_call is None

    def test_a_patch_part_without_an_operations_list_is_not_credited(self) -> None:
        part = _patch_part(_SWAP_OPERATIONS, visualizations=[_ORDER_STATUS])
        part["patch"]["operations"] = None
        client = MagicMock()
        client.send_message.return_value = _retried(_editor_turn(text="The dashboard change is ready.", parts=[part]))
        # A result counting no operations would match an empty list.
        client.list_items.return_value = _lost_attempt("patch_dashboard", {**_patch_result(), "operation_count": 0})
        run = _run_with(client, _DE01_EXPECTED, max_iterations=1).best
        assert run.graded_failed_attempt_call is None

    def test_a_draft_call_does_not_credit_an_edit(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _retried(self._patch_reply())
        client.list_items.return_value = _lost_draft()
        run = _run_with(client, _DE01_EXPECTED, max_iterations=1).best
        assert run.graded_failed_attempt_call is None
