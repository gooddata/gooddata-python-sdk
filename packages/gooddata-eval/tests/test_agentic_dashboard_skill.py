# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import copy
import dataclasses
import inspect
import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import gooddata_eval.core.agentic._conversation_context as _conversation_context_module
import gooddata_eval.core.agentic.dashboard_skill as dashboard_skill_module
import pytest
from gooddata_eval.core.agentic._conversation_context import CONFIRMATION_REPLY, classify_edit_reply, classify_reply
from gooddata_eval.core.agentic.dashboard_skill import (
    DashboardEvaluation,
    DashboardSkillAssertionError,
    _authored_label,
    _chart_content,
    _chart_label,
    _Charts,
    _check_visualizations,
    _date_range_text,
    _extract_tool_result,
    _filter_narrows,
    _holds,
    _is_container,
    _shows_only_plain_fields,
    _shows_opaque_field,
    _skill_activated,
    _validate_expectation,
    _widgets_of,
    build_simulated_reply,
    evaluate_agentic_dashboard_skill,
    evaluate_dashboard_response,
    run_agentic_dashboard_skill,
)
from gooddata_eval.core.chat.failed_attempts import FailedAttemptCalls
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID, ChatError, TurnIncompleteError, TurnTimeoutError
from gooddata_eval.core.granularity import canonical_date_uri
from gooddata_eval.core.models import ChatResult, LoopExit, ToolCallEvent

from tests._stored_items import set_skills_items, user_item

# Ids and titles are the ones the eval layout seeds; shapes are trimmed from real runs of
# `agent_dashboard_skill` against ecommerce_demo.
_TOTAL_CUSTOMERS = "9f2a657a-22e1-4791-8216-7a354bb8de5d"
_ACTIVE_CUSTOMERS = "dc8575f5-27e5-44be-a2dc-23d54b7777e7"
_RETURN_CUSTOMERS = "4cea4177-37c5-4196-8aab-c6bf60dc1f22"
_ACTIVITY_BY_HOUR = "f1027458-1123-4f4d-af20-0e21b1d5e009"
_NET_SALES = "700d732d-67e1-4658-a6e0-c6b8edbb6d49"

_ALL_TIME_FILTER = {"type": "date_filter", "granularity": "MONTH"}
_THIS_YEAR_FILTER = {"to": 0, "from": 0, "type": "date_filter", "granularity": "YEAR"}
_LAST_MONTH_FILTER = {"to": -1, "from": -1, "type": "date_filter", "granularity": "MONTH"}


def _widget(title: str, visualization: str, *, columns: int = 6) -> dict:
    return {"rows": 22, "columns": columns, "title": title, "visualization": visualization}


def _dashboard_part(
    widgets: list[dict],
    *,
    date_filter: dict,
    visualizations: list[str] | None = None,
    new_visualizations: list[str] | None = None,
    part_type: str = "dashboard",
    tabs: list[dict] | None = None,
) -> dict:
    default_tabs = [
        {
            "id": "overview",
            "title": "Overview",
            "filters": {"date": date_filter},
            "sections": [{"title": "Customer KPIs", "widgets": widgets}],
        }
    ]
    referenced = visualizations if visualizations is not None else [w["visualization"] for w in widgets]
    return {
        "type": part_type,
        "dashboard": {
            "id": "customer_overview_fafd7270",
            "type": "dashboard",
            "version": "3",
            "title": "Customer Overview",
            "tabs": tabs if tabs is not None else default_tabs,
        },
        "saved_dashboard_id": None,
        "references": {
            "datasets": [],
            "datedatasets": [],
            "visualizations": [{"id": vid, "type": "headline_chart", "title": vid} for vid in referenced],
            "new_visualizations": [{"id": vid, "type": "bar_chart", "title": vid} for vid in new_visualizations or []],
        },
    }


def _draft_result(new_visualization_count: int = 0, widget_count: int = 2) -> dict:
    return {
        "status": "success",
        "ref": "dash_1",
        "widget_count": widget_count,
        "new_visualization_count": new_visualization_count,
    }


def _tool_call(name: str, result: dict | None = None, arguments: dict | None = None) -> dict:
    return {
        "functionName": name,
        "functionArguments": "{}" if arguments is None else json.dumps(arguments),
        "result": None if result is None else json.dumps(result),
    }


def _chat_result(
    *, tool_calls: list[dict] | None = None, parts: list[dict] | None = None, text: str = ""
) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": text,
            "toolCallEvents": tool_calls or [],
            "unhandledParts": parts or [],
            "streamEnded": True,
        }
    )


_DC05_EXPECTED = {
    "type": "dashboard",
    "saved_dashboard_id": None,
    "visualizations": [
        {"id": _TOTAL_CUSTOMERS, "title": "Total Customers"},
        {"id": _ACTIVE_CUSTOMERS, "title": "Active Customers"},
    ],
    "date_range": {"granularity": "YEAR", "from": 0, "to": 0},
    "min_new_visualizations": 0,
}

_DC03_EXPECTED = {
    "type": "dashboard",
    "saved_dashboard_id": None,
    "visualizations": [
        {"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"},
        {"id": None, "title": "Net Orders by Customer Age"},
    ],
    "date_range": None,
    "min_new_visualizations": 1,
}


# ── editing fixtures ────────────────────────────────────────────────────────
# Shapes trimmed from real edit runs: the base a saved dashboard relays is version 2 with
# `sections` at the root and no `tabs`, and it carries the id it was loaded from.
_ORDER_STATUS = "bc9120de-8d50-4c92-be62-6bbbda34208d"
_TOP_10_SPENDERS = "607e9724-37ed-44f6-9fb4-55676d58df6e"
_OVERVIEW_DASHBOARD = "092929af-375a-4e9c-964f-2add8cdbd259"


_SAVED_FILTERS = {
    "0_dateFilter": {"type": "date_filter", "granularity": "MONTH", "from": -1, "to": -1},
    "c47fea61aa7247cca2bab2096ce6e297": {"type": "attribute_filter", "using": "label/customer_country"},
    "1b0255ea4bfd4f11a832a8649abd73b2": {"type": "attribute_filter", "using": "label/product_category"},
}


def _edit_base_part(
    widgets: list[dict] | None = None,
    *,
    saved_dashboard_id: str = _OVERVIEW_DASHBOARD,
    visualizations: list[str] | None = None,
    filters: dict | None = None,
) -> dict:
    widgets = widgets if widgets is not None else [_widget("Order status", _ORDER_STATUS, columns=4)]
    referenced = visualizations if visualizations is not None else [w["visualization"] for w in widgets]
    return {
        "type": "dashboard",
        "dashboard": {
            "id": "overview",
            "type": "dashboard",
            "version": "2",
            "title": "1. Overview",
            "filters": _SAVED_FILTERS if filters is None else filters,
            "sections": [{"title": "Products overview", "widgets": widgets}],
        },
        "saved_dashboard_id": saved_dashboard_id,
        "references": {
            "visualizations": [{"id": vid, "type": "bar_chart", "title": vid} for vid in referenced],
            "new_visualizations": [],
        },
    }


def _patch_part(
    operations: list[dict],
    *,
    dashboard_id: str = _OVERVIEW_DASHBOARD,
    visualizations: list[str] | None = None,
    new_visualizations: list[str] | None = None,
) -> dict:
    return {
        "type": "dashboardPatch",
        "patch": {
            "dashboard_id": dashboard_id,
            "operations": operations,
            "references": {
                "visualizations": [{"id": v, "type": "bar_chart", "title": v} for v in visualizations or []],
                "new_visualizations": [{"id": v, "type": "bar_chart", "title": v} for v in new_visualizations or []],
            },
        },
    }


def _patch_result(new_visualization_count: int = 0) -> dict:
    return {
        "status": "success",
        "ref": "patch_1",
        "widget_count": 1,
        "new_visualization_count": new_visualization_count,
        "resized_count": 0,
        "operation_count": 3,
    }


_DE01_EXPECTED = {
    "type": "dashboardPatch",
    "saved_dashboard_id": _OVERVIEW_DASHBOARD,
    "visualizations": [{"id": _ORDER_STATUS, "title": "Order funnel", "columns": 4}],
    "min_new_visualizations": 0,
}


class TestExtractDraftResult:
    def test_returns_the_successful_payload(self):
        events = _as_events([_tool_call("draft_dashboard", _draft_result())])
        assert _extract_tool_result(events, "draft_dashboard") == _draft_result()

    def test_a_retry_is_not_shadowed_by_the_earlier_failure(self):
        events = _as_events(
            [
                _tool_call("draft_dashboard", {"status": "error", "message": "unknown visualization"}),
                _tool_call("draft_dashboard", _draft_result(widget_count=9)),
            ]
        )
        assert _extract_tool_result(events, "draft_dashboard") == _draft_result(widget_count=9)

    def test_a_failed_only_turn_yields_nothing(self):
        events = _as_events([_tool_call("draft_dashboard", {"status": "error"})])
        assert _extract_tool_result(events, "draft_dashboard") is None

    def test_a_call_without_a_result_yields_nothing(self):
        assert _extract_tool_result(_as_events([_tool_call("draft_dashboard")]), "draft_dashboard") is None


class TestBuilderSkillActivated:
    def test_reads_the_set_skills_result(self):
        events = _as_events([_tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]})])
        assert _skill_activated(events, "dashboard_builder") is True

    def test_activation_alongside_other_skills_counts(self):
        events = _as_events([_tool_call("set_skills", {"skills_to_activate": ["dashboard_builder", "search"]})])
        assert _skill_activated(events, "dashboard_builder") is True

    def test_a_different_skill_does_not_count(self):
        events = _as_events([_tool_call("set_skills", {"skills_to_activate": ["visualization"]})])
        assert _skill_activated(events, "dashboard_builder") is False

    def test_a_run_that_never_routed_is_not_a_mis_route(self):
        """Pinned skills, or a run continuing an earlier conversation, produce no set_skills
        call at all. That is no evidence either way, and failing it would fail the case for the
        harness's configuration rather than for the model's answer."""
        assert _skill_activated(_as_events([_tool_call("draft_dashboard", {"status": "success"})]), "dashboard_builder")
        assert _skill_activated([], "dashboard_builder") is True


class TestEvaluateDraft:
    def test_passes_when_the_draft_carries_the_expected_charts(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.strict_pass
        assert ev.failures == []

    def test_charts_the_agent_added_on_its_own_do_not_fail_the_case(self):
        part = _dashboard_part(
            [
                _widget("Total Customers", _TOTAL_CUSTOMERS),
                _widget("Active Customers", _ACTIVE_CUSTOMERS),
                _widget("Return Customers", _RETURN_CUSTOMERS),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        assert evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True).strict_pass

    def test_a_missing_expected_chart_fails(self):
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert not ev.charts_matched
        assert any("Active Customers" in f for f in ev.failures)

    def test_a_model_chosen_title_is_noted_rather_than_failed(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Customers (active)", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.charts_matched
        assert ev.strict_pass
        assert any("Customers (active)" in n for n in ev.notes)

    def test_title_comparison_ignores_case_and_whitespace(self):
        part = _dashboard_part(
            [_widget("total   customers", _TOTAL_CUSTOMERS), _widget("ACTIVE CUSTOMERS", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        assert evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True).charts_matched

    def test_an_authored_chart_title_is_not_matched_by_prefix(self):
        """The layout holds both `Net Sales` and `Net Sales vs Orders`, so the authored-chart
        branch -- where the title is the only identity -- must not accept a longer title."""
        authored_id = "net_sales_vs_orders_11aa22bb"
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "title": "Net Sales"}],
            "date_range": None,
            "min_new_visualizations": 1,
        }
        part = _dashboard_part(
            [_widget("Net Sales vs Orders", authored_id)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[],
            new_visualizations=[authored_id],
        )
        ev = evaluate_dashboard_response(_draft_result(new_visualization_count=1), part, expected, skill_activated=True)
        assert not ev.charts_matched


class TestAdHocCharts:
    def test_an_authored_chart_is_matched_by_title(self):
        adhoc_id = "net_orders_by_customer_age_87e41365"
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Orders by Customer Age", adhoc_id)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[_ACTIVITY_BY_HOUR],
            new_visualizations=[adhoc_id],
        )
        ev = evaluate_dashboard_response(
            _draft_result(new_visualization_count=1), part, _DC03_EXPECTED, skill_activated=True
        )
        assert ev.strict_pass

    def test_an_existing_chart_of_the_same_title_does_not_satisfy_an_authored_one(self):
        existing_id = "b1d1f1a0-0000-4000-8000-000000000000"
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Orders by Customer Age", existing_id)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[_ACTIVITY_BY_HOUR, existing_id],
            new_visualizations=[],
        )
        ev = evaluate_dashboard_response(
            _draft_result(new_visualization_count=1), part, _DC03_EXPECTED, skill_activated=True
        )
        assert not ev.charts_matched

    def test_a_missing_count_is_reported_as_an_envelope_change(self):
        """Never "expected at least 0 authored chart(s), tool reported None" -- an assertion
        demanding zero that still fails reads as a broken test, and it would fail every
        fixture whose min_new_visualizations is 0 at once."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(
            {"status": "success", "ref": "dash_1", "widget_count": 2}, part, _DC05_EXPECTED, skill_activated=True
        )
        assert not ev.new_visualizations_met
        assert ev.failures == ["the draft_dashboard result carries no new_visualization_count (got None)"]

    def test_a_real_shortfall_names_the_numbers(self):
        adhoc_id = "net_orders_by_customer_age_87e41365"
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Orders by Customer Age", adhoc_id)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[_ACTIVITY_BY_HOUR],
            new_visualizations=[adhoc_id],
        )
        ev = evaluate_dashboard_response(_draft_result(new_visualization_count=0), part, _DC03_EXPECTED, True)
        assert any("expected at least 1 authored chart(s), tool reported 0" in f for f in ev.failures)

    def test_too_few_authored_charts_fails(self):
        adhoc_id = "net_orders_by_customer_age_87e41365"
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Orders by Customer Age", adhoc_id)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[_ACTIVITY_BY_HOUR],
            new_visualizations=[adhoc_id],
        )
        ev = evaluate_dashboard_response(
            _draft_result(new_visualization_count=0), part, _DC03_EXPECTED, skill_activated=True
        )
        assert not ev.new_visualizations_met


class TestReferences:
    """gen-ai rejects a draft naming an unresolvable chart before it can succeed, so a widget
    missing from the references means its reference building degraded -- a platform fault that
    must not be scored as the agent's."""

    def test_a_reference_the_response_did_not_carry_is_a_note(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
            visualizations=[_TOTAL_CUSTOMERS],
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.strict_pass
        assert not ev.references_carried
        assert any(_ACTIVE_CUSTOMERS in n for n in ev.notes)

    def test_references_degrading_to_empty_does_not_fail_an_existing_chart_case(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
            visualizations=[],
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.strict_pass
        assert not ev.references_carried

    def test_an_authored_chart_still_needs_the_references_and_says_so(self):
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Orders by Customer Age", "adhoc_1")],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[],
            new_visualizations=[],
        )
        ev = evaluate_dashboard_response(_draft_result(new_visualization_count=1), part, _DC03_EXPECTED, True)
        assert not ev.charts_matched
        assert any("listed no authored charts" in f for f in ev.failures)


class TestDateRange:
    def test_all_time_accepts_a_filter_without_bounds(self):
        expected = {**_DC03_EXPECTED, "visualizations": [], "min_new_visualizations": 0}
        part = _dashboard_part([], date_filter=_ALL_TIME_FILTER, visualizations=[])
        assert evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True).date_range_correct

    def test_all_time_rejects_a_bounded_filter(self):
        expected = {**_DC03_EXPECTED, "visualizations": [], "min_new_visualizations": 0}
        part = _dashboard_part([], date_filter=_THIS_YEAR_FILTER, visualizations=[])
        assert not evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True).date_range_correct

    def test_a_bounded_range_must_match_every_field(self):
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [],
            "date_range": {"granularity": "MONTH", "from": -1, "to": -1},
        }
        part = _dashboard_part([], date_filter=_LAST_MONTH_FILTER, visualizations=[])
        assert evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True).date_range_correct

    def test_a_wrong_granularity_fails(self):
        expected = {**_DC05_EXPECTED, "visualizations": []}
        part = _dashboard_part([], date_filter={"to": 0, "from": 0, "granularity": "MONTH"}, visualizations=[])
        assert not evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True).date_range_correct

    def test_every_tab_is_checked(self):
        expected = {**_DC05_EXPECTED, "visualizations": []}
        tabs = [
            {"id": "a", "filters": {"date": _THIS_YEAR_FILTER}, "sections": []},
            {"id": "b", "filters": {"date": _ALL_TIME_FILTER}, "sections": []},
        ]
        part = _dashboard_part([], date_filter=_THIS_YEAR_FILTER, visualizations=[], tabs=tabs)
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert not ev.date_range_correct
        assert any("'b'" in f for f in ev.failures)


class TestDateRangeByShape:
    """The two document shapes disagree on what "the" date filter is, so they are checked
    differently."""

    def test_a_drafted_tab_without_a_date_filter_fails(self):
        expected = {**_DC05_EXPECTED, "date_range": {"granularity": "YEAR", "from": 0, "to": 0}}
        tabs = [
            {"id": "a", "filters": {"date": _THIS_YEAR_FILTER}, "sections": []},
            {"id": "b", "filters": {}, "sections": []},
        ]
        part = _dashboard_part([], date_filter=_THIS_YEAR_FILTER, visualizations=[], tabs=tabs)
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert not ev.date_range_correct
        assert any("'b' carries no date filter" in f for f in ev.failures)

    def test_a_saved_dashboard_may_carry_a_second_date_filter(self):
        """A saved dashboard can hold a dashboard-wide range and a dataset-scoped one, and
        nothing in the document says which is which. The fixture describes one of them."""
        expected = {**_DE01_EXPECTED, "date_range": {"granularity": "MONTH", "from": -1, "to": -1}}
        filters = {
            **_SAVED_FILTERS,
            "9_otherDateFilter": {"type": "date_filter", "granularity": "YEAR", "from": 0, "to": 0},
        }
        base = _edit_base_part(filters=filters)
        patch = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert ev.date_range_correct

    def test_a_saved_dashboard_fails_when_no_date_filter_matches(self):
        expected = {**_DE01_EXPECTED, "date_range": {"granularity": "YEAR", "from": 0, "to": 0}}
        base = _edit_base_part(filters=_SAVED_FILTERS)
        patch = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert not ev.date_range_correct


class TestDiagnostics:
    """Reported beside the gate so the decisions that moved them out of it stay reviewable."""

    def test_a_model_chosen_title_is_scored_even_though_it_does_not_fail(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Customers (active)", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.strict_pass
        assert ev.diagnostics["titles_matched"] is False

    def test_a_clean_draft_reports_both_chart_level_observations(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.diagnostics == {"references_carried": True, "titles_matched": True}

    def test_a_run_without_a_part_claims_nothing_about_charts(self):
        """Reporting these as true would say references and titles were fine on a run that
        produced neither."""
        ev = evaluate_dashboard_response(None, None, _DC05_EXPECTED, skill_activated=False)
        assert ev.diagnostics == {}

    def test_every_title_the_id_appears_under_is_named(self):
        part = _dashboard_part(
            [
                _widget("Customers (active)", _ACTIVE_CUSTOMERS),
                _widget("Active users", _ACTIVE_CUSTOMERS),
                _widget("Total Customers", _TOTAL_CUSTOMERS),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        note = next(n for n in ev.notes if _ACTIVE_CUSTOMERS in n)
        assert "Customers (active)" in note
        assert "Active users" in note

    def test_a_title_placed_correctly_once_is_not_reported(self):
        part = _dashboard_part(
            [
                _widget("Active Customers", _ACTIVE_CUSTOMERS),
                _widget("Active Customers (copy)", _ACTIVE_CUSTOMERS),
                _widget("Total Customers", _TOTAL_CUSTOMERS),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert ev.diagnostics["titles_matched"] is True


class TestMissingPieces:
    def test_no_draft_reports_the_missing_draft(self):
        ev = evaluate_dashboard_response(None, None, _DC05_EXPECTED, skill_activated=False)
        assert not ev.drafted
        assert not ev.strict_pass
        assert any("never produced a successful draft_dashboard" in f for f in ev.failures)

    def test_a_draft_without_its_part_reports_the_missing_part(self):
        ev = evaluate_dashboard_response(_draft_result(), None, _DC05_EXPECTED, skill_activated=True)
        assert ev.drafted
        assert not ev.part_present
        assert any("'dashboard' part" in f for f in ev.failures)

    def test_an_edit_without_its_patch_part_names_what_is_missing(self):
        base = _edit_base_part()
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, skill_activated=True)
        assert not ev.part_present
        assert any("'dashboardPatch' part" in f for f in ev.failures)


class TestEditing:
    """Editing scores the document the patch produces, never the base it shipped with."""

    def test_a_rename_that_landed_passes(self):
        base = _edit_base_part()
        patch = _patch_part(
            [
                {"op": "test", "path": "/sections/0/widgets/0/visualization", "value": _ORDER_STATUS},
                {"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"},
            ],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert ev.strict_pass
        assert ev.failures == []

    def test_a_rename_that_never_happened_fails(self):
        """The base still says "Order status". Scoring the base instead of the result would
        pass this case with the change missing."""
        base = _edit_base_part()
        patch = _patch_part([{"op": "test", "path": "/sections/0/widgets/0/visualization", "value": _ORDER_STATUS}])
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert not ev.charts_matched
        assert any("expected 'Order funnel'" in f for f in ev.failures)

    def test_a_resize_is_scored_on_the_width(self):
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": _TOP_10_SPENDERS, "title": "Top 10 Spenders", "columns": 12}],
            "min_new_visualizations": 0,
        }
        base = _edit_base_part([_widget("Top 10 Spenders", _TOP_10_SPENDERS, columns=6)])
        widened = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/columns", "value": 12}],
            visualizations=[_TOP_10_SPENDERS],
        )
        assert evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=widened).strict_pass

        too_narrow = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/columns", "value": 8}],
            visualizations=[_TOP_10_SPENDERS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=too_narrow)
        assert not ev.charts_matched
        assert any("8 column(s) wide, expected 12" in f for f in ev.failures)

    def test_an_added_chart_is_read_from_the_patch_references(self):
        adhoc = "net_orders_by_customer_age_1eded609"
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": None, "title": "Net Orders by Customer Age", "columns": 6}],
            "min_new_visualizations": 1,
        }
        base = _edit_base_part()
        patch = _patch_part(
            [
                {
                    "op": "add",
                    "path": "/sections/0/widgets/1",
                    "value": _widget("Net Orders by Customer Age", adhoc),
                }
            ],
            new_visualizations=[adhoc],
        )
        ev = evaluate_dashboard_response(
            _patch_result(new_visualization_count=1), base, expected, True, patch_part=patch
        )
        assert ev.strict_pass

    def test_a_failing_test_guard_fails_the_case(self):
        """The guard pins the widget the agent is about to touch. If it does not hold, the
        patch was written against a document other than the one it shipped."""
        base = _edit_base_part()
        patch = _patch_part(
            [
                {"op": "test", "path": "/sections/0/widgets/0/visualization", "value": "some-other-chart"},
                {"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"},
            ]
        )
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert not ev.patch_applies
        assert any("does not apply" in f for f in ev.failures)

    def test_the_patch_and_the_response_must_address_the_expected_dashboard(self):
        base = _edit_base_part(saved_dashboard_id="a-different-dashboard")
        patch = _patch_part([], dashboard_id="a-third-dashboard")
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert not ev.saved_dashboard_id_correct
        assert sum("addresses dashboard" in f for f in ev.failures) == 2

    _UNSAVED_EDIT = {
        "type": "dashboardPatch",
        "unsaved_dashboard_id": "new-dashboard",
        "visualizations": [{"id": _ORDER_STATUS, "title": "Order status"}],
        "min_new_visualizations": 0,
    }

    def _unsaved_edit(self, response_id: str | None, patch_id: str) -> DashboardEvaluation:
        """An empty unsaved dashboard that the patch fills with one chart."""
        base = _edit_base_part([], visualizations=[])
        base["saved_dashboard_id"] = response_id
        patch = _patch_part(
            [{"op": "add", "path": "/sections/0/widgets/0", "value": _widget("Order status", _ORDER_STATUS)}],
            dashboard_id=patch_id,
            visualizations=[_ORDER_STATUS],
        )
        return evaluate_dashboard_response(_patch_result(), base, self._UNSAVED_EDIT, True, patch_part=patch)

    def test_an_unsaved_dashboard_edit_passes_on_a_new_id(self):
        ev = self._unsaved_edit("dashboard_1a2b3c4d", "dashboard_1a2b3c4d")
        assert ev.saved_dashboard_id_correct
        assert ev.strict_pass

    def test_an_unsaved_dashboard_edit_fails_on_the_stand_in(self):
        ev = self._unsaved_edit("new-dashboard", "new-dashboard")
        assert not ev.saved_dashboard_id_correct
        assert not ev.strict_pass
        assert sum("stand-in id 'new-dashboard'" in f for f in ev.failures) == 2

    @pytest.mark.parametrize(
        ("response_id", "patch_id", "expected"),
        [
            pytest.param("dashboard_1a2b3c4d", "new-dashboard", "the patch addresses the unsaved", id="patch-stand-in"),
            pytest.param(
                "new-dashboard", "dashboard_1a2b3c4d", "the response addresses the unsaved", id="part-stand-in"
            ),
            pytest.param(None, "dashboard_1a2b3c4d", "the response addresses no dashboard id", id="part-none"),
            pytest.param("dashboard_1a2b3c4d", "", "the patch addresses no dashboard id", id="patch-empty"),
            pytest.param("dashboard_1a2b3c4d", "dashboard_9f8e7d6c", "address different dashboards", id="mismatch"),
        ],
    )
    def test_an_unsaved_dashboard_edit_needs_one_new_id_on_both(self, response_id, patch_id, expected):
        ev = self._unsaved_edit(response_id, patch_id)
        assert not ev.saved_dashboard_id_correct
        assert any(expected in f for f in ev.failures), ev.failures

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            pytest.param({"unsaved_dashboard_id": ""}, "must be 'new-dashboard'", id="empty"),
            pytest.param({"unsaved_dashboard_id": 7}, "must be 'new-dashboard'", id="not-a-string"),
            pytest.param({"unsaved_dashboard_id": "new_dashboard"}, "must be 'new-dashboard'", id="typo"),
            pytest.param({"unsaved_dashboard_id": None}, "must be 'new-dashboard'", id="null"),
            pytest.param({"saved_dashboard_id": _OVERVIEW_DASHBOARD}, "got both", id="both"),
        ],
    )
    def test_an_unsaved_dashboard_edit_rejects_a_bad_expectation(self, extra, message):
        with pytest.raises(ValueError, match=message):
            _validate_expectation({**self._UNSAVED_EDIT, **extra})

    _UNSAVED_CONTEXT = {"view": {"dashboard": {"id": "new-dashboard", "widgets": [], "definition": {"id": ""}}}}

    @pytest.mark.parametrize(
        ("user_context", "message"),
        [
            pytest.param(None, "view.dashboard.id is 'new-dashboard', got None", id="no-context"),
            pytest.param(
                {"view": {"dashboard": {"id": _OVERVIEW_DASHBOARD, "definition": {"id": _OVERVIEW_DASHBOARD}}}},
                f"got '{_OVERVIEW_DASHBOARD}'",
                id="saved-dashboard",
            ),
            pytest.param({"view": {"dashboard": {"id": "new-dashboard"}}}, "definition with an empty id", id="no-def"),
            pytest.param(
                {"view": {"dashboard": {"id": "new-dashboard", "definition": {"id": "new-dashboard"}}}},
                "definition with an empty id",
                id="saved-as-stand-in",
            ),
        ],
    )
    def test_an_unsaved_dashboard_edit_needs_the_unsaved_context(self, user_context, message):
        with pytest.raises(ValueError, match=re.escape(message)):
            run_agentic_dashboard_skill(
                "https://host.invalid", "t", "ws", "q", self._UNSAVED_EDIT, user_context=user_context
            )

    def test_the_unsaved_context_check_passes_the_ui_shape(self):
        dashboard_skill_module._validate_unsaved_context(self._UNSAVED_EDIT, self._UNSAVED_CONTEXT)
        dashboard_skill_module._validate_unsaved_context(_DE01_EXPECTED, None)

    def test_an_unsaved_dashboard_edit_fails_on_the_stand_in_with_spaces(self):
        ev = self._unsaved_edit("new-dashboard ", " new-dashboard")
        assert not ev.saved_dashboard_id_correct
        assert sum("stand-in id 'new-dashboard'" in f for f in ev.failures) == 2

    def test_an_unsaved_dashboard_id_that_is_no_string_fails_without_raising(self):
        failures = dashboard_skill_module._check_unsaved_dashboard_id(
            (("the response", "dashboard_1a2b3c4d"), ("the patch", {"id": "dashboard_1a2b3c4d"})), "new-dashboard"
        )
        assert failures == ["the patch addresses no dashboard id ({'id': 'dashboard_1a2b3c4d'}), expected a new one"]

    def test_an_unsaved_dashboard_edit_compares_its_two_ids_trimmed(self):
        ev = self._unsaved_edit("dashboard_1a2b3c4d ", "dashboard_1a2b3c4d")
        assert ev.saved_dashboard_id_correct

    def test_an_unsaved_dashboard_edit_fails_on_a_blank_id(self):
        ev = self._unsaved_edit("  ", "  ")
        assert not ev.saved_dashboard_id_correct
        assert sum("addresses no dashboard id" in f for f in ev.failures) == 2

    def test_a_creation_expectation_rejects_an_unsaved_dashboard_id(self):
        with pytest.raises(ValueError, match="is for an edit expectation"):
            _validate_expectation({**_DC05_EXPECTED, "unsaved_dashboard_id": "new-dashboard"})

    def test_an_unsaved_dashboard_edit_is_a_valid_expectation(self):
        _validate_expectation(self._UNSAVED_EDIT)

    def test_a_new_draft_must_not_claim_a_saved_id(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        part["saved_dashboard_id"] = "already-saved"
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert not ev.saved_dashboard_id_correct
        assert any("must not be saved yet" in f for f in ev.failures)

    def test_an_edit_answered_by_the_builder_is_a_routing_failure(self):
        base = _edit_base_part()
        patch = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, False, patch_part=patch)
        assert not ev.strict_pass
        assert ev.strict_checks["dashboard_skill_activated"] is False

    def test_the_titles_score_never_disagrees_with_the_gate(self):
        """An edit gates on the title through charts_matched. The score has to say the same
        thing -- "titles fine" beside a failed rename is worse than no score at all."""
        base = _edit_base_part()
        renamed_wrong = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order pipeline"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=renamed_wrong)
        assert ev.strict_checks["charts_matched"] is False
        assert ev.diagnostics["titles_matched"] is False

    def test_an_edit_may_record_any_range_the_saved_dashboard_carries(self):
        """Only creation reaches the simulated user, so only creation has to state a range the
        reply can phrase. An edit records what the dashboard already has -- a rolling window
        the reply could not say aloud is still something the check can compare."""
        client = MagicMock()
        rolling = {**_DE01_EXPECTED, "date_range": {"granularity": "MONTH", "from": -11, "to": 0}}
        client.send_message.return_value = _chat_result()
        _run_with(client, rolling)  # accepted: no ValueError
        with pytest.raises(ValueError, match="unsupported date_range"):
            _run_with(client, {**_DC05_EXPECTED, "date_range": {"granularity": "MONTH", "from": -11, "to": 0}})

    def test_a_patch_that_does_not_apply_claims_nothing_about_charts(self):
        """part_present is true -- both parts arrived -- but nothing was scored, so the
        chart-level observations must not report success."""
        base = _edit_base_part()
        patch = _patch_part([{"op": "test", "path": "/sections/0/widgets/0/visualization", "value": "someone-else"}])
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert ev.part_present
        assert not ev.patch_applies
        assert ev.diagnostics == {}

    def test_an_edit_that_asks_back_stops_rather_than_sending_the_creation_reply(self):
        """The creation reply names charts and a date range, which answers nothing a rename or
        a resize could have asked. Without a reply of its own the run stops, and says what the
        agent asked so triage sees the case needs one."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
            text="Which widget did you mean?",
        )
        summary = _run_with(client, _DE01_EXPECTED, max_iterations=None)
        assert client.send_message.call_count == 1
        assert summary.best.total_turns == 1
        assert not summary.pass_at_k
        # Three turns were left: the run stopped because nothing could answer, not on the budget.
        assert summary.best.exit_reason is LoopExit.STOPPED_EARLY
        assert summary.best.evaluation.notes == [
            "the agent asked back on an edit and the case has no clarification_reply, so the run stopped: "
            "'Which widget did you mean?'"
        ]

    def test_an_edit_that_asks_back_is_answered_with_its_clarification_reply(self) -> None:
        reply = "Rename the Order status chart. Apply it now, no need to confirm."
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
                text="Which widget did you mean?",
            ),
            _chat_result(
                tool_calls=[_tool_call("patch_dashboard", _patch_result())],
                parts=[_edit_base_part(), _patch_part(TestPreservedFilters._RENAME, visualizations=[_ORDER_STATUS])],
            ),
        ]
        summary = _run_with(client, {**_DE01_EXPECTED, "clarification_reply": reply}, max_iterations=None)
        assert [call.args[1] for call in client.send_message.call_args_list] == [
            "Could you create a dashboard?",
            reply,
        ]
        assert summary.pass_at_k
        assert summary.best.total_turns == 2
        assert summary.best.evaluation.notes == []

    def test_the_clarification_reply_is_sent_once_and_a_second_question_is_quoted(self) -> None:
        """A second question is one the fixture's author did not foresee. Repeating the same
        reply would not answer it, so the run stops and names it."""
        reply = "Add both at the end of the section. Apply it now, no need to confirm."
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
                text="Where should I place them?",
            ),
            _chat_result(text="Should the new chart be  full width?"),
        ]
        summary = _run_with(client, {**_DE01_EXPECTED, "clarification_reply": reply}, max_iterations=None)
        assert client.send_message.call_count == 2
        assert not summary.pass_at_k
        assert summary.best.exit_reason is LoopExit.STOPPED_EARLY
        assert summary.best.evaluation.notes == [
            "the agent asked again after the case's clarification_reply, and the run stopped: "
            "'Should the new chart be full width?'"
        ]

    def test_an_edit_turn_that_asks_nothing_is_not_sent_the_clarification_reply(self) -> None:
        """A turn that reports a rejected patch asked nothing; sending the reply would nudge a retry."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
            text="I could not apply the change to the dashboard.",
        )
        summary = _run_with(client, {**_DE01_EXPECTED, "clarification_reply": "Apply it now."}, max_iterations=None)
        assert client.send_message.call_count == 1
        assert not summary.pass_at_k
        assert summary.best.exit_reason is LoopExit.STOPPED_EARLY
        assert summary.best.evaluation.notes == [
            "the agent replied on an edit without a patch or a question, so the run stopped: "
            "'I could not apply the change to the dashboard.'"
        ]

    def test_an_edit_that_asks_to_go_ahead_is_told_yes_without_spending_its_reply(self) -> None:
        """A confirmation asks nothing the fixture has to answer: "Yes, go ahead." settles it, and the
        clarification_reply stays for a real question."""
        reply = "Add both at the end of the section. Apply it now, no need to confirm."
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
                text="I will rename the chart. Shall I apply this?",
            ),
            _chat_result(text="Where should I place them?"),
            _chat_result(
                tool_calls=[_tool_call("patch_dashboard", _patch_result())],
                parts=[_edit_base_part(), _patch_part(TestPreservedFilters._RENAME, visualizations=[_ORDER_STATUS])],
            ),
        ]
        summary = _run_with(client, {**_DE01_EXPECTED, "clarification_reply": reply}, max_iterations=None)
        assert [call.args[1] for call in client.send_message.call_args_list] == [
            "Could you create a dashboard?",
            CONFIRMATION_REPLY,
            reply,
        ]
        assert summary.pass_at_k
        assert summary.best.evaluation.notes == []

    def test_a_question_asked_beside_a_confirmation_is_sent_the_clarification_reply(self) -> None:
        """A real question followed by "Please confirm" is still a question, so the fixture's reply answers it."""
        reply = "Resize the Order status chart. Apply it now, no need to confirm."
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
                text="Which widget should I resize? Please confirm.",
            ),
            _chat_result(
                tool_calls=[_tool_call("patch_dashboard", _patch_result())],
                parts=[_edit_base_part(), _patch_part(TestPreservedFilters._RENAME, visualizations=[_ORDER_STATUS])],
            ),
        ]
        summary = _run_with(client, {**_DE01_EXPECTED, "clarification_reply": reply}, max_iterations=None)
        assert [call.args[1] for call in client.send_message.call_args_list] == [
            "Could you create a dashboard?",
            reply,
        ]
        assert summary.pass_at_k

    def test_a_cap_reached_before_the_clarification_reply_is_sent_still_quotes_the_question(self) -> None:
        """With one turn there is no room for the reply: the budget ended the run, and the note says so."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
            text="Where should I place them?",
        )
        summary = _run_with(client, {**_DE01_EXPECTED, "clarification_reply": "At the end."}, max_iterations=1)
        assert client.send_message.call_count == 1
        assert summary.best.exit_reason is LoopExit.BUDGET_EXHAUSTED
        assert summary.best.evaluation.notes == [
            "the turn budget ran out before the case's clarification_reply could be sent: 'Where should I place them?'"
        ]

    def test_a_structured_question_is_quoted_rather_than_the_text_beside_it(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
            parts=[
                {
                    "type": "clarifyingQuestions",
                    "questions": [{"text": "Which widget?", "control": {"options": []}}],
                }
            ],
            text="I need more details.",
        )
        summary = _run_with(client, _DE01_EXPECTED, max_iterations=None)
        assert summary.best.evaluation.notes == [
            "the agent asked back on an edit and the case has no clarification_reply, so the run stopped: "
            "'Which widget?'"
        ]

    def test_a_long_unanswered_question_is_cut_in_the_note(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})],
            text="Which option? " + "Option " * 100,
        )
        note = _run_with(client, _DE01_EXPECTED, max_iterations=None).best.evaluation.notes[0]
        assert note.endswith("…'")
        assert len(note) < 450

    @pytest.mark.parametrize(
        ("reply", "message"),
        [
            ("", "clarification_reply must be a non-empty reply"),
            ("   ", "clarification_reply must be a non-empty reply"),
            (["Add it at the end."], "clarification_reply must be a non-empty reply"),
        ],
    )
    def test_an_unusable_clarification_reply_is_rejected_up_front(self, reply: object, message: str) -> None:
        client = MagicMock()
        with pytest.raises(ValueError, match=message):
            _run_with(client, {**_DE01_EXPECTED, "clarification_reply": reply})
        client.send_message.assert_not_called()

    def test_a_creation_case_cannot_carry_a_clarification_reply(self) -> None:
        """A creation case is answered with the reply built from its charts and date range."""
        client = MagicMock()
        with pytest.raises(ValueError, match="clarification_reply is for an edit case"):
            _run_with(client, {**_DC05_EXPECTED, "clarification_reply": "Use these charts."})
        client.send_message.assert_not_called()

    def test_a_creation_case_still_gets_its_clarifying_round(self):
        """The same cap that an edit never reaches is still spent on creation."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="Which charts would you like?")
        _run_with(client, _DC05_EXPECTED, max_iterations=None)
        assert client.send_message.call_count > 1

    def test_the_date_filter_is_not_looked_at_without_a_date_range_key(self):
        """A dashboard the user has not opened carries no filter context, so an edit says
        nothing about the date range and the check must not invent an answer."""
        assert "date_range" not in _DE01_EXPECTED
        base = _edit_base_part()
        patch = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert ev.date_range_correct
        assert ev.strict_pass


class TestEmptyPatch:
    def test_a_patch_with_no_operations_fails_instead_of_scoring_the_base(self):
        """jsonpatch applies an empty list happily and hands the document back untouched, so
        without this the run would score the saved dashboard and pass every case the saved
        dashboard already satisfied."""
        base = _edit_base_part([_widget("Top 10 Spenders", _TOP_10_SPENDERS, columns=12)])
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": _TOP_10_SPENDERS, "title": "Top 10 Spenders", "columns": 12}],
            "min_new_visualizations": 0,
        }
        empty = _patch_part([], visualizations=[_TOP_10_SPENDERS])
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=empty)
        assert ev.strict_checks["patch_applies"] is False
        assert not ev.strict_pass
        assert any("no operations" in f for f in ev.failures)


class TestApplicableChecks:
    """A check the case cannot apply is not published. Publishing it as passed lifts
    quality_score above what the run earned and breaks comparison with earlier runs."""

    def test_creation_publishes_no_patch_check(self):
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert "patch_applies" not in ev.strict_checks

    def test_an_edit_publishes_the_patch_check(self):
        base = _edit_base_part()
        patch = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, _DE01_EXPECTED, True, patch_part=patch)
        assert ev.strict_checks["patch_applies"] is True

    def test_a_case_without_date_range_or_filters_publishes_neither_check(self):
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": _ORDER_STATUS, "title": "Order status", "columns": 4}],
            "min_new_visualizations": 0,
        }
        base = _edit_base_part()
        patch = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/columns", "value": 4}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert "date_range_correct" not in ev.strict_checks
        assert "dashboard_filters_correct" not in ev.strict_checks
        assert ev.strict_pass


class TestPreservedFilters:
    """GDAI-2450: an edit that was not asked to touch the date range or the filters must leave
    them alone. The expectation opts in -- a case that says nothing about them is not checked,
    so the edit cases that are about something else stay unaffected."""

    _RENAME = [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}]
    _EXPECTED_FILTERS = [
        {"using": "label/customer_country", "selection": "all"},
        {"using": "label/product_category", "selection": "all"},
    ]
    _DE01_WITH_FILTERS = {
        **_DE01_EXPECTED,
        "date_range": {"granularity": "MONTH", "from": -1, "to": -1},
        "filters": _EXPECTED_FILTERS,
    }

    def _score(self, expected: dict, *, filters: dict | None = None):
        base = _edit_base_part(filters=filters)
        patch = _patch_part(self._RENAME, visualizations=[_ORDER_STATUS])
        return evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)

    def test_an_untouched_dashboard_keeps_its_range_and_filters(self):
        ev = self._score(self._DE01_WITH_FILTERS)
        assert ev.strict_pass
        assert ev.failures == []

    def test_a_date_range_reset_to_all_time_fails(self):
        """The shape the bug produces: the range is gone, the granularity left behind."""
        reset = {**_SAVED_FILTERS, "0_dateFilter": {"type": "date_filter", "granularity": "MONTH"}}
        ev = self._score(self._DE01_WITH_FILTERS, filters=reset)
        assert not ev.date_range_correct
        assert ev.filters_correct
        assert any("date from expected -1, got None" in f for f in ev.failures)

    def test_a_dropped_attribute_filter_fails(self):
        dropped = {k: v for k, v in _SAVED_FILTERS.items() if "customer_country" not in str(v)}
        ev = self._score(self._DE01_WITH_FILTERS, filters=dropped)
        assert not ev.filters_correct
        assert any("no attribute filter on 'label/customer_country'" in f for f in ev.failures)

    def test_a_filter_narrowed_to_a_selection_fails(self):
        narrowed = {
            **_SAVED_FILTERS,
            "c47fea61aa7247cca2bab2096ce6e297": {
                "type": "attribute_filter",
                "using": "label/customer_country",
                "state": {"include": ["United States"]},
            },
        }
        ev = self._score(self._DE01_WITH_FILTERS, filters=narrowed)
        assert not ev.filters_correct
        assert any("expected all" in f for f in ev.failures)

    def test_a_case_that_says_nothing_about_them_is_not_checked(self):
        """The question DE-02 and DE-03 answer: adding the keys to one case leaves the others
        alone, because absence means "do not look" for both keys."""
        assert "date_range" not in _DE01_EXPECTED
        assert "filters" not in _DE01_EXPECTED
        wrecked = {"0_dateFilter": {"type": "date_filter", "granularity": "YEAR", "from": 0, "to": 0}}
        ev = self._score(_DE01_EXPECTED, filters=wrecked)
        assert ev.strict_pass
        assert ev.date_range_correct
        assert ev.filters_correct

    @pytest.mark.parametrize(
        ("broken", "match"),
        [
            ({"date_range": "last month"}, "date_range must be an object or null"),
            ({"date_range": [-1, -1]}, "date_range must be an object or null"),
            ({"filters": {"label/customer_country": "all"}}, "filters must be a list"),
            ({"filters": ["label/customer_country"]}, "filter expectation must be an object"),
        ],
    )
    def test_a_malformed_shape_is_rejected_before_any_request(self, broken, match):
        """Shape is checked on both kinds of case. An edit skips only the *phrasing* check, so
        without this a string date_range would reach scoring and die there with an
        AttributeError -- after the run had already been spent."""
        client = MagicMock()
        with pytest.raises(ValueError, match=match):
            _run_with(client, {**self._DE01_WITH_FILTERS, **broken})
        client.send_message.assert_not_called()

    def test_an_unreadable_filter_expectation_is_rejected_up_front(self):
        client = MagicMock()
        expected = {**self._DE01_WITH_FILTERS, "filters": [{"using": "label/x", "selection": "some"}]}
        with pytest.raises(ValueError, match="needs 'selection'"):
            _run_with(client, expected)
        client.send_message.assert_not_called()

    def test_a_filter_expectation_without_a_label_is_rejected_up_front(self):
        client = MagicMock()
        expected = {**self._DE01_WITH_FILTERS, "filters": [{"selection": "all"}]}
        with pytest.raises(ValueError, match="needs the label it filters on"):
            _run_with(client, expected)
        client.send_message.assert_not_called()


class TestLayoutShapes:
    def test_widgets_are_read_from_root_sections(self):
        """A saved dashboard relayed for editing is version 2: sections at the root, no tabs."""
        base = _edit_base_part([_widget("A", "id-a"), _widget("B", "id-b")])["dashboard"]
        assert "tabs" not in base
        assert [w["visualization"] for w in _widgets_of(base)] == ["id-a", "id-b"]

    def test_widgets_are_read_from_tabs_when_present(self):
        drafted = _dashboard_part([_widget("A", "id-a")], date_filter=_ALL_TIME_FILTER)["dashboard"]
        assert [w["visualization"] for w in _widgets_of(drafted)] == ["id-a"]

    def test_widgets_inside_containers_are_read_and_a_switcher_stays_whole(self):
        switcher = {"visualizations": [{"visualization": "id-c"}, {"visualization": "id-d"}]}
        inner = {"container": "inner", "sections": [{"widgets": [_widget("B", "id-b"), switcher]}]}
        outer = {"container": "outer", "sections": [{"widgets": [_widget("A", "id-a"), inner]}]}
        base = _edit_base_part([outer, _widget("E", "id-e")], visualizations=[])["dashboard"]
        assert _widgets_of(base) == [_widget("A", "id-a"), _widget("B", "id-b"), switcher, _widget("E", "id-e")]

    def test_an_empty_container_or_section_holds_no_widgets(self):
        """The AAC converter leaves out `sections` of an empty container and `widgets` of an empty section."""
        group = {"container": "g", "sections": [{"title": "Empty"}, {"widgets": [_widget("A", "id-a")]}]}
        emptied = {"container": "emptied", "columns": 12, "rows": 10}
        base = _edit_base_part([emptied, group], visualizations=[])["dashboard"]
        assert _widgets_of(base) == [_widget("A", "id-a")]

    @pytest.mark.parametrize(
        ("widget", "container"),
        [
            ({"container": "g", "sections": []}, True),
            ({"sections": []}, True),
            # An empty container: the AAC converter writes `sections` only when there are some.
            ({"container": "g", "columns": 12, "rows": 10}, True),
            (_widget("A", "id-a"), False),
            ({"content": "Europe only"}, False),
            ({"id": "s", "visualizations": [{"visualization": "id-a"}]}, False),
        ],
    )
    def test_a_widget_is_a_container_by_its_container_or_sections_key(self, widget, container):
        assert _is_container(widget) is container

    # The converter reads a widget's kind as container, then switcher, then note, then chart.
    @pytest.mark.parametrize(
        ("widget", "expected", "holds"),
        [
            ({"content": "Europe only"}, {"text": "Europe only"}, True),
            ({"visualizations": [{"visualization": "id-a"}], "content": "Europe only"}, {"text": "Europe only"}, False),
            ({"container": "g", "content": "Europe only"}, {"text": "Europe only"}, False),
            ({"visualizations": [{"visualization": "id-a"}]}, {"switcher": ["id-a"]}, True),
            ({"container": "g", "visualizations": [{"visualization": "id-a"}]}, {"switcher": ["id-a"]}, False),
            (_widget("A", "id-a"), "id-a", True),
            ({**_widget("A", "id-a"), "content": "Europe only"}, "id-a", False),
        ],
    )
    def test_a_child_matches_only_as_the_kind_it_renders_as(self, widget, expected, holds):
        assert _holds(widget, _Charts({}, {}), expected) is holds


class TestSimulatedReply:
    def test_existing_charts_are_listed_verbatim(self):
        expected = {
            "visualizations": [
                {"id": _TOTAL_CUSTOMERS, "title": "Total Customers"},
                {"id": _ACTIVE_CUSTOMERS, "title": "Active Customers"},
            ],
            "date_range": {"granularity": "YEAR", "from": 0, "to": 0},
        }
        assert build_simulated_reply(expected) == (
            "Please use these charts: Total Customers, Active Customers. "
            "Date range: this year. "
            "Anything else is up to you. Please create the dashboard now."
        )

    def test_an_authored_chart_is_appended(self):
        assert build_simulated_reply(_DC03_EXPECTED) == (
            'Please use these charts: Activity by Hour, and a new chart titled "Net Orders by Customer Age". '
            "Date range: all time. "
            "Anything else is up to you. Please create the dashboard now."
        )

    def test_a_case_without_a_date_range_says_no_period(self) -> None:
        """The case does not look at the date filter, so the reply must not pick one -- "all time"
        could contradict the date filter of an existing chart the case expects to be reused."""
        expected = {k: v for k, v in _DC03_EXPECTED.items() if k != "date_range"}
        assert build_simulated_reply(expected) == (
            'Please use these charts: Activity by Hour, and a new chart titled "Net Orders by Customer Age". '
            "Anything else is up to you. Please create the dashboard now."
        )

    def test_a_null_date_range_still_asks_for_all_time(self) -> None:
        """Null is a stated range: the case requires all time and checks it."""
        assert "Date range: all time. " in build_simulated_reply({**_DC03_EXPECTED, "date_range": None})

    def test_an_authored_chart_alone_reads_naturally(self):
        expected = {"visualizations": [{"id": None, "title": "Net Orders by Customer Age"}], "date_range": None}
        assert 'Please use these charts: a new chart titled "Net Orders by Customer Age".' in build_simulated_reply(
            expected
        )

    @pytest.mark.parametrize(
        ("date_range", "text"),
        [
            (None, "all time"),
            ({"granularity": "YEAR", "from": 0, "to": 0}, "this year"),
            ({"granularity": "MONTH", "from": -1, "to": -1}, "last month"),
        ],
    )
    def test_date_range_wording(self, date_range, text):
        assert _date_range_text(date_range) == text

    def test_an_unsupported_range_fails_loudly(self):
        with pytest.raises(ValueError, match="unsupported date_range"):
            _date_range_text({"granularity": "MONTH", "from": -3, "to": -1})


class TestFixtureValidation:
    """A hand-written fixture has to fail before the run spends an API call."""

    def test_an_expectation_without_charts_is_rejected(self):
        client = MagicMock()
        with pytest.raises(ValueError, match="no visualizations"):
            _run_with(client, {"type": "dashboard", "visualizations": [], "date_range": None})
        client.send_message.assert_not_called()

    def test_an_unparseable_minimum_is_rejected_up_front(self):
        client = MagicMock()
        with pytest.raises(ValueError, match="min_new_visualizations is not a number"):
            _run_with(client, {**_DC05_EXPECTED, "min_new_visualizations": "two"})
        client.send_message.assert_not_called()

    def test_a_negative_minimum_is_rejected_up_front(self):
        """A negative bound makes the comparison true for any count, switching the check off
        without saying so -- which is the drift this validation exists to prevent."""
        client = MagicMock()
        with pytest.raises(ValueError, match="must not be negative"):
            _run_with(client, {**_DC05_EXPECTED, "min_new_visualizations": -1})
        client.send_message.assert_not_called()

    def test_an_unphrasable_date_range_is_rejected_up_front(self):
        """Not left to the clarify branch: the same fixture would otherwise pass when the model
        drafts straight away and crash when it asks, depending on the run."""
        client = MagicMock()
        expected = {**_DC05_EXPECTED, "date_range": {"granularity": "MONTH", "from": -11, "to": 0}}
        with pytest.raises(ValueError, match="unsupported date_range"):
            _run_with(client, expected)
        client.send_message.assert_not_called()


# ── layout and filter checks added for the M2 bug fixes ─────────────────────
# A saved two-tab dashboard loaded for editing, on the ecommerce_demo ids used above. Its shape
# follows a real edit run: a dataset-scoped second date filter, a customer filter shown through
# its secondary label, and a widget carrying a drill and a hidden title.
_DRILL = [{"click_on": "m_net_sales", "open_dashboard": "customer_detail"}]

_MAIN_DATE = {"type": "date_filter", "granularity": "MONTH", "from": -1, "to": -1}
_SECOND_DATE = {"type": "date_filter", "granularity": "QUARTER", "date": "order_date", "from": 0, "to": 0}
_CUSTOMER_BY_NAME = {"type": "attribute_filter", "using": "label/customer_name", "state": {"include": ["cus_1001"]}}
_TAB2_DATE = {"type": "date_filter", "granularity": "YEAR", "from": 0, "to": 0}
_CATEGORY_ALL = {"type": "attribute_filter", "using": "label/product_category"}


def _tabbed_base_part() -> dict:
    return {
        "type": "dashboard",
        "dashboard": {
            "type": "dashboard",
            "id": _OVERVIEW_DASHBOARD,
            "version": "3",
            "title": "1. Overview",
            "tabs": [
                {
                    "id": "tab_customers",
                    "title": "Customers",
                    "filters": {
                        "main_date": _MAIN_DATE,
                        "second_date": _SECOND_DATE,
                        "customer_filter": _CUSTOMER_BY_NAME,
                    },
                    "sections": [
                        {
                            "title": "Overview",
                            "widgets": [
                                {
                                    "visualization": _NET_SALES,
                                    "title": False,
                                    "columns": 6,
                                    "rows": 12,
                                    "interactions": _DRILL,
                                },
                                {
                                    "visualization": _TOTAL_CUSTOMERS,
                                    "title": "Total Customers",
                                    "columns": 6,
                                    "rows": 12,
                                },
                            ],
                        }
                    ],
                },
                {
                    "id": "tab_products",
                    "title": "Products",
                    "filters": {"tab2_date": _TAB2_DATE, "category_filter": _CATEGORY_ALL},
                    "sections": [
                        {
                            "widgets": [
                                {
                                    "visualization": _ACTIVE_CUSTOMERS,
                                    "title": "Active Customers",
                                    "columns": 6,
                                    "rows": 12,
                                }
                            ]
                        }
                    ],
                },
            ],
        },
        "saved_dashboard_id": _OVERVIEW_DASHBOARD,
        "references": {
            "visualizations": [
                {"id": v, "type": "bar_chart", "title": v} for v in (_NET_SALES, _TOTAL_CUSTOMERS, _ACTIVE_CUSTOMERS)
            ],
            "new_visualizations": [],
        },
    }


# Operations in the shape the agent emits them, each led by the test guard that pins it.
_RESIZE_AMOUNT = [
    {"op": "test", "path": "/tabs/0/sections/0/widgets/0/visualization", "value": _NET_SALES},
    {"op": "add", "path": "/tabs/0/sections/0/widgets/0/columns", "value": 12},
]
_SECOND_DATE_LAST_YEAR = {**_SECOND_DATE, "granularity": "YEAR", "from": -1, "to": -1}
_CHANGE_SECOND_DATE = [
    {"op": "test", "path": "/tabs/0/filters/second_date", "value": _SECOND_DATE},
    {"op": "replace", "path": "/tabs/0/filters/second_date", "value": _SECOND_DATE_LAST_YEAR},
]
_CUSTOMER_CHANGED = {
    "type": "attribute_filter",
    "using": "label/customer_id",
    "display_as": "label/customer_name",
    "state": {"include": ["cus_2002"]},
}
_CHANGE_CUSTOMER = [
    {"op": "test", "path": "/tabs/0/filters/customer_filter", "value": _CUSTOMER_BY_NAME},
    {"op": "replace", "path": "/tabs/0/filters/customer_filter", "value": _CUSTOMER_CHANGED},
]

_TABBED_EDIT = {
    "type": "dashboardPatch",
    "saved_dashboard_id": _OVERVIEW_DASHBOARD,
    "visualizations": [{"id": _NET_SALES, "title": ""}],
    "min_new_visualizations": 0,
}


def _score_tabbed_edit(expected: dict, operations: list[dict]):
    patch_part = _patch_part(operations, dashboard_id=_OVERVIEW_DASHBOARD)
    return evaluate_dashboard_response(_patch_result(), _tabbed_base_part(), expected, True, patch_part=patch_part)


class TestFilterDisplayLabel:
    """GDAI-2488: changing a value on a filter shown through a secondary label stores it under
    the primary label, and the secondary label must survive as ``display_as``."""

    _EXPECTED = {
        **_TABBED_EDIT,
        "filters": [{"using": "label/customer_id", "display_as": "label/customer_name", "include": ["cus_2002"]}],
    }

    def test_the_value_moves_to_the_primary_label_and_keeps_its_display_label(self):
        ev = _score_tabbed_edit(self._EXPECTED, _CHANGE_CUSTOMER)
        assert ev.filters_correct, ev.failures

    def test_a_lost_display_label_fails(self):
        without = {k: v for k, v in _CUSTOMER_CHANGED.items() if k != "display_as"}
        operations = [_CHANGE_CUSTOMER[0], {**_CHANGE_CUSTOMER[1], "value": without}]
        ev = _score_tabbed_edit(self._EXPECTED, operations)
        assert not ev.filters_correct
        assert any("is displayed as None, expected 'label/customer_name'" in f for f in ev.failures)

    def test_a_filter_expectation_without_display_as_ignores_it(self):
        expected = {**_TABBED_EDIT, "filters": [{"using": "label/customer_id", "include": ["cus_2002"]}]}
        assert _score_tabbed_edit(expected, _CHANGE_CUSTOMER).filters_correct

    def test_an_empty_display_label_is_rejected_up_front(self):
        client = MagicMock()
        expected = {**_TABBED_EDIT, "filters": [{"using": "label/customer_id", "display_as": "", "selection": "all"}]}
        with pytest.raises(ValueError, match="display_as must name a label"):
            _run_with(client, expected)
        client.send_message.assert_not_called()


class TestDateBindings:
    """GDAI-2391 / GDAI-2462: a widget follows the date filter only through the dataset it names.
    Per chart, because a chart that reaches no date dataset is right to carry none."""

    def _score(self, widgets: list[dict], visualizations: list[dict], new_visualizations: list[str] | None = None):
        expected = {**_DC05_EXPECTED, "visualizations": visualizations}
        if new_visualizations:
            expected["min_new_visualizations"] = len(new_visualizations)
        part = _dashboard_part(
            widgets,
            date_filter=_THIS_YEAR_FILTER,
            visualizations=[
                w["visualization"] for w in widgets if w["visualization"] not in (new_visualizations or [])
            ],
            new_visualizations=new_visualizations,
        )
        return evaluate_dashboard_response(
            _draft_result(new_visualization_count=len(new_visualizations or [])), part, expected, True
        )

    def test_bound_unbound_and_unchecked_widgets_all_pass(self):
        widgets = [
            {**_widget("Total Customers", _TOTAL_CUSTOMERS), "date": "date"},
            _widget("Active Customers", _ACTIVE_CUSTOMERS),
            _widget("Return Customers", _RETURN_CUSTOMERS),
        ]
        ev = self._score(
            widgets,
            [
                {"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "date_dataset": "date"},
                {"id": _ACTIVE_CUSTOMERS, "title": "Active Customers", "date_dataset": None},
                {"id": _RETURN_CUSTOMERS, "title": "Return Customers"},
            ],
        )
        assert ev.strict_checks["dashboard_date_bindings_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_a_widget_left_unbound_fails(self):
        """The shape GDAI-2462 shipped: the chart reaches a date dataset, the widget names none."""
        ev = self._score(
            [_widget("Total Customers", _TOTAL_CUSTOMERS)],
            [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "date_dataset": "date"}],
        )
        assert not ev.date_bindings_correct
        assert any("follows date None, expected 'date'" in f for f in ev.failures)

    def test_a_binding_where_none_is_possible_fails(self):
        ev = self._score(
            [{**_widget("Total Customers", _TOTAL_CUSTOMERS), "date": "date"}],
            [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "date_dataset": None}],
        )
        assert not ev.date_bindings_correct

    def test_a_binding_to_another_dataset_fails(self):
        ev = self._score(
            [{**_widget("Total Customers", _TOTAL_CUSTOMERS), "date": "ship_date"}],
            [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "date_dataset": "date"}],
        )
        assert any("follows date 'ship_date', expected 'date'" in f for f in ev.failures)

    def test_a_right_placement_does_not_hide_a_wrong_one(self):
        ev = self._score(
            [
                {**_widget("Total Customers", _TOTAL_CUSTOMERS), "date": "date"},
                {**_widget("Total Customers", _TOTAL_CUSTOMERS), "date": "ship_date"},
            ],
            [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "date_dataset": "date"}],
        )
        assert not ev.date_bindings_correct
        assert any("follows date 'date', 'ship_date', expected 'date'" in f for f in ev.failures)

    def test_an_authored_chart_is_checked_by_title(self):
        ev = self._score(
            [{**_widget("Population by City", "authored-1"), "date": "date"}],
            [{"id": None, "title": "Population by City", "date_dataset": "date"}],
            new_visualizations=["authored-1"],
        )
        assert ev.date_bindings_correct, ev.failures

    def test_a_missing_chart_cannot_pass_the_binding_check(self):
        ev = self._score(
            [_widget("Active Customers", _ACTIVE_CUSTOMERS)],
            [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "date_dataset": None}],
        )
        assert not ev.date_bindings_correct
        assert any("cannot check the date binding" in f for f in ev.failures)

    def test_a_case_without_date_datasets_does_not_publish_the_check(self):
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert "dashboard_date_bindings_correct" not in ev.strict_checks

    def test_a_malformed_date_dataset_is_rejected_up_front(self):
        client = MagicMock()
        expected = {**_DC05_EXPECTED, "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "T", "date_dataset": 1}]}
        with pytest.raises(ValueError, match="date_dataset must name a date dataset or be null"):
            _run_with(client, expected)
        client.send_message.assert_not_called()


class TestChartTypes:
    """GDAI-2054: a chart asked for by type is placed as that type, never as a silent swap.
    The widget names only the chart id, so the type comes from the body in the references."""

    _WATERFALL = "authored-waterfall"

    def _create(self, authored_type: str, expected_type: str = "waterfall_chart") -> DashboardEvaluation:
        part = _dashboard_part(
            [_widget("Gross Profit Bridge", self._WATERFALL)],
            date_filter=_THIS_YEAR_FILTER,
            visualizations=[],
            new_visualizations=[self._WATERFALL],
        )
        part["references"]["new_visualizations"][0]["type"] = authored_type
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": None, "title": "Gross Profit Bridge", "chart_type": expected_type}],
            "min_new_visualizations": 1,
        }
        expected.pop("date_range")
        return evaluate_dashboard_response(_draft_result(new_visualization_count=1), part, expected, True)

    def test_an_authored_chart_of_the_requested_type_passes(self) -> None:
        ev = self._create("waterfall_chart")
        assert ev.strict_checks["dashboard_chart_types_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_an_authored_chart_of_another_type_fails(self) -> None:
        ev = self._create("column_chart")
        assert ev.strict_checks["dashboard_chart_types_correct"] is False
        assert any("is 'column_chart', expected 'waterfall_chart'" in f for f in ev.failures)

    def test_an_existing_chart_is_typed_from_the_visualizations_reference(self) -> None:
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "chart_type": "headline_chart"}],
        }
        ev = evaluate_dashboard_response(_draft_result(), part, expected, True)
        assert ev.chart_types_correct, ev.failures

    def test_an_edit_reads_the_type_from_the_patch_references(self) -> None:
        new_widget = _widget("Net Sales Flow", "authored-sankey")
        patch = _patch_part(
            [{"op": "add", "path": "/sections/0/widgets/-", "value": new_widget}],
            new_visualizations=["authored-sankey"],
        )
        patch["patch"]["references"]["new_visualizations"][0]["type"] = "sankey_chart"
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": None, "title": "Net Sales Flow", "chart_type": "sankey_chart"}],
            "min_new_visualizations": 1,
        }
        ev = evaluate_dashboard_response(_patch_result(1), _edit_base_part(), expected, True, patch_part=patch)
        assert ev.strict_checks["dashboard_chart_types_correct"] is True, ev.failures

    def test_a_chart_not_on_the_dashboard_cannot_pass_the_type_check(self) -> None:
        part = _dashboard_part([_widget("Active Customers", _ACTIVE_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": None, "title": "Gross Profit Bridge", "chart_type": "waterfall_chart"}],
        }
        ev = evaluate_dashboard_response(_draft_result(), part, expected, True)
        assert not ev.chart_types_correct
        assert any("cannot check the type of chart 'Gross Profit Bridge'" in f for f in ev.failures)

    @pytest.mark.parametrize("reference", [None, {"id": _TOTAL_CUSTOMERS}], ids=["absent", "untyped"])
    def test_a_chart_without_a_body_is_noted_not_scored(self, reference: dict | None) -> None:
        """gen-ai carries a body only when it could resolve one: a missing body is a platform fault."""
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        part["references"]["visualizations"] = [reference] if reference else []
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "chart_type": "bar_chart"}],
        }
        ev = evaluate_dashboard_response(_draft_result(), part, expected, True)
        assert ev.strict_checks["dashboard_chart_types_correct"] is True, ev.failures
        assert any(f"carry no body for {_TOTAL_CUSTOMERS!r}" in note for note in ev.notes)

    def test_only_the_charts_that_state_a_type_are_checked(self) -> None:
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [
                {"id": _TOTAL_CUSTOMERS, "title": "Total Customers", "chart_type": "headline_chart"},
                {"id": _ACTIVE_CUSTOMERS, "title": "Active Customers"},
            ],
        }
        ev = evaluate_dashboard_response(_draft_result(), part, expected, True)
        assert ev.strict_checks["dashboard_chart_types_correct"] is True, ev.failures

    def test_a_case_without_chart_types_does_not_publish_the_check(self) -> None:
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert "dashboard_chart_types_correct" not in ev.strict_checks

    @pytest.mark.parametrize("chart_type", ["waterfall", ["waterfall_chart"]], ids=["unknown", "not_a_string"])
    def test_an_unknown_chart_type_is_rejected_up_front(self, chart_type: object) -> None:
        client = MagicMock()
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "T", "chart_type": chart_type}],
        }
        with pytest.raises(ValueError, match="chart_type must be an AAC visualization type"):
            _run_with(client, expected)
        client.send_message.assert_not_called()


class TestTabs:
    """GDAI-2426: the tabs the user named, in their order; a plain request stays on one tab."""

    _SALES = {
        "id": "sales",
        "title": "Sales",
        "filters": {"date": _THIS_YEAR_FILTER},
        "sections": [{"widgets": [_widget("Total Customers", _TOTAL_CUSTOMERS)]}],
    }
    _MARKETING = {
        "id": "marketing",
        "title": "Marketing",
        "filters": {"date": _THIS_YEAR_FILTER},
        "sections": [{"widgets": [_widget("Active Customers", _ACTIVE_CUSTOMERS)]}],
    }

    def _score(self, tabs: list[dict], expected_tabs: list[dict]):
        widgets = [w for t in tabs for s in t["sections"] for w in s["widgets"]]
        part = _dashboard_part(widgets, date_filter=_THIS_YEAR_FILTER, tabs=tabs)
        return evaluate_dashboard_response(_draft_result(), part, {**_DC05_EXPECTED, "tabs": expected_tabs}, True)

    def test_the_named_tabs_in_order_with_their_charts_pass(self):
        ev = self._score(
            [self._SALES, self._MARKETING],
            [
                {"title": "sales", "visualizations": [_TOTAL_CUSTOMERS]},
                {"title": "Marketing", "visualizations": [_ACTIVE_CUSTOMERS]},
            ],
        )
        assert ev.strict_checks["dashboard_tabs_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_swapped_tabs_fail(self):
        ev = self._score([self._MARKETING, self._SALES], [{"title": "Sales"}, {"title": "Marketing"}])
        assert not ev.tabs_correct
        assert any("tab 0 is titled 'Marketing', expected 'Sales'" in f for f in ev.failures)

    def test_a_missing_tab_fails(self):
        ev = self._score([self._SALES], [{"title": "Sales"}, {"title": "Marketing"}])
        assert any("has 1 tab(s) ('Sales'), expected 2" in f for f in ev.failures)

    def test_a_chart_on_the_wrong_tab_fails(self):
        ev = self._score(
            [self._SALES, self._MARKETING],
            [{"title": "Sales", "visualizations": [_ACTIVE_CUSTOMERS]}, {"title": "Marketing"}],
        )
        assert any("tab 0 ('Sales') does not hold chart" in f for f in ev.failures)

    def test_one_untitled_entry_accepts_any_single_tab(self):
        assert self._score([self._SALES], [{}]).tabs_correct

    def test_one_untitled_entry_rejects_a_split_dashboard(self):
        assert not self._score([self._SALES, self._MARKETING], [{}]).tabs_correct

    def test_the_simulated_reply_names_the_titled_tabs(self):
        reply = build_simulated_reply({**_DC05_EXPECTED, "tabs": [{"title": "Sales"}, {"title": "Marketing"}]})
        assert 'Use these tabs: the "Sales" tab; the "Marketing" tab. ' in reply

    def test_the_simulated_reply_says_which_chart_goes_on_which_tab(self):
        """`_check_tabs` holds every chart to its own tab, so the reply must say where each goes."""
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": "dc8575f5", "title": "Active Customers"}, {"id": None, "title": "Returns"}],
            "tabs": [
                {"title": "Customers", "visualizations": ["dc8575f5"]},
                {"title": "Returns", "visualizations": [{"title": "Returns"}]},
            ],
        }
        reply = build_simulated_reply(expected)
        assert 'Use these tabs: "Active Customers" on the "Customers" tab; "Returns" on the "Returns" tab. ' in reply

    def test_the_simulated_reply_does_not_ask_for_an_untitled_tab(self):
        assert "tabs" not in build_simulated_reply({**_DC05_EXPECTED, "tabs": [{}]})

    @pytest.mark.parametrize("tabs", [[], "Sales", [{"visualizations": [{"id": "x"}]}]])
    def test_a_malformed_tab_list_is_rejected_up_front(self, tabs):
        client = MagicMock()
        with pytest.raises(ValueError, match="tab"):
            _run_with(client, {**_DC05_EXPECTED, "tabs": tabs})
        client.send_message.assert_not_called()


class TestTabFilters:
    """GDAI-2540 / GDAI-2467: an edit leaves every tab's filters as they were, exactly."""

    _UNTOUCHED = {
        "tab_customers": {"main_date": _MAIN_DATE, "second_date": _SECOND_DATE, "customer_filter": _CUSTOMER_BY_NAME},
        "tab_products": {"tab2_date": _TAB2_DATE, "category_filter": _CATEGORY_ALL},
    }

    def _score(self, operations: list[dict]):
        return _score_tabbed_edit({**_TABBED_EDIT, "tab_filters": self._UNTOUCHED}, operations)

    def test_a_resize_leaves_every_tab_as_it_was(self):
        ev = self._score(_RESIZE_AMOUNT)
        assert ev.strict_checks["dashboard_tab_filters_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_the_first_tabs_filters_copied_onto_another_fails(self):
        """The GDAI-2540 shape: the second tab gains what only the first had."""
        operations = [
            *_RESIZE_AMOUNT,
            {"op": "add", "path": "/tabs/1/filters/customer_filter", "value": _CUSTOMER_BY_NAME},
        ]
        ev = self._score(operations)
        assert not ev.tab_filters_correct
        assert any("tab 'tab_products' carries filter 'customer_filter'" in f for f in ev.failures)

    def test_a_reset_date_range_on_an_untouched_tab_fails(self):
        all_time = {"type": "date_filter", "granularity": "YEAR"}
        operations = [*_RESIZE_AMOUNT, {"op": "replace", "path": "/tabs/1/filters/tab2_date", "value": all_time}]
        ev = self._score(operations)
        assert any("tab 'tab_products' filter 'tab2_date': from expected 0, got None" in f for f in ev.failures)

    def test_a_narrowed_attribute_filter_fails(self):
        narrowed = {**_CATEGORY_ALL, "state": {"include": ["Electronics"]}}
        operations = [*_RESIZE_AMOUNT, {"op": "replace", "path": "/tabs/1/filters/category_filter", "value": narrowed}]
        ev = self._score(operations)
        assert any("selects include ['Electronics'], expected all" in f for f in ev.failures)

    def test_a_dropped_filter_fails(self):
        operations = [*_RESIZE_AMOUNT, {"op": "remove", "path": "/tabs/0/filters/customer_filter"}]
        assert any("tab 'tab_customers' lost filter 'customer_filter'" in f for f in self._score(operations).failures)

    def test_a_tab_that_is_not_there_fails(self):
        expected = {**_TABBED_EDIT, "tab_filters": {"tab_finance": {}}}
        assert any("has no tab 'tab_finance'" in f for f in _score_tabbed_edit(expected, _RESIZE_AMOUNT).failures)

    def test_a_group_is_read_as_filter_bar_reads_it(self):
        """By its members' own keys, so the two exact filter checks agree on the same dashboard."""
        expected = {
            **_TABBED_EDIT,
            "tab_filters": {
                "tab_products": {
                    "tab2_date": _TAB2_DATE,
                    "category_filter": _GROUPED_CATEGORY,
                    "product_brand": {**_BRAND, "group": "Product"},
                }
            },
        }
        assert _score_tabbed_edit(expected, _GROUP_CATEGORY_WITH_BRAND).tab_filters_correct
        ev = self._score(_GROUP_CATEGORY_WITH_BRAND)
        assert "tab 'tab_products' filter 'category_filter' sits in group 'Product', expected no group" in ev.failures
        assert "tab 'tab_products' carries filter 'product_brand', which it should not" in ev.failures

    @pytest.mark.parametrize(
        "tab_filters",
        [
            {},
            {"tab_customers": []},
            {"tab_customers": {"main_date": {"granularity": "MONTH"}}},
            {"tab_products": {"product": {"type": "filter_group", "title": "Product", "filters": {}}}},
        ],
    )
    def test_a_malformed_expectation_is_rejected_up_front(self, tab_filters):
        client = MagicMock()
        with pytest.raises(ValueError, match="tab_filters"):
            _run_with(client, {**_TABBED_EDIT, "tab_filters": tab_filters})
        client.send_message.assert_not_called()

    @pytest.mark.parametrize(
        ("attribute_filter", "match"),
        [
            ({"include": ["Electronics"]}, r"puts \['include'\] on the filter"),
            ({"selection": "all"}, r"puts \['selection'\] on the filter"),
            ({"state": ["Electronics"]}, "state must be an object"),
            ({"state": {"exclude": "Electronics"}}, "state.exclude must be a list"),
        ],
    )
    def test_an_attribute_filter_outside_the_aac_shape_is_rejected_up_front(self, attribute_filter, match):
        """The `filters` shorthand would read as "all" here and let the case pass on nothing."""
        entry = {"type": "attribute_filter", "using": "label/product_category", **attribute_filter}
        client = MagicMock()
        with pytest.raises(ValueError, match=match):
            _run_with(client, {**_TABBED_EDIT, "tab_filters": {"tab_products": {"category_filter": entry}}})
        client.send_message.assert_not_called()


def test_a_tabbed_saved_dashboard_holds_date_range_to_one_matching_filter():
    """A saved dashboard can carry tabs too. Read as drafted, every date filter on it would have
    to match, which a main filter beside a dataset-scoped one never does."""
    expected = {**_TABBED_EDIT, "date_range": {"granularity": "MONTH", "from": -1, "to": -1}}
    ev = _score_tabbed_edit(expected, _CHANGE_SECOND_DATE)
    assert ev.date_range_correct, ev.failures


class TestDateFilters:
    """GDAI-2491: on a dashboard with two date filters, changing the second must leave the main
    one alone and remove neither. Named by id, since nothing else says which one is main."""

    _EXPECTED = {
        **_TABBED_EDIT,
        "date_filters": {
            "main_date": {"granularity": "MONTH", "from": -1, "to": -1},
            "second_date": {"granularity": "YEAR", "from": -1, "to": -1, "date": "order_date"},
        },
    }

    def test_the_second_filter_changes_and_the_main_one_stays(self):
        ev = _score_tabbed_edit(self._EXPECTED, _CHANGE_SECOND_DATE)
        assert ev.strict_checks["dashboard_date_filters_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_the_change_landing_on_the_main_filter_fails(self):
        """The GDAI-2491 shape: the main filter took the change meant for the second one."""
        main_last_year = {**_MAIN_DATE, "granularity": "YEAR"}
        operations = [{"op": "replace", "path": "/tabs/0/filters/main_date", "value": main_last_year}]
        ev = _score_tabbed_edit(self._EXPECTED, operations)
        assert not ev.date_filters_correct
        assert any("'main_date': date granularity expected 'MONTH', got 'YEAR'" in f for f in ev.failures)

    def test_a_removed_second_filter_fails(self):
        operations = [{"op": "remove", "path": "/tabs/0/filters/second_date"}]
        ev = _score_tabbed_edit(self._EXPECTED, operations)
        assert any("lost date filter 'second_date'" in f for f in ev.failures)

    def test_a_flat_saved_dashboard_is_read_from_its_root_filters(self):
        expected = {**_DE01_EXPECTED, "date_filters": {"0_dateFilter": {"granularity": "MONTH", "from": -1, "to": -1}}}
        patch_part = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), _edit_base_part(), expected, True, patch_part=patch_part)
        assert ev.date_filters_correct, ev.failures

    def test_a_range_kept_on_another_dataset_fails(self):
        moved = {**_SECOND_DATE_LAST_YEAR, "date": "ship_date"}
        operations = [{"op": "replace", "path": "/tabs/0/filters/second_date", "value": moved}]
        ev = _score_tabbed_edit(self._EXPECTED, operations)
        assert not ev.date_filters_correct
        assert any("'second_date': date dataset expected 'order_date', got 'ship_date'" in f for f in ev.failures)

    @pytest.mark.parametrize("main", [{"granularity": "MONTH", "from": -1, "to": -1}, None])
    def test_a_main_filter_pinned_to_a_dataset_fails(self, main):
        """The main filter carries no dataset -- it follows each widget's own date. An entry without
        `date`, or null for all time, says so, the same way `tab_filters` reads it."""
        pinned = {**_MAIN_DATE, "date": "order_date"}
        if main is None:
            pinned = {"type": "date_filter", "granularity": "MONTH", "date": "order_date"}
        operations = [{"op": "replace", "path": "/tabs/0/filters/main_date", "value": pinned}]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "date_filters": {"main_date": main}}, operations)
        assert not ev.date_filters_correct
        assert any("'main_date': date dataset expected None, got 'order_date'" in f for f in ev.failures)

    def test_a_dataset_scoped_filter_stated_without_its_dataset_fails(self):
        expected = {**_TABBED_EDIT, "date_filters": {"second_date": {"granularity": "YEAR", "from": -1, "to": -1}}}
        ev = _score_tabbed_edit(expected, _CHANGE_SECOND_DATE)
        assert any("'second_date': date dataset expected None, got 'order_date'" in f for f in ev.failures)

    @pytest.mark.parametrize(
        ("entry", "match"),
        [
            ("last month", r"date_filters\['main_date'\] must be an object or null"),
            (
                {"granularity": "YEAR", "from": -1, "to": -1, "date": ""},
                r"date_filters\['main_date'\] date must name a date dataset.*got ''",
            ),
            (
                {"granularity": "YEAR", "from": -1, "to": -1, "date": 5},
                r"date_filters\['main_date'\] date must name a date dataset.*got 5",
            ),
            ({"granularity": "YEAR", "dataset": "order_date"}, r"date_filters\['main_date'\] states \['dataset'\]"),
            ({}, r"date_filters\['main_date'\] is empty; use null for all time"),
        ],
    )
    def test_a_malformed_entry_is_rejected_up_front(self, entry, match):
        client = MagicMock()
        with pytest.raises(ValueError, match=match):
            _run_with(client, {**_TABBED_EDIT, "date_filters": {"main_date": entry}})
        client.send_message.assert_not_called()


class TestPreservedWidgets:
    """GDAI-2541: a drill and a hidden title survive an edit. AAC writes them as
    ``interactions`` and ``title: false``."""

    _EXPECTED = {
        **_TABBED_EDIT,
        "preserved_widgets": [{"visualization": _NET_SALES, "title": False, "interactions": _DRILL}],
    }

    def test_a_resize_of_the_drilled_widget_keeps_its_drill_and_hidden_title(self):
        ev = _score_tabbed_edit(self._EXPECTED, _RESIZE_AMOUNT)
        assert ev.strict_checks["dashboard_widgets_preserved"] is True
        assert ev.strict_pass, ev.failures

    def test_a_widget_rebuilt_without_its_drill_fails(self):
        rebuilt = {"visualization": _NET_SALES, "title": "Net Sales", "columns": 12, "rows": 12}
        operations = [{"op": "replace", "path": "/tabs/0/sections/0/widgets/0", "value": rebuilt}]
        ev = _score_tabbed_edit(self._EXPECTED, operations)
        assert not ev.widgets_preserved
        assert any("changed: title 'Net Sales' (expected False), interactions None" in f for f in ev.failures)

    def test_a_removed_widget_fails(self):
        expected = {**self._EXPECTED, "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers"}]}
        operations = [{"op": "remove", "path": "/tabs/0/sections/0/widgets/0"}]
        assert any("is gone" in f for f in _score_tabbed_edit(expected, operations).failures)

    def test_an_intact_placement_does_not_hide_one_that_lost_its_drill(self):
        rebuilt = {"visualization": _NET_SALES, "title": False, "columns": 6, "rows": 12}
        operations = [{"op": "add", "path": "/tabs/1/sections/0/widgets/-", "value": rebuilt}]
        ev = _score_tabbed_edit(self._EXPECTED, operations)
        assert not ev.widgets_preserved
        assert any("changed: interactions None" in f for f in ev.failures)

    @pytest.mark.parametrize("preserved", [[], [{"visualization": _NET_SALES}], [{"title": False}]])
    def test_a_malformed_expectation_is_rejected_up_front(self, preserved):
        client = MagicMock()
        with pytest.raises(ValueError, match="preserved"):
            _run_with(client, {**_TABBED_EDIT, "preserved_widgets": preserved})
        client.send_message.assert_not_called()


_LAYOUT_UNTOUCHED = [
    {"tab": "tab_customers", "sections": [{"title": "Overview", "visualizations": [_NET_SALES, _TOTAL_CUSTOMERS]}]},
    {"tab": "tab_products", "sections": [{"title": None, "visualizations": [_ACTIVE_CUSTOMERS]}]},
]
# A move between tabs as the agent emits it: placed on the target tab, then taken off the source.
_MOVE_NET_SALES_TO_PRODUCTS = [
    {"op": "test", "path": "/tabs/1/sections/0/widgets/0/visualization", "value": _ACTIVE_CUSTOMERS},
    {
        "op": "add",
        "path": "/tabs/1/sections/0/widgets/1",
        "value": {"visualization": _NET_SALES, "title": False, "columns": 6, "rows": 12, "interactions": _DRILL},
    },
    {"op": "test", "path": "/tabs/0/sections/0/widgets/0/visualization", "value": _NET_SALES},
    {"op": "remove", "path": "/tabs/0/sections/0/widgets/0"},
]
_LAYOUT_AFTER_MOVE = [
    {"tab": "tab_customers", "sections": [{"title": "Overview", "visualizations": [_TOTAL_CUSTOMERS]}]},
    {"tab": "tab_products", "sections": [{"title": None, "visualizations": [_ACTIVE_CUSTOMERS, _NET_SALES]}]},
]


def _two_section_base() -> dict:
    """A saved single-tab dashboard as relayed for editing: version 2, sections at the root."""
    part = _edit_base_part([_widget("Net Sales", _NET_SALES), _widget("Activity by Hour", _ACTIVITY_BY_HOUR)])
    part["dashboard"]["sections"].append({"title": "Orders", "widgets": [_widget("Order status", _ORDER_STATUS)]})
    part["references"]["visualizations"].append({"id": _ORDER_STATUS, "type": "funnel_chart", "title": "Order status"})
    return part


def _score_root_edit(expected: dict, operations: list[dict], new_visualizations: list[str] | None = None):
    patch_part = _patch_part(operations, new_visualizations=new_visualizations)
    return evaluate_dashboard_response(
        _patch_result(len(new_visualizations or [])), _two_section_base(), expected, True, patch_part=patch_part
    )


_ROOT_EDIT = {**_DE01_EXPECTED, "visualizations": [{"id": _NET_SALES, "title": "Net Sales"}]}

# A container on the overview tab: a note, a drilled chart and a switcher side by side, and beside
# it a second container that nests a third one. Unit-fixture ids, not the live workspace's.
_PRODUCT_BREAKDOWN = "product_breakdown"
_ORDER_VOLUME = "order_volume_by_category"
_NET_SALES_BY_CATEGORY = "net_sales_by_product_category"
_EUROPE_NOTE = "All figures cover Europe only."
_GROUP_PATH = [{"section": 0, "widget_index": 0}]
_INNER_GROUP_PATH = [{"section": 0, "widget_index": 1}, {"section": 0, "widget_index": 1}]


def _group(group_id: str, *widgets: dict, direction: str | None = None) -> dict:
    group = {"container": group_id, "columns": 12, "rows": 22, "sections": [{"widgets": list(widgets)}]}
    return group if direction is None else {**group, "layout_direction": direction}


def _switcher(*charts: str) -> dict:
    return {"visualizations": [{"visualization": c, "title": c} for c in charts], "columns": 4, "rows": 22}


def _grouped_base_part(*, tabbed: bool) -> dict:
    product_group = _group(
        "product_group",
        {"content": _EUROPE_NOTE, "columns": 4, "rows": 22},
        {**_widget("Product breakdown", _PRODUCT_BREAKDOWN, columns=4), "interactions": _DRILL},
        _switcher(_ORDER_VOLUME, _NET_SALES_BY_CATEGORY),
        direction="row",
    )
    inner_group = _group(
        "inner_group", _widget("Active Customers", _ACTIVE_CUSTOMERS), _widget("Return Customers", _RETURN_CUSTOMERS)
    )
    kpi_group = _group("kpi_group", _widget("Total Customers", _TOTAL_CUSTOMERS), inner_group)
    sections = [{"widgets": [product_group, kpi_group]}]
    charts = [_PRODUCT_BREAKDOWN, _ORDER_VOLUME, _NET_SALES_BY_CATEGORY, _TOTAL_CUSTOMERS, _ACTIVE_CUSTOMERS]
    part = _edit_base_part(visualizations=[*charts, _RETURN_CUSTOMERS], filters={})
    if tabbed:
        part["dashboard"] = {
            **part["dashboard"],
            "version": "3",
            "tabs": [{"id": "overview", "title": "Overview", "filters": {}, "sections": sections}],
        }
        del part["dashboard"]["sections"], part["dashboard"]["filters"]
    else:
        part["dashboard"]["sections"] = sections
    return part


def _group_ops(tabbed: bool, *, swap: bool = True, column: bool = True) -> list[dict]:
    """Stack the product group: the chart moves ahead of the note, and the row becomes a column."""
    group = f"{'/tabs/0' if tabbed else ''}/sections/0/widgets/0"
    chart = f"{group}/sections/0/widgets/1"
    operations = [{"op": "test", "path": f"{chart}/visualization", "value": _PRODUCT_BREAKDOWN}]
    if swap:
        operations.append({"op": "move", "from": chart, "path": f"{group}/sections/0/widgets/0"})
    if column:
        operations.append({"op": "replace", "path": f"{group}/layout_direction", "value": "column"})
    return operations


_STACKED = {
    "container_path": _GROUP_PATH,
    "layout_direction": "column",
    "sections": [
        {
            "widgets": [
                _PRODUCT_BREAKDOWN,
                {"text": _EUROPE_NOTE},
                {"switcher": [_ORDER_VOLUME, _NET_SALES_BY_CATEGORY]},
            ]
        }
    ],
}
# The inner container carries no layout_direction, which the dashboard lays out as a row.
_INNER_ACTIVE_FIRST = {
    "container_path": _INNER_GROUP_PATH,
    "layout_direction": "row",
    "sections": [{"visualizations": [_ACTIVE_CUSTOMERS, _RETURN_CUSTOMERS]}],
}
_GROUP_EDIT = {
    **_DE01_EXPECTED,
    "visualizations": [{"id": _PRODUCT_BREAKDOWN, "title": "Product breakdown"}],
    "preserved_widgets": [{"visualization": _PRODUCT_BREAKDOWN, "interactions": _DRILL}],
}


def _score_group_edit(
    layout: list[dict], operations: list[dict], *, tabbed: bool = True, new_visualizations: list[str] | None = None
):
    if tabbed:
        layout = [{"tab": "overview", **entry} for entry in layout]
    patch_part = _patch_part(operations, new_visualizations=new_visualizations)
    return evaluate_dashboard_response(
        _patch_result(len(new_visualizations or [])),
        _grouped_base_part(tabbed=tabbed),
        {**_GROUP_EDIT, "layout": layout},
        True,
        patch_part=patch_part,
    )


class TestLayout:
    """A move or a removal is only visible in the whole arrangement: every chart staying "on the
    dashboard" also passes a move that never happened or left a second copy behind."""

    def test_a_move_between_tabs_matches(self):
        ev = _score_tabbed_edit({**_TABBED_EDIT, "layout": _LAYOUT_AFTER_MOVE}, _MOVE_NET_SALES_TO_PRODUCTS)
        assert ev.strict_checks["dashboard_layout_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_a_move_that_leaves_the_original_behind_fails(self):
        """Placing alone adds a second copy -- the mistake gen-ai's editor prompt warns about."""
        ev = _score_tabbed_edit({**_TABBED_EDIT, "layout": _LAYOUT_AFTER_MOVE}, _MOVE_NET_SALES_TO_PRODUCTS[:2])
        assert not ev.layout_correct
        assert any("tab 'tab_customers' section 0 holds" in f for f in ev.failures)

    def test_a_move_that_never_happened_fails(self):
        ev = _score_tabbed_edit({**_TABBED_EDIT, "layout": _LAYOUT_AFTER_MOVE}, _RESIZE_AMOUNT)
        assert not ev.layout_correct

    def test_a_reorder_is_read_in_order(self):
        layout = [{"tab": "tab_customers", "sections": [{"visualizations": [_TOTAL_CUSTOMERS, _NET_SALES]}]}]
        swap = [{"op": "move", "from": "/tabs/0/sections/0/widgets/1", "path": "/tabs/0/sections/0/widgets/0"}]
        assert _score_tabbed_edit({**_TABBED_EDIT, "layout": layout}, swap).layout_correct
        assert not _score_tabbed_edit({**_TABBED_EDIT, "layout": layout}, _RESIZE_AMOUNT).layout_correct

    def test_only_the_named_tabs_are_compared(self):
        layout = [_LAYOUT_UNTOUCHED[1]]
        assert _score_tabbed_edit({**_TABBED_EDIT, "layout": layout}, _RESIZE_AMOUNT).layout_correct

    def test_removing_the_last_widget_of_a_section_removes_the_section(self):
        expected = {
            **_ROOT_EDIT,
            "layout": [
                {"sections": [{"title": "Products overview", "visualizations": [_NET_SALES, _ACTIVITY_BY_HOUR]}]}
            ],
        }
        removed = [{"op": "test", "path": "/sections/1/widgets/0/visualization", "value": _ORDER_STATUS}]
        assert _score_root_edit(expected, [*removed, {"op": "remove", "path": "/sections/1"}]).strict_pass
        ev = _score_root_edit(expected, [*removed, {"op": "remove", "path": "/sections/1/widgets/0"}])
        assert not ev.layout_correct
        assert any("the dashboard has 2 section(s)" in f for f in ev.failures)

    def test_a_section_title_is_compared_when_stated(self):
        new_section = {"title": "Order health", "widgets": [_widget("Order status", _ORDER_STATUS)]}
        operations = [
            {"op": "remove", "path": "/sections/1"},
            {"op": "add", "path": "/sections/-", "value": new_section},
        ]
        layout = [
            {
                "sections": [
                    {"visualizations": [_NET_SALES, _ACTIVITY_BY_HOUR]},
                    {"title": "order  HEALTH", "visualizations": [_ORDER_STATUS]},
                ]
            }
        ]
        assert _score_root_edit({**_ROOT_EDIT, "layout": layout}, operations).layout_correct
        layout[0]["sections"][1]["title"] = "Orders"
        ev = _score_root_edit({**_ROOT_EDIT, "layout": layout}, operations)
        assert any("section 1 is titled 'Order health', expected 'Orders'" in f for f in ev.failures)

    def test_an_authored_chart_is_matched_by_title(self):
        authored = "b5c2f8d4-0000-4000-8000-000000000001"
        operations = [{"op": "add", "path": "/sections/1/widgets/-", "value": _widget("Returns by Category", authored)}]
        layout = [
            {
                "sections": [
                    {"visualizations": [_NET_SALES, _ACTIVITY_BY_HOUR]},
                    {"visualizations": [_ORDER_STATUS, {"title": "Returns by category"}]},
                ]
            }
        ]
        expected = {**_ROOT_EDIT, "layout": layout}
        assert _score_root_edit(expected, operations, new_visualizations=[authored]).layout_correct
        # The same title on a chart that already existed is not the authored one.
        assert not _score_root_edit(expected, operations).layout_correct

    def test_an_entry_without_a_tab_on_a_tabbed_dashboard_fails(self):
        layout = [{"sections": _LAYOUT_UNTOUCHED[0]["sections"]}]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "layout": layout}, _RESIZE_AMOUNT)
        assert any("the dashboard has 2 tabs, so the expectation must name one" in f for f in ev.failures)

    @pytest.mark.parametrize(
        "layout",
        [
            [],
            [{"sections": "Overview"}],
            [{"sections": [{"name": "Overview"}]}],
            [{"sections": [{"visualizations": [{"id": _NET_SALES}]}]}],
            [{"sections": [{"title": 3, "visualizations": []}]}],
            # A chart title that is not text would crash the run instead of failing here.
            [{"sections": [{"visualizations": [{"title": 3}]}]}],
            # Without visualizations, `layout` would read "no charts" where `tabs` reads "any".
            [{"sections": [{"title": "Orders"}]}],
            [{"tab": "tab_customers", "sections": []}, {"tab": "tab_customers", "sections": []}],
            # On a one-tab dashboard both entries could name that tab.
            [{"sections": []}, {"tab": "tab_customers", "sections": []}],
            [{"tabs": "tab_customers", "sections": []}],
            # A container path is a non-empty list of two non-negative indices per hop.
            [{"container_path": None, "sections": []}],
            [{"container_path": [], "sections": []}],
            [{"container_path": "0/0", "sections": []}],
            [{"container_path": [{"section": 0}], "sections": []}],
            [{"container_path": [{"section": 0, "widget_index": True}], "sections": []}],
            [{"container_path": [{"section": -1, "widget_index": 0}], "sections": []}],
            [{"container_path": [{"section": "0", "widget_index": 0}], "sections": []}],
            [{"container_path": [{"section": 0, "widget_index": 0, "tab": "x"}], "sections": []}],
            # A direction belongs to a container, and is row or column.
            [{"layout_direction": "column", "sections": []}],
            [{"container_path": _GROUP_PATH, "layout_direction": "diagonal", "sections": []}],
            [{"container_path": _GROUP_PATH, "layout_direction": None, "sections": []}],
            # A section lists its charts or its widgets, never both.
            [{"sections": [{"visualizations": [], "widgets": []}]}],
            [{"sections": [{"widgets": "chart"}]}],
            *(
                [{"sections": [{"widgets": [entry]}]}]
                for entry in (
                    "",
                    3,
                    {"text": 3},
                    {"switcher": []},
                    {"switcher": "a"},
                    {"switcher": [{"id": "a"}]},
                    {"switcher": [{"switcher": ["a"]}]},
                    {"chart": "a"},
                    {"title": ""},
                    {"title": "A", "text": "B"},
                )
            ),
            # One target per (tab, path); an unnamed tab still cannot sit beside a named one.
            [
                {"tab": "tab_customers", "container_path": _GROUP_PATH, "sections": []},
                {"tab": "tab_customers", "container_path": _GROUP_PATH, "sections": []},
            ],
            [{"container_path": _GROUP_PATH, "sections": []}, {"tab": "tab_customers", "sections": []}],
        ],
    )
    def test_a_malformed_expectation_is_rejected_up_front(self, layout):
        client = MagicMock()
        with pytest.raises(ValueError, match="layout"):
            _run_with(client, {**_TABBED_EDIT, "layout": layout})
        client.send_message.assert_not_called()

    @pytest.mark.parametrize(
        "layout",
        [
            # Distinct containers on one tab, beside the tab's own layout.
            [
                {"tab": "tab_customers", "sections": []},
                {"tab": "tab_customers", "container_path": _GROUP_PATH, "layout_direction": "row", "sections": []},
                {"tab": "tab_customers", "container_path": [*_GROUP_PATH, _GROUP_PATH[0]], "sections": []},
            ],
            # Several unnamed entries all name the one implicit tab.
            [{"sections": []}, {"container_path": _GROUP_PATH, "sections": []}],
            [
                {
                    "container_path": _GROUP_PATH,
                    "sections": [
                        {"title": None, "widgets": ["a", {"title": "B"}, {"text": "C"}, {"switcher": ["d"]}]},
                        {"widgets": []},
                    ],
                }
            ],
        ],
    )
    def test_a_container_expectation_is_accepted(self, layout):
        _validate_expectation({**_TABBED_EDIT, "layout": layout})

    def test_widgets_also_describe_a_tab_layout(self):
        layout = [{"tab": "tab_customers", "sections": [{"widgets": [_TOTAL_CUSTOMERS, _NET_SALES]}]}]
        swap = [{"op": "move", "from": "/tabs/0/sections/0/widgets/1", "path": "/tabs/0/sections/0/widgets/0"}]
        assert _score_tabbed_edit({**_TABBED_EDIT, "layout": layout}, swap).layout_correct
        assert not _score_tabbed_edit({**_TABBED_EDIT, "layout": layout}, _RESIZE_AMOUNT).layout_correct


class TestContainerLayout:
    """A container is checked by its path: its direction and its exact children, charts, notes and
    switchers alike. Charts inside it count as on the dashboard for every chart check."""

    @pytest.mark.parametrize("tabbed", [True, False])
    def test_the_stacked_container_matches(self, tabbed):
        ev = _score_group_edit([_STACKED, _INNER_ACTIVE_FIRST], _group_ops(tabbed), tabbed=tabbed)
        assert ev.strict_checks["dashboard_layout_correct"] is True
        assert ev.strict_checks["dashboard_widgets_preserved"] is True
        assert ev.strict_pass, ev.failures

    @pytest.mark.parametrize(
        ("operations", "failure"),
        [
            pytest.param(
                _group_ops(True, swap=False),
                "tab 'overview' container at section 0, widget_index 0 section 0 holds "
                "[{'text': 'All figures cover Europe only.'}, 'product_breakdown', ",
                id="note-and-chart-not-swapped",
            ),
            pytest.param(
                _group_ops(True, column=False),
                "tab 'overview' container at section 0, widget_index 0 is laid out as a row, expected a column",
                id="left-as-a-row",
            ),
            pytest.param(
                [
                    *_group_ops(True),
                    {
                        "op": "move",
                        "from": "/tabs/0/sections/0/widgets/0/sections/0/widgets/2/visualizations/1",
                        "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/2/visualizations/0",
                    },
                ],
                "{'switcher': ['net_sales_by_product_category', 'order_volume_by_category']}]",
                id="switcher-members-reversed",
            ),
            pytest.param(
                [
                    *_group_ops(True),
                    {
                        "op": "add",
                        "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/-",
                        "value": _widget("Product breakdown", _PRODUCT_BREAKDOWN),
                    },
                ],
                "'order_volume_by_category', 'net_sales_by_product_category']}, 'product_breakdown']",
                id="chart-placed-twice",
            ),
            pytest.param(
                [*_group_ops(True), {"op": "remove", "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/1"}],
                "holds ['product_breakdown', {'switcher':",
                id="note-removed",
            ),
            pytest.param(
                [
                    *_group_ops(True),
                    {
                        "op": "replace",
                        "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/2",
                        "value": _widget("Order volume", _ORDER_VOLUME),
                    },
                ],
                "{'text': 'All figures cover Europe only.'}, 'order_volume_by_category']",
                id="switcher-replaced-by-a-chart",
            ),
            pytest.param(
                [
                    *_group_ops(True),
                    {
                        "op": "replace",
                        "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/1/content",
                        "value": "All figures cover Europe.",
                    },
                ],
                "holds ['product_breakdown', {'text': 'All figures cover Europe.'}, ",
                id="note-text-changed",
            ),
            pytest.param(
                [
                    *_group_ops(True),
                    {
                        "op": "replace",
                        "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/0/visualization",
                        "value": _TOTAL_CUSTOMERS,
                    },
                ],
                f"holds [{_TOTAL_CUSTOMERS!r}, {{'text': ",
                id="another-chart-in-place",
            ),
            pytest.param([], "the patch carries no operations", id="empty-patch"),
        ],
    )
    def test_a_wrong_arrangement_fails(self, operations, failure):
        ev = _score_group_edit([_STACKED], operations)
        assert not ev.layout_correct
        assert any(failure in f for f in ev.failures), ev.failures

    def test_another_container_on_the_same_tab_is_checked_too(self):
        reversed_inner = {
            **_INNER_ACTIVE_FIRST,
            "sections": [{"visualizations": [_RETURN_CUSTOMERS, _ACTIVE_CUSTOMERS]}],
        }
        ev = _score_group_edit([_STACKED, reversed_inner], _group_ops(True))
        assert not ev.layout_correct
        assert ev.failures == [
            "tab 'overview' container at section 0, widget_index 1 > section 0, widget_index 1 section 0 holds "
            f"[{_ACTIVE_CUSTOMERS!r}, {_RETURN_CUSTOMERS!r}], expected [{_RETURN_CUSTOMERS!r}, {_ACTIVE_CUSTOMERS!r}]"
        ]

    @pytest.mark.parametrize(
        ("path", "failure"),
        [
            ([{"section": 0, "widget_index": 5}], "tab 'overview' has no widget at section 0, widget_index 5"),
            ([{"section": 1, "widget_index": 0}], "tab 'overview' has no widget at section 1, widget_index 0"),
            (
                [*_GROUP_PATH, {"section": 0, "widget_index": 0}],
                "tab 'overview' container at section 0, widget_index 0 holds 'product_breakdown' at "
                "section 0, widget_index 0, not a container",
            ),
            (
                [*_GROUP_PATH, {"section": 0, "widget_index": 2}],
                "holds {'switcher': ['order_volume_by_category', 'net_sales_by_product_category']} at "
                "section 0, widget_index 2, not a container",
            ),
        ],
    )
    def test_a_path_that_reaches_no_container_fails_the_case(self, path, failure):
        ev = _score_group_edit([{**_STACKED, "container_path": path}], _group_ops(True))
        assert not ev.layout_correct
        assert any(failure in f for f in ev.failures), ev.failures

    def test_an_authored_chart_in_a_container_is_matched_by_title(self):
        authored = "b5c2f8d4-0000-4000-8000-000000000001"
        operations = [
            *_group_ops(True),
            {
                "op": "add",
                "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/-",
                "value": _widget("Returns by Category", authored),
            },
        ]
        layout = [
            {
                **_STACKED,
                "sections": [{"widgets": [*_STACKED["sections"][0]["widgets"], {"title": "returns by category"}]}],
            }
        ]
        assert _score_group_edit(layout, operations, new_visualizations=[authored]).layout_correct
        assert not _score_group_edit(layout, operations).layout_correct

    @pytest.mark.parametrize(
        ("last", "passes"),
        [(_switcher(_ORDER_VOLUME), True), (_widget("Order volume", _ORDER_VOLUME), False)],
        ids=["one-chart-switcher", "plain-chart"],
    )
    def test_a_one_chart_switcher_is_not_a_chart(self, last, passes):
        replace = {"op": "replace", "path": "/tabs/0/sections/0/widgets/0/sections/0/widgets/2", "value": last}
        layout = [
            {
                **_STACKED,
                "sections": [{"widgets": [_PRODUCT_BREAKDOWN, {"text": _EUROPE_NOTE}, {"switcher": [_ORDER_VOLUME]}]}],
            }
        ]
        assert _score_group_edit(layout, [*_group_ops(True), replace]).layout_correct is passes

    def test_tabs_and_chart_checks_see_charts_inside_containers(self):
        expected = {
            **_GROUP_EDIT,
            "visualizations": [
                {"id": _PRODUCT_BREAKDOWN, "title": "Product breakdown"},
                {"id": _ACTIVE_CUSTOMERS, "title": "Active Customers"},
            ],
            "tabs": [{"title": "Overview", "visualizations": [_PRODUCT_BREAKDOWN, _ACTIVE_CUSTOMERS]}],
        }
        patch_part = _patch_part(_group_ops(True))
        ev = evaluate_dashboard_response(
            _patch_result(), _grouped_base_part(tabbed=True), expected, True, patch_part=patch_part
        )
        assert ev.strict_checks["charts_matched"] is True
        assert ev.strict_checks["dashboard_tabs_correct"] is True
        assert ev.strict_pass, ev.failures


_CUSTOMER_CONTAINS = {"type": "text_filter", "using": "label/customer_name", "condition": "contains", "value": "Aaron"}
# A list filter turned into a text filter as the agent emits it: removed, then added under a minted key.
_CUSTOMER_TO_TEXT = [
    {"op": "test", "path": "/tabs/0/filters/customer_filter", "value": _CUSTOMER_BY_NAME},
    {"op": "remove", "path": "/tabs/0/filters/customer_filter"},
    {"op": "add", "path": "/tabs/0/filters/customer_name", "value": _CUSTOMER_CONTAINS},
]
_BAR_AFTER_TEXT = [
    {
        "tab": "tab_customers",
        "filters": {"main_date": _MAIN_DATE, "second_date": _SECOND_DATE},
        "added": [_CUSTOMER_CONTAINS],
    },
    {"tab": "tab_products", "filters": {"tab2_date": _TAB2_DATE, "category_filter": _CATEGORY_ALL}},
]
_BRAND = {"type": "attribute_filter", "using": "label/product_brand"}
_GROUPED_CATEGORY = {**_CATEGORY_ALL, "group": "Product"}
# The category filter taken off the bar and put in a new group beside a new brand filter.
_GROUP_CATEGORY_WITH_BRAND = [
    {"op": "remove", "path": "/tabs/1/filters/category_filter"},
    {
        "op": "add",
        "path": "/tabs/1/filters/product",
        "value": {
            "type": "filter_group",
            "title": "Product",
            "filters": {"category_filter": _CATEGORY_ALL, "product_brand": _BRAND},
        },
    },
]


class TestFilterBar:
    """Exact filters per tab, like ``tab_filters``, but able to hold a filter whose key the agent
    mints at run time, and to read a dashboard without tabs."""

    def test_a_list_filter_turned_into_a_text_filter_matches(self):
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": _BAR_AFTER_TEXT}, _CUSTOMER_TO_TEXT)
        assert ev.strict_checks["dashboard_filter_bar_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_a_change_that_keeps_the_key_matches_too(self):
        operations = [{"op": "replace", "path": "/tabs/0/filters/customer_filter", "value": _CUSTOMER_CONTAINS}]
        assert _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": _BAR_AFTER_TEXT}, operations).filter_bar_correct

    def test_the_list_filter_left_beside_the_new_one_fails(self):
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": _BAR_AFTER_TEXT}, _CUSTOMER_TO_TEXT[2:])
        assert not ev.filter_bar_correct
        assert any(
            "tab 'tab_customers' carries filter 'customer_filter', which it should not" in f for f in ev.failures
        )

    def test_a_new_filter_that_is_not_there_fails(self):
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": _BAR_AFTER_TEXT}, _CUSTOMER_TO_TEXT[:2])
        assert any("tab 'tab_customers' carries no new filter matching" in f for f in ev.failures)

    def test_a_new_filter_added_twice_fails(self):
        twice = [
            *_CUSTOMER_TO_TEXT,
            {"op": "add", "path": "/tabs/0/filters/customer_name_2", "value": _CUSTOMER_CONTAINS},
        ]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": _BAR_AFTER_TEXT}, twice)
        assert any("carries filter 'customer_name_2', which it should not" in f for f in ev.failures)

    def test_a_new_filter_on_the_wrong_tab_fails(self):
        operations = [{"op": "add", "path": "/tabs/1/filters/customer_name", "value": _CUSTOMER_CONTAINS}]
        bar = [
            {
                "tab": "tab_customers",
                "filters": {"main_date": _MAIN_DATE, "second_date": _SECOND_DATE, "customer_filter": _CUSTOMER_BY_NAME},
                "added": [_CUSTOMER_CONTAINS],
            },
            _BAR_AFTER_TEXT[1],
        ]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": bar}, operations)
        assert any("tab 'tab_customers' carries no new filter" in f for f in ev.failures)
        assert any("tab 'tab_products' carries filter 'customer_name'" in f for f in ev.failures)

    def test_a_removed_filter_on_a_dashboard_without_tabs(self):
        """What `filters` cannot see: it ignores filters beyond the expected ones."""
        kept = {k: v for k, v in _SAVED_FILTERS.items() if k != "1b0255ea4bfd4f11a832a8649abd73b2"}
        expected = {**_ROOT_EDIT, "filter_bar": [{"filters": kept}]}
        removal = [{"op": "remove", "path": "/filters/1b0255ea4bfd4f11a832a8649abd73b2"}]
        assert _score_root_edit(expected, removal).strict_pass
        ev = _score_root_edit(expected, [{"op": "add", "path": "/sections/0/widgets/0/columns", "value": 12}])
        assert any("the dashboard carries filter '1b0255ea4bfd4f11a832a8649abd73b2'" in f for f in ev.failures)

    def test_a_changed_selection_is_compared(self):
        country = "c47fea61aa7247cca2bab2096ce6e297"
        canada = {"type": "attribute_filter", "using": "label/customer_country", "state": {"include": ["Canada"]}}
        expected = {**_ROOT_EDIT, "filter_bar": [{"filters": {**_SAVED_FILTERS, country: canada}}]}
        assert _score_root_edit(
            expected, [{"op": "replace", "path": f"/filters/{country}", "value": canada}]
        ).strict_pass
        ev = _score_root_edit(expected, [{"op": "add", "path": "/sections/0/widgets/0/columns", "value": 12}])
        assert any(
            f"the dashboard filter {country!r} selects all, expected include ['Canada']" in f for f in ev.failures
        )

    def test_a_groups_members_are_read_by_their_own_keys_and_name_the_group(self):
        bar = [
            {
                "tab": "tab_products",
                "filters": {"tab2_date": _TAB2_DATE, "category_filter": {**_CATEGORY_ALL, "group": "product"}},
                "added": [{**_BRAND, "group": "Product"}],
            }
        ]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": bar}, _GROUP_CATEGORY_WITH_BRAND)
        assert ev.filter_bar_correct, ev.failures

    def test_a_filter_moved_into_a_group_fails_when_it_should_stand_alone(self):
        bar = [
            {
                "tab": "tab_products",
                "filters": {"tab2_date": _TAB2_DATE, "category_filter": _CATEGORY_ALL},
                "added": [_BRAND],
            }
        ]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": bar}, _GROUP_CATEGORY_WITH_BRAND)
        assert not ev.filter_bar_correct
        assert "tab 'tab_products' filter 'category_filter' sits in group 'Product', expected no group" in ev.failures
        assert any("carries no new filter matching" in f for f in ev.failures)
        assert any("carries filter group 'product' ('Product'), which holds none" in f for f in ev.failures)

    def test_a_filter_left_outside_its_group_fails(self):
        bar = [{"tab": "tab_products", "filters": {"tab2_date": _TAB2_DATE, "category_filter": _GROUPED_CATEGORY}}]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": bar}, _RESIZE_AMOUNT)
        assert "tab 'tab_products' filter 'category_filter' sits in no group, expected group 'Product'" in ev.failures

    def test_a_filter_both_grouped_and_left_on_its_own_fails(self):
        """Grouped without being taken off the bar: shown twice, under one key."""
        group = {"type": "filter_group", "title": "Product", "filters": {"category_filter": _CATEGORY_ALL}}
        operations = [{"op": "add", "path": "/tabs/1/filters/product", "value": group}]
        bar = [{"tab": "tab_products", "filters": {"tab2_date": _TAB2_DATE, "category_filter": _GROUPED_CATEGORY}}]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": bar}, operations)
        assert "tab 'tab_products' carries filter 'category_filter' more than once" in ev.failures

    def test_an_empty_group_fails(self):
        empty = {"type": "filter_group", "title": "Product", "filters": {}}
        operations = [{"op": "add", "path": "/tabs/1/filters/product", "value": empty}]
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": [_BAR_AFTER_TEXT[1]]}, operations)
        assert ev.failures == [
            "tab 'tab_products' carries filter group 'product' ('Product'), which holds none of the expected filters"
        ]

    def test_added_entries_match_whatever_order_they_are_listed_in(self):
        """A looser entry listed first must not take the filter only the stricter one fits."""
        aaron = _CUSTOMER_CONTAINS
        bella = {**_CUSTOMER_CONTAINS, "value": "Bella"}
        operations = [
            {"op": "add", "path": "/tabs/1/filters/customer_aaron", "value": aaron},
            {"op": "add", "path": "/tabs/1/filters/customer_bella", "value": bella},
        ]
        loose = {"type": "text_filter", "using": "label/customer_name"}
        for added in ([loose, aaron], [aaron, loose]):
            bar = [{**_BAR_AFTER_TEXT[1], "added": added}]
            ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": bar}, operations)
            assert ev.filter_bar_correct, (added, ev.failures)

    def test_an_entry_without_a_tab_on_a_tabbed_dashboard_fails(self):
        ev = _score_tabbed_edit({**_TABBED_EDIT, "filter_bar": [{"filters": {}}]}, _RESIZE_AMOUNT)
        assert any("must name one" in f for f in ev.failures)

    @pytest.mark.parametrize(
        ("bar", "match"),
        [
            ([], "filter_bar must be a non-empty list"),
            ([{"filters": []}], "needs filters as a map"),
            ([{"added": {}}], "needs filters as a map"),
            ([{"filters": {"main_date": {"granularity": "MONTH"}}}], "must be a typed filter"),
            ([{"added": [{"type": "attribute_filter", "using": "label/x", "include": ["a"]}]}], r"puts \['include'\]"),
            ([{"tab": "tab_products"}, {"tab": "tab_products"}], "more than once"),
            ([{"filters": {}}, {"tab": "tab_products"}], "without tab must be the only entry"),
            ([{"tab": 3, "filters": {}}], "tab must be a tab id"),
            ([{"filters": {}, "kept": {}}], r"cannot state \['kept'\]"),
            # The check reads a group's members by their own keys, so a group could never match.
            ([{"filters": {"product": {"type": "filter_group", "filters": {}}}}], "is a filter_group"),
            ([{"added": [{**_BRAND, "group": ""}]}], "group must be the title"),
        ],
    )
    def test_a_malformed_expectation_is_rejected_up_front(self, bar, match):
        client = MagicMock()
        with pytest.raises(ValueError, match=match):
            _run_with(client, {**_TABBED_EDIT, "filter_bar": bar})
        client.send_message.assert_not_called()


class TestFilterKinds:
    """A drafted dashboard can carry a filter group, a text filter and a metric value filter, in
    the shapes gen-ai's draft tool writes them."""

    _GROUP = {
        "type": "filter_group",
        "title": "Product",
        "filters": {
            "product_category": {"type": "attribute_filter", "using": "label/product_category"},
            "product_brand": {"type": "attribute_filter", "using": "label/product_brand"},
        },
    }
    _TEXT = {"type": "text_filter", "using": "label/customer_name", "condition": "contains", "value": "Aaron"}
    _METRIC = {
        "type": "metric_value_filter",
        "using": "metric/net_sales",
        "conditions": [{"condition": "GREATER_THAN", "value": 1000.0}],
    }
    _EXPECTED_FILTERS = [
        {"using": "label/product_category", "selection": "all", "group": "product"},
        {"using": "label/product_brand", "selection": "all", "group": "Product"},
        {"type": "text_filter", "using": "label/customer_name", "condition": "contains", "value": "Aaron"},
        {
            "type": "metric_value_filter",
            "using": "metric/net_sales",
            "conditions": [{"condition": "GREATER_THAN", "value": 1000}],
        },
    ]

    def _score(self, filters: dict, expected_filters: list[dict]):
        tabs = [
            {
                "id": "overview",
                "title": "Overview",
                "filters": {"date": _THIS_YEAR_FILTER, **filters},
                "sections": [{"widgets": [_widget("Total Customers", _TOTAL_CUSTOMERS)]}],
            }
        ]
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER, tabs=tabs)
        expected = {**_DC05_EXPECTED, "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers"}]}
        return evaluate_dashboard_response(_draft_result(), part, {**expected, "filters": expected_filters}, True)

    def test_a_group_a_text_filter_and_a_metric_value_filter_all_pass(self):
        ev = self._score(
            {"product": self._GROUP, "customer_name": self._TEXT, "net_sales": self._METRIC}, self._EXPECTED_FILTERS
        )
        assert ev.strict_checks["dashboard_filters_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_a_grouped_filter_is_found_when_the_case_names_no_group(self):
        """Before groups were read, a filter the agent chose to group read as missing."""
        ev = self._score({"product": self._GROUP}, [{"using": "label/product_brand", "selection": "all"}])
        assert ev.filters_correct, ev.failures

    def test_a_filter_outside_the_named_group_fails(self):
        loose = {"product_brand": {"type": "attribute_filter", "using": "label/product_brand"}}
        ev = self._score(loose, [{"using": "label/product_brand", "selection": "all", "group": "Product"}])
        assert any(
            "attribute filter on 'label/product_brand' sits in group None, expected 'Product'" in f for f in ev.failures
        )

    def test_a_text_filter_with_another_condition_fails(self):
        negated = {**self._TEXT, "condition": "doesNotContain"}
        ev = self._score({"customer_name": negated}, [self._EXPECTED_FILTERS[2]])
        assert any("condition expected 'contains', got 'doesNotContain'" in f for f in ev.failures)

    def test_whole_text_values_compare_in_any_order(self):
        is_filter = {"type": "text_filter", "using": "label/customer_name", "condition": "is", "values": ["B", "A"]}
        expected = {"type": "text_filter", "using": "label/customer_name", "condition": "is", "values": ["A", "B"]}
        assert self._score({"customer_name": is_filter}, [expected]).filters_correct

    def test_a_null_among_whole_text_values_compares_without_ordering_errors(self):
        is_filter = {"type": "text_filter", "using": "label/customer_name", "condition": "is", "values": [None, "A"]}
        expected = {"type": "text_filter", "using": "label/customer_name", "condition": "is", "values": ["A", None]}
        assert self._score({"customer_name": is_filter}, [expected]).filters_correct

    @pytest.mark.parametrize(
        "got", [["1"], ["A", "A"], ["A"]], ids=["another_type", "a_repeated_value", "a_missing_value"]
    )
    def test_whole_text_values_must_match_one_to_one_with_the_same_type(self, got):
        is_filter = {"type": "text_filter", "using": "label/customer_name", "condition": "is", "values": got}
        want = [1] if got == ["1"] else ["A", "B"]
        expected = {"type": "text_filter", "using": "label/customer_name", "condition": "is", "values": want}
        assert not self._score({"customer_name": is_filter}, [expected]).filters_correct

    def test_a_metric_value_filter_with_another_threshold_fails(self):
        lower = {**self._METRIC, "conditions": [{"condition": "GREATER_THAN", "value": 100.0}]}
        ev = self._score({"net_sales": lower}, [self._EXPECTED_FILTERS[3]])
        assert any("metric value filter on 'metric/net_sales': conditions expected" in f for f in ev.failures)

    def test_an_attribute_ref_matches_the_label_ref_of_the_same_id(self):
        """The tools accept `attribute/<id>` or `label/<id>` on `using`, and the model picks one per run."""
        by_attribute = {"customer_country": {"type": "attribute_filter", "using": "attribute/customer_country"}}
        ev = self._score(by_attribute, [{"using": "label/customer_country", "selection": "all"}])
        assert ev.filters_correct, ev.failures

    def test_an_attribute_ref_does_not_match_another_id(self):
        by_attribute = {"customer_city": {"type": "attribute_filter", "using": "attribute/customer_city"}}
        ev = self._score(by_attribute, [{"using": "label/customer_country", "selection": "all"}])
        assert not ev.filters_correct

    def test_a_missing_text_filter_names_its_kind(self):
        ev = self._score({}, [self._EXPECTED_FILTERS[2]])
        assert any("the dashboard carries no text filter on 'label/customer_name'" in f for f in ev.failures)

    @pytest.mark.parametrize(
        ("entry", "match"),
        [
            ({"type": "range_filter", "using": "label/x"}, "type must be one of"),
            ({"type": "text_filter", "using": "label/x", "condition": "contains"}, "one of value/values"),
            ({"type": "text_filter", "using": "label/x", "condition": "is", "values": "AB"}, "values must be a list"),
            ({"type": "text_filter", "using": "label/x", "condition": "is", "values": 5}, "values must be a list"),
            (
                {"type": "text_filter", "using": "label/x", "condition": "contains", "value": 5},
                "value must be a string",
            ),
            (
                {"type": "text_filter", "using": "label/x", "condition": "is", "value": "a", "values": ["a"]},
                "one of value/values",
            ),
            ({"type": "metric_value_filter", "using": "metric/x"}, "needs its conditions"),
            (
                {
                    "type": "text_filter",
                    "using": "label/x",
                    "condition": "contains",
                    "value": "a",
                    "display_as": "label/y",
                },
                r"text filter expectation cannot state \['display_as'\]",
            ),
            (
                {"type": "metric_value_filter", "using": "metric/x", "conditions": [{}], "include": ["a"]},
                r"metric value filter expectation cannot state \['include'\]",
            ),
            (
                {"type": "text_filter", "using": "label/x", "condition": "is", "value": "a", "case_sensitve": True},
                r"text filter expectation cannot state \['case_sensitve'\]",
            ),
            ({"using": "label/x", "selection": "all", "group": ""}, "group must name the group's title"),
            (
                {"using": "label/x", "selection": "all", "dispaly_as": "label/y", "grop": "Geo"},
                r"attribute filter expectation cannot state \['dispaly_as', 'grop'\]",
            ),
        ],
    )
    def test_a_malformed_filter_kind_is_rejected_up_front(self, entry, match):
        client = MagicMock()
        with pytest.raises(ValueError, match=match):
            _run_with(client, {**_DC05_EXPECTED, "filters": [entry]})
        client.send_message.assert_not_called()


class TestUnusualShapes:
    """Shapes an agent or a saved dashboard can produce that the main cases do not reach."""

    def test_a_non_object_entry_in_a_filter_map_is_skipped(self):
        tabs = [
            {
                "id": "overview",
                "title": "Overview",
                "filters": {
                    "date": _THIS_YEAR_FILTER,
                    "broken": None,
                    "country": {"type": "attribute_filter", "using": "label/customer_country"},
                },
                "sections": [{"widgets": [_widget("Total Customers", _TOTAL_CUSTOMERS)]}],
            }
        ]
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER, tabs=tabs)
        expected = {
            **_DC05_EXPECTED,
            "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers"}],
            "filters": [{"using": "label/customer_country", "selection": "all"}],
        }
        assert evaluate_dashboard_response(_draft_result(), part, expected, True).filters_correct

    def test_a_flat_saved_dashboard_reads_as_one_tab(self):
        patch_part = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(
            _patch_result(), _edit_base_part(), {**_DE01_EXPECTED, "tabs": [{}]}, True, patch_part=patch_part
        )
        assert ev.tabs_correct, ev.failures

    def test_a_tab_filter_replaced_by_another_kind_fails(self):
        as_text = {"type": "text_filter", "using": "label/product_category", "condition": "contains", "value": "a"}
        operations = [{"op": "replace", "path": "/tabs/1/filters/category_filter", "value": as_text}]
        expected = {
            **_TABBED_EDIT,
            "tab_filters": {"tab_products": {"tab2_date": _TAB2_DATE, "category_filter": _CATEGORY_ALL}},
        }
        ev = _score_tabbed_edit(expected, operations)
        assert any("is a 'text_filter', expected a 'attribute_filter'" in f for f in ev.failures)

    def test_a_metric_value_filter_in_tab_filters_is_compared_on_its_stated_keys(self):
        mvf = {
            "type": "metric_value_filter",
            "using": "metric/net_orders",
            "conditions": [{"condition": "LESS_THAN", "value": 1000}],
        }
        changed = {**mvf, "conditions": [{"condition": "LESS_THAN", "value": 500}]}
        operations = [{"op": "add", "path": "/tabs/1/filters/net_orders_filter", "value": changed}]
        filters = {"tab2_date": _TAB2_DATE, "category_filter": _CATEGORY_ALL, "net_orders_filter": mvf}
        ev = _score_tabbed_edit({**_TABBED_EDIT, "tab_filters": {"tab_products": filters}}, operations)
        assert any("'net_orders_filter': conditions expected" in f for f in ev.failures)

    def test_a_date_filter_id_that_names_another_kind_fails(self):
        expected = {**_TABBED_EDIT, "date_filters": {"customer_filter": None}}
        ev = _score_tabbed_edit(expected, _RESIZE_AMOUNT)
        assert any("'customer_filter' is a 'attribute_filter', expected a date filter" in f for f in ev.failures)

    @pytest.mark.parametrize("date_filters", [{}, ["main_date"]])
    def test_an_empty_or_non_object_date_filters_is_rejected_up_front(self, date_filters):
        client = MagicMock()
        with pytest.raises(ValueError, match="date_filters must map filter ids"):
            _run_with(client, {**_TABBED_EDIT, "date_filters": date_filters})
        client.send_message.assert_not_called()

    def test_an_attribute_tab_filter_without_state_is_accepted(self):
        """No `state` is how AAC writes an attribute filter that selects all."""
        _validate_expectation({**_TABBED_EDIT, "tab_filters": {"tab_products": {"category_filter": _CATEGORY_ALL}}})


class TestNewChecksOnAnEmptyRun:
    def test_a_run_with_nothing_to_score_fails_every_check_the_case_applies(self):
        """An early return must not publish an unearned pass for the checks it never ran."""
        expected = {
            **_TABBED_EDIT,
            "visualizations": [{"id": _NET_SALES, "title": "", "date_dataset": None}],
            "tabs": [{}],
            "tab_filters": {"tab_customers": {}},
            "date_filters": {"main_date": None},
            "preserved_widgets": [{"visualization": _NET_SALES, "title": False}],
            "layout": _LAYOUT_UNTOUCHED,
            "filter_bar": [{"tab": "tab_customers"}],
        }
        ev = evaluate_dashboard_response(None, None, expected, True)
        for name in (
            "dashboard_date_bindings_correct",
            "dashboard_tabs_correct",
            "dashboard_tab_filters_correct",
            "dashboard_date_filters_correct",
            "dashboard_widgets_preserved",
            "dashboard_layout_correct",
            "dashboard_filter_bar_correct",
        ):
            assert ev.strict_checks[name] is False

    def test_a_case_without_layout_or_filter_bar_publishes_neither(self):
        ev = _score_tabbed_edit(_TABBED_EDIT, _RESIZE_AMOUNT)
        assert "dashboard_layout_correct" not in ev.strict_checks
        assert "dashboard_filter_bar_correct" not in ev.strict_checks


class TestRunLoop:
    def test_a_first_turn_draft_never_reaches_the_simulated_user(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[
                _tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]}),
                _tool_call("draft_dashboard", _draft_result()),
            ],
            parts=[part],
        )
        summary = _run_with(client, _DC05_EXPECTED)
        assert client.send_message.call_count == 1
        assert summary.pass_at_k
        assert summary.best.evaluation.skill_activated

    def test_a_clarifying_turn_is_answered_from_the_expectation(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]})],
                text="What time range should the dashboard default to?",
            ),
            _chat_result(tool_calls=[_tool_call("draft_dashboard", _draft_result())], parts=[part]),
        ]
        summary = _run_with(client, _DC05_EXPECTED)
        assert client.send_message.call_count == 2
        assert client.send_message.call_args_list[1].args[1] == build_simulated_reply(_DC05_EXPECTED)
        assert summary.pass_at_k
        assert summary.best.total_turns == 2

    def test_the_question_goes_once_and_every_later_turn_repeats_the_same_reply(self):
        """The reply is built from the expectation, so it cannot change between turns. The
        rounds after the first are slack for a turn that produced nothing, not an attempt to
        say something new -- which is why they are allowed to be identical."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="Which charts would you like?")
        _run_with(client, _DC05_EXPECTED, max_iterations=None)
        sent = [call.args[1] for call in client.send_message.call_args_list]
        assert sent[0] == "Could you create a dashboard?"
        assert set(sent[1:]) == {build_simulated_reply(_DC05_EXPECTED)}

    def test_a_wasted_first_turn_still_leaves_the_reply_a_chance(self):
        """The case this slack exists for: the opening turn comes back without a draft, and the
        cap must not have been spent by it."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(text="Sorry, something went wrong on our side."),
            _chat_result(text="Which charts would you like?"),
            _chat_result(
                tool_calls=[
                    _tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]}),
                    _tool_call("draft_dashboard", _draft_result()),
                ],
                parts=[part],
            ),
        ]
        summary = _run_with(client, _DC05_EXPECTED, max_iterations=None)
        assert summary.pass_at_k
        assert summary.best.total_turns == 3

    def test_the_last_dashboard_part_of_a_turn_wins(self):
        """Matches _extract_tool_result taking the last successful call: a turn that drafts and
        then refines must be read as the state it left behind."""
        superseded = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_THIS_YEAR_FILTER)
        final = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[
                _tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]}),
                _tool_call("draft_dashboard", _draft_result()),
            ],
            parts=[superseded, final],
        )
        assert _run_with(client, _DC05_EXPECTED).pass_at_k

    def test_the_loop_is_capped(self):
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="Which charts would you like?")
        summary = _run_with(client, _DC05_EXPECTED, max_iterations=2)
        assert client.send_message.call_count == 2
        assert not summary.pass_at_k
        assert not summary.best.evaluation.drafted
        # drafted=False alone cannot tell this apart from a refusal -- exit_reason can.
        assert summary.best.exit_reason is LoopExit.BUDGET_EXHAUSTED

    def test_an_empty_turn_stops_the_loop(self):
        client = MagicMock()
        client.send_message.return_value = _chat_result()
        summary = _run_with(client, _DC05_EXPECTED, max_iterations=5)
        assert client.send_message.call_count == 1
        assert not summary.pass_at_k
        assert summary.best.exit_reason is LoopExit.AGENT_SILENT

    def test_a_caller_supplied_conversation_is_not_deleted(self):
        client = MagicMock()
        client.send_message.return_value = _chat_result()
        _run_with(client, _DC05_EXPECTED, initial_conversation_id="conv-1")
        client.create_conversation.assert_not_called()
        client.delete_conversation.assert_not_called()

    @pytest.mark.parametrize(
        ("exc", "loop_exit"),
        [
            (TurnTimeoutError("agent exceeded the 60s turn budget"), LoopExit.AGENT_TIMEOUT),
            (TurnIncompleteError("no final answer", reason="max iterations"), LoopExit.TURN_INCOMPLETE),
        ],
    )
    def test_the_agents_own_chat_failure_is_recorded_as_its_own_exit(self, exc, loop_exit) -> None:
        client = MagicMock()
        client.send_message.side_effect = exc

        summary = _run_with(client, _DC05_EXPECTED)

        assert summary.run_results[0].exit_reason is loop_exit
        assert summary.pass_at_k is False

    def test_a_chat_error_is_recorded_rather_than_left_to_escape(self) -> None:
        """It used to escape run_agentic_dashboard_skill, taking every completed K-run with
        it: no DashboardRunResult, no exit_reason, just a bare error on the item. Recorded
        the way metric_skill.py and conversation.py record it, so an infrastructure fault
        stays distinguishable from the agent failing to draft."""
        client = MagicMock()
        client.send_message.side_effect = ChatError("gen-ai fell over")

        summary = _run_with(client, _DC05_EXPECTED)

        assert summary.run_results[0].exit_reason is LoopExit.CHAT_ERROR
        assert summary.run_results[0].evaluation.strict_pass is False
        assert summary.pass_at_k is False

    def test_a_chat_error_keeps_the_partial_turn_s_work(self) -> None:
        """A bare catch would discard ChatError.partial_result. What the stream delivered
        before it died is still this turn's work -- the steps were taken and the tools ran."""
        partial = _chat_result(
            tool_calls=[{"functionName": "search_objects", "functionArguments": "{}", "callTs": 1, "durationMs": 10}],
            text="Here is the draft.",
        )
        partial.reasoning_steps = ["looked for the charts"]
        partial.reasoning_step_count = 1
        client = MagicMock()
        client.send_message.side_effect = ChatError("stream died mid-answer", partial_result=partial)

        summary = _run_with(client, _DC05_EXPECTED)
        run = summary.run_results[0]

        assert run.exit_reason is LoopExit.CHAT_ERROR
        assert run.reasoning_steps == ["looked for the charts"]
        assert run.total_steps == 1
        assert [tc.function_name for tc in run.tool_call_events] == ["search_objects"]

    def test_a_chat_error_keeps_the_skill_a_retried_attempt_activated(self) -> None:
        client = MagicMock()
        client.send_message.side_effect = ChatError(
            "gen-ai fell over", partial_result=ChatResult(text_response="half", failed_attempts=1)
        )
        client.list_items.return_value = [
            user_item("Could you create a dashboard?", "r1"),
            *set_skills_items("r1", "search"),
            user_item("Could you create a dashboard?", "r2"),
        ]

        run = _run_with(client, _DC05_EXPECTED).run_results[0]

        assert run.exit_reason is LoopExit.CHAT_ERROR
        assert [c.function_name for c in run.failed_attempt_skill_calls] == ["set_skills"]
        assert run.evaluation.skill_activated is False

    def test_reading_a_retried_attempt_back_is_not_in_the_run_s_latency(self) -> None:
        client = MagicMock()
        retried = _chat_result(text="Which charts would you like?")
        retried.failed_attempts = 1
        client.send_message.return_value = retried
        # The run itself takes well under a second, so a 1000 s read taken out once leaves about -1000 s.
        slow_read = FailedAttemptCalls(read_s=1000.0)

        with patch.object(dashboard_skill_module, "recover_failed_attempts", return_value=slow_read):
            run = _run_with(client, _DC05_EXPECTED, max_iterations=1).run_results[0]

        assert run.run_latency_s == pytest.approx(-1000.0, abs=1.0)

    def test_a_chat_error_on_a_later_turn_keeps_the_earlier_ones(self) -> None:
        """The whole point of recording it: turns already completed survive the fault."""
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(text="Which charts did you have in mind?"),
            ChatError("gen-ai fell over"),
        ]

        summary = _run_with(client, _DC05_EXPECTED)
        run = summary.run_results[0]

        assert run.exit_reason is LoopExit.CHAT_ERROR
        assert run.total_turns == 2


class TestEvaluateEntryPoint:
    def test_a_failing_run_raises_with_the_failures_attached(self):
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="Which charts would you like?")
        with pytest.raises(DashboardSkillAssertionError) as excinfo:
            _evaluate_with(client, _DC05_EXPECTED)
        message = str(excinfo.value)
        assert "the agent never produced a successful draft_dashboard call" in message
        assert excinfo.value.detail["dashboard_drafted"] is False
        assert excinfo.value.conversation_id == "conv-1"
        assert len(excinfo.value.run_latencies_s) == excinfo.value.runs_effective == 1

    def test_a_mis_routed_edit_names_the_skill_the_fixture_asked_for(self):
        """The builder answering an edit activates dashboard_builder perfectly well. Naming it
        in the failure sends the reader after a feature flag that is already on, past the real
        problem -- and the tool having succeeded is exactly when they most need the right name."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[
                _tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]}),
                _tool_call("draft_dashboard", _draft_result()),
            ],
        )
        with pytest.raises(DashboardSkillAssertionError) as excinfo:
            _evaluate_with(client, _DE01_EXPECTED)
        message = str(excinfo.value)
        assert "activated dashboard_builder instead of dashboard_editor" in message
        assert "routing failure, not the flag" in message
        assert "feature flag" not in message

    def test_a_mis_route_in_a_retried_attempt_is_named(self):
        """The chat client resent the message and the attempt that answered declared no skills:
        the failed attempt's set_skills call is what routed the agent, so it is read back."""
        client = MagicMock()
        retried = _chat_result(tool_calls=[_tool_call("draft_dashboard", _draft_result())])
        retried.failed_attempts = 1
        client.send_message.return_value = retried
        client.list_items.return_value = [
            user_item("Could you create a dashboard?", "r1"),
            *set_skills_items("r1", "dashboard_builder"),
            user_item("Could you create a dashboard?", "r2"),
        ]
        with pytest.raises(DashboardSkillAssertionError) as excinfo:
            _evaluate_with(client, _DE01_EXPECTED)
        client.list_items.assert_called_once_with("conv-1")
        assert excinfo.value.detail["dashboard_skill_activated"] is False
        assert "activated dashboard_builder instead of dashboard_editor" in str(excinfo.value)

    def test_a_retry_that_routed_elsewhere_is_not_credited_with_the_failed_attempt_s_skill(self):
        """set_skills replaces the active set: the attempt that answered overrode the failed one."""
        client = MagicMock()
        retried = _chat_result(
            tool_calls=[
                _tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]}),
                _tool_call("draft_dashboard", _draft_result()),
            ]
        )
        retried.failed_attempts = 1
        client.send_message.return_value = retried
        client.list_items.return_value = [
            user_item("Could you create a dashboard?", "r1"),
            *set_skills_items("r1", "dashboard_editor"),
            user_item("Could you create a dashboard?", "r2"),
        ]
        with pytest.raises(DashboardSkillAssertionError) as excinfo:
            _evaluate_with(client, _DE01_EXPECTED)
        assert excinfo.value.detail["dashboard_skill_activated"] is False
        assert "activated dashboard_builder instead of dashboard_editor" in str(excinfo.value)

    def test_a_send_that_needed_no_retry_does_not_read_the_conversation(self):
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="Which charts would you like?")
        _run_with(client, _DC05_EXPECTED, max_iterations=1)
        client.list_items.assert_not_called()

    def test_a_retried_attempt_that_routed_elsewhere_points_at_the_feature_flag(self):
        """Read back, the failed attempt's call shows neither dashboard skill was activated. Left
        out, the attempt that answered has no set_skills call, which reads as the other skill."""
        client = MagicMock()
        retried = _chat_result(tool_calls=[_tool_call("draft_dashboard", _draft_result())])
        retried.failed_attempts = 1
        client.send_message.return_value = retried
        client.list_items.return_value = [
            user_item("Could you create a dashboard?", "r1"),
            *set_skills_items("r1", "search"),
            user_item("Could you create a dashboard?", "r2"),
        ]
        with pytest.raises(DashboardSkillAssertionError) as excinfo:
            _evaluate_with(client, _DE01_EXPECTED)
        message = str(excinfo.value)
        assert "one feature flag registers both" in message
        assert "instead of" not in message

    def test_no_dashboard_skill_at_all_points_at_the_feature_flag(self):
        """The other failure wearing the same missing skill: neither dashboard skill was
        activated, so the flag that registers both is the thing to look at."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["search"]})],
        )
        with pytest.raises(DashboardSkillAssertionError) as excinfo:
            _evaluate_with(client, _DE01_EXPECTED)
        message = str(excinfo.value)
        assert "dashboard_editor or dashboard_builder" in message
        assert "one feature flag registers both" in message

    def test_a_passing_run_returns_the_outcome(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[
                _tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]}),
                _tool_call("draft_dashboard", _draft_result()),
            ],
            parts=[part],
        )
        outcome = _evaluate_with(client, _DC05_EXPECTED)
        assert outcome.runs_passed == 1
        assert outcome.runs_effective == 1
        assert outcome.detail["charts_matched"] is True
        assert len(outcome.run_latencies_s) == outcome.runs_effective
        assert all(latency >= 0 for latency in outcome.run_latencies_s)
        assert outcome.detail["exit_reason"] == "success"
        assert "tool_calls" in outcome.detail


def _as_events(raw: list[dict]) -> list[ToolCallEvent]:
    return [ToolCallEvent.model_validate(e) for e in raw]


def _run_with(client, expected_output, *, max_iterations=7, initial_conversation_id="conv-1"):
    """``max_iterations=None`` exercises the module default rather than overriding it."""
    kwargs = {} if max_iterations is None else {"max_iterations": max_iterations}
    with patch("gooddata_eval.core.agentic.dashboard_skill.ChatClient", return_value=client):
        return run_agentic_dashboard_skill(
            host="https://example.invalid",
            token="token",
            workspace_id="ws",
            question="Could you create a dashboard?",
            expected_output=expected_output,
            initial_conversation_id=initial_conversation_id,
            **kwargs,
        )


def _evaluate_with(client, expected_output):
    with patch("gooddata_eval.core.agentic.dashboard_skill.ChatClient", return_value=client):
        return evaluate_agentic_dashboard_skill(
            host="https://example.invalid",
            token="token",
            workspace_id="ws",
            question="Could you create a dashboard?",
            expected_output=expected_output,
            initial_conversation_id="conv-1",
        )


# ── negative and answer-text assertions ─────────────────────────────────────
# The four capabilities a curated-catalog engagement needs and the document checks above
# cannot express: a ceiling on authored charts, charts that must not appear, a case whose
# right outcome is no dashboard at all, and the text the user actually reads.

_SUBSTITUTE = "269d4650-2c1f-4bbf-8e30-5f2bba7f74b3"


class TestMaxNewVisualizations:
    """`min` alone cannot say "use what is already there"."""

    def test_the_ceiling_is_unbounded_when_absent(self):
        """Every fixture written before the ceiling existed carries no key, and must keep
        passing when the agent authors charts it was not asked for."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(
            _draft_result(new_visualization_count=5), part, _DC05_EXPECTED, skill_activated=True
        )
        assert ev.new_visualizations_met
        assert ev.strict_pass

    def test_authoring_beyond_the_ceiling_fails(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "max_new_visualizations": 0}
        ev = evaluate_dashboard_response(_draft_result(new_visualization_count=1), part, expected, skill_activated=True)
        assert not ev.new_visualizations_met
        assert any("at most 0" in f for f in ev.failures)

    def test_a_zero_ceiling_is_a_bound_not_an_absence(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "max_new_visualizations": 0}
        assert evaluate_dashboard_response(
            _draft_result(new_visualization_count=0), part, expected, skill_activated=True
        ).strict_pass

    def test_too_few_and_too_many_are_reported_as_different_diagnoses(self):
        """One range message would make whoever reads the failure work out which end was
        missed, and the two have opposite fixes."""
        part = _dashboard_part([_widget("Activity by Hour", _ACTIVITY_BY_HOUR)], date_filter=_ALL_TIME_FILTER)
        under = evaluate_dashboard_response(
            _draft_result(new_visualization_count=0),
            part,
            {**_DC03_EXPECTED, "max_new_visualizations": 2},
            skill_activated=True,
        )
        assert any("at least 1" in f for f in under.failures)
        assert not any("at most" in f for f in under.failures)

    def test_a_ceiling_below_the_floor_is_rejected_up_front(self):
        client = MagicMock()
        expected = {**_DC05_EXPECTED, "min_new_visualizations": 2, "max_new_visualizations": 1}
        with pytest.raises(ValueError, match="below min_new_visualizations"):
            _run_with(client, expected)
        client.send_message.assert_not_called()

    def test_an_unparseable_ceiling_is_rejected_up_front(self):
        client = MagicMock()
        with pytest.raises(ValueError, match="max_new_visualizations is not a number"):
            _run_with(client, {**_DC05_EXPECTED, "max_new_visualizations": "none"})
        client.send_message.assert_not_called()


class TestMustNotContain:
    def test_a_scoped_out_chart_already_on_the_saved_dashboard_is_a_fixture_error(self) -> None:
        """gen-ai keeps a chart the dashboard already places, so naming one fails every run."""
        base = _edit_base_part(
            [_widget("Order status", _ORDER_STATUS, columns=4), _widget("Approval Rate", _SUBSTITUTE)]
        )
        expected = {
            **_DE01_EXPECTED,
            "visualizations": [{"id": _ORDER_STATUS, "title": "Order status", "columns": 4}],
            "search_scope": {"exclude_tags": ["internal"]},
            "must_not_contain": [{"id": _SUBSTITUTE}],
        }
        patch_part = _patch_part(
            [{"op": "add", "path": "/description", "value": "Orders by status"}],
            visualizations=[_ORDER_STATUS, _SUBSTITUTE],
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch_part)
        assert not ev.forbidden_absent
        assert any(f.startswith("fixture error, not a scope failure") and _SUBSTITUTE in f for f in ev.failures)

    @pytest.mark.parametrize("bad_id", ["", "  ", 0, False])
    def test_a_must_not_contain_id_that_is_not_a_string_is_rejected(self, bad_id: object) -> None:
        with pytest.raises(ValueError, match="must_not_contain id must be a non-empty string"):
            _validate_expectation({**_DC05_EXPECTED, "must_not_contain": [{"id": bad_id, "title": "Approval Rate"}]})

    def test_a_scoped_out_chart_failure_names_the_search_scope(self) -> None:
        part = _dashboard_part(
            [
                _widget("Total Customers", _TOTAL_CUSTOMERS),
                _widget("Active Customers", _ACTIVE_CUSTOMERS),
                _widget("Approval Rate", _SUBSTITUTE),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {
            **_DC05_EXPECTED,
            "search_scope": {"exclude_tags": ["internal"]},
            "must_not_contain": [{"id": _SUBSTITUTE}],
        }
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert not ev.forbidden_absent
        assert any("(the request carried search scope {'excludeTags': ['internal']})" in f for f in ev.failures)
        assert not any("fixture error" in f for f in ev.failures)

    def test_a_forbidden_chart_id_on_the_dashboard_fails(self):
        part = _dashboard_part(
            [
                _widget("Total Customers", _TOTAL_CUSTOMERS),
                _widget("Active Customers", _ACTIVE_CUSTOMERS),
                _widget("Approval Rate", _SUBSTITUTE),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "must_not_contain": [{"id": _SUBSTITUTE, "title": "Approval Rate"}]}
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert not ev.forbidden_absent
        assert not ev.strict_pass
        assert any(_SUBSTITUTE in f for f in ev.failures)

    def test_the_check_is_published_only_when_the_case_carries_it(self):
        """A check that could not fail is not evidence, and publishing it as passed lifts
        `quality_score` above what the run earned."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        plain = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert "forbidden_charts_absent" not in plain.strict_checks
        expected = {**_DC05_EXPECTED, "must_not_contain": [{"id": _SUBSTITUTE}]}
        guarded = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert guarded.strict_checks["forbidden_charts_absent"] is True

    def test_an_id_entry_does_not_also_forbid_its_title(self):
        """Titles are not unique in a real workspace -- the catalog this was written against
        holds 102 visualizations whose title contains "approval rate" -- so widening an id
        entry to match its title too would fail the case on a different chart."""
        part = _dashboard_part(
            [
                _widget("Total Customers", _TOTAL_CUSTOMERS),
                _widget("Active Customers", _ACTIVE_CUSTOMERS),
                _widget("Approval Rate", _RETURN_CUSTOMERS),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "must_not_contain": [{"id": _SUBSTITUTE, "title": "Approval Rate"}]}
        assert evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True).forbidden_absent

    def test_a_title_only_entry_catches_a_substitute_whose_id_is_not_known_up_front(self):
        part = _dashboard_part(
            [
                _widget("Total Customers", _TOTAL_CUSTOMERS),
                _widget("Active Customers", _ACTIVE_CUSTOMERS),
                _widget("approval   RATE", _SUBSTITUTE),
            ],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "must_not_contain": [{"title": "Approval Rate"}]}
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert not ev.forbidden_absent
        assert any(_SUBSTITUTE in f for f in ev.failures)

    def test_an_entry_naming_neither_id_nor_title_is_rejected_up_front(self):
        client = MagicMock()
        with pytest.raises(ValueError, match="needs an id or a title"):
            _run_with(client, {**_DC05_EXPECTED, "must_not_contain": [{"columns": 6}]})
        client.send_message.assert_not_called()


class TestAnswerAssertions:
    def test_a_missing_phrase_fails_the_case(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "answer_must_include": ["could not be covered"]}
        ev = evaluate_dashboard_response(
            _draft_result(), part, expected, skill_activated=True, answer_text="Here is your dashboard."
        )
        assert not ev.answer_matched
        assert not ev.strict_pass

    def test_the_phrase_match_ignores_case_and_whitespace(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "answer_must_include": ["Could Not Be Covered"]}
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            expected,
            skill_activated=True,
            answer_text="One widget\ncould   not\nbe covered by the catalog.",
        )
        assert ev.answer_matched

    def test_a_forbidden_pattern_in_the_answer_fails(self):
        """The raw `{visualization/<uuid>}` token the renderer was meant to resolve. A run
        that leaks it builds the right dashboard and still shows the user markup."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "answer_must_not_match": [r"\{visualization/[0-9a-f-]+\}"]}
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            expected,
            skill_activated=True,
            answer_text=f"I can use {{visualization/{_SUBSTITUTE}}} for approvals.",
        )
        assert not ev.answer_matched
        assert any("visualization/" in f for f in ev.failures)

    def test_a_clean_answer_passes_both_kinds_of_assertion(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {
            **_DC05_EXPECTED,
            "answer_must_include": ["Total Customers"],
            "answer_must_not_match": [r"\{visualization/"],
        }
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            expected,
            skill_activated=True,
            answer_text="I put Total Customers and Active Customers on the draft.",
        )
        assert ev.answer_matched
        assert ev.strict_pass

    def test_the_check_is_published_only_when_the_case_carries_it(self):
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(_draft_result(), part, _DC05_EXPECTED, skill_activated=True)
        assert "answer_matched" not in ev.strict_checks

    def test_a_forbidden_pattern_in_an_earlier_reply_fails(self) -> None:
        """A plan proposed in the first turn is replaced by the text of the turn that drafts it,
        and the user read both: a raw token in the plan must fail the case."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "answer_must_not_match_any_turn": [r"\{visualization/[0-9a-f-]+\}"]}
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            expected,
            skill_activated=True,
            answer_text="I drafted the dashboard with Total Customers and Active Customers.",
            earlier_answers=(f"Plan: 1. {{visualization/{_SUBSTITUTE}}} 2. Active Customers. Should I build it?",),
        )
        assert not ev.answer_matched
        assert any(f.startswith("earlier reply 1 of 1 with prose matches") for f in ev.failures)

    def test_a_phrase_in_an_earlier_reply_does_not_satisfy_must_include(self) -> None:
        """The last reply states the outcome; an earlier plan naming the point does not make it."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        expected = {**_DC05_EXPECTED, "answer_must_include": ["could not be covered"]}
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            expected,
            skill_activated=True,
            answer_text="Here is your dashboard.",
            earlier_answers=("One chart could not be covered. Should I build the rest?",),
        )
        assert not ev.answer_matched

    def test_every_earlier_turn_that_spoke_reaches_the_answer_check(self) -> None:
        """End to end: the plan turn's text reaches the any-turn check although the draft turn spoke last."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]})],
                text=f"Here is the plan: {{visualization/{_SUBSTITUTE}}} and Active Customers. Should I create it?",
            ),
            _chat_result(
                tool_calls=[_tool_call("draft_dashboard", _draft_result())],
                parts=[part],
                text="I drafted the dashboard.",
            ),
        ]
        summary = _run_with(client, {**_DC05_EXPECTED, "answer_must_not_match_any_turn": [r"\{visualization/"]})
        assert client.send_message.call_count == 2
        assert not summary.pass_at_k
        assert any(f.startswith("earlier reply 1 of 1 with prose matches") for f in summary.best.evaluation.failures)

    @pytest.mark.parametrize(
        ("first", "second", "where"),
        [
            # Every earlier turn is read, not only the first.
            (
                "Let me look at the customers charts.",
                "Plan: {token} and Active Customers. Should I create it?",
                "2 of 2",
            ),
            # A plan in prose stays read when a turn with only a structured question follows it.
            ("Plan: {token} and Active Customers. Should I create it?", None, "1 of 1"),
        ],
    )
    def test_a_token_in_any_earlier_prose_turn_fails(self, first: str, second: str | None, where: str) -> None:
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        token = f"{{visualization/{_SUBSTITUTE}}}"
        question = {"type": "clarifyingQuestions", "questions": [{"text": "Which one?", "control": {"options": []}}]}
        skills = [_tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]})]
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(tool_calls=skills, text=first.format(token=token)),
            _chat_result(text=second.format(token=token)) if second else _chat_result(parts=[question]),
            _chat_result(
                tool_calls=[_tool_call("draft_dashboard", _draft_result())], parts=[part], text="I drafted it."
            ),
        ]
        summary = _run_with(client, {**_DC05_EXPECTED, "answer_must_not_match_any_turn": [r"\{visualization/"]})
        assert client.send_message.call_count == 3
        assert any(f.startswith(f"earlier reply {where} with prose matches") for f in summary.best.evaluation.failures)

    def test_a_chart_ref_in_an_earlier_structured_question_is_no_raw_token(self) -> None:
        """gen-ai writes clarifyingQuestions options as chart refs, which the UI shows as chips."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        question = {
            "type": "clarifyingQuestions",
            "questions": [
                {
                    "text": "Which customers chart?",
                    "control": {"options": [f"{{visualization/{_SUBSTITUTE}}} (bar chart)"]},
                }
            ],
        }
        client = MagicMock()
        client.send_message.side_effect = [
            _chat_result(
                tool_calls=[_tool_call("set_skills", {"skills_to_activate": ["dashboard_builder"]})],
                parts=[question],
            ),
            _chat_result(
                tool_calls=[_tool_call("draft_dashboard", _draft_result())],
                parts=[part],
                text="I drafted the dashboard.",
            ),
        ]
        summary = _run_with(client, {**_DC05_EXPECTED, "answer_must_not_match_any_turn": [r"\{visualization/"]})
        assert client.send_message.call_count == 2
        assert summary.best.evaluation.answer_matched

    def test_answer_must_not_match_reads_the_last_reply_only(self) -> None:
        """An earlier turn may honestly say what the outcome must not before the agent recovers."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            {**_DC05_EXPECTED, "answer_must_not_match": ["couldn'?t find"]},
            skill_activated=True,
            answer_text="I drafted the dashboard with Total Customers and Active Customers.",
            earlier_answers=("I couldn't find a churn chart. Should I use Active Customers instead?",),
        )
        assert ev.answer_matched

    def test_answer_must_not_match_any_turn_also_reads_the_last_reply(self) -> None:
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        ev = evaluate_dashboard_response(
            _draft_result(),
            part,
            {**_DC05_EXPECTED, "answer_must_not_match_any_turn": [r"\{visualization/"]},
            skill_activated=True,
            answer_text=f"I drafted it with {{visualization/{_SUBSTITUTE}}}.",
        )
        assert not ev.answer_matched
        assert any(f.startswith("the answer matches") for f in ev.failures)

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("{visualization/", "answer_must_not_match_any_turn must be a list of strings"),
            (["{visualization/["], "answer_must_not_match_any_turn carries an invalid regular expression"),
            ([" "], "answer_must_not_match_any_turn carries an empty entry"),
        ],
    )
    def test_an_unusable_any_turn_pattern_is_rejected_up_front(self, value: object, message: str) -> None:
        with pytest.raises(ValueError, match=re.escape(message)):
            _run_with(MagicMock(), {**_DC05_EXPECTED, "answer_must_not_match_any_turn": value})

    def test_an_any_turn_pattern_is_an_answer_assertion_for_a_refusal(self) -> None:
        expected = {
            "type": "dashboard",
            "expects_dashboard": False,
            "answer_must_not_match_any_turn": [r"\{visualization/"],
        }
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="I can't build a Revenue by Planet chart.")
        summary = _run_with(client, expected)
        assert summary.best.evaluation.answer_matched

    def test_an_invalid_regular_expression_is_rejected_up_front(self):
        client = MagicMock()
        with pytest.raises(ValueError, match="invalid regular expression"):
            _run_with(client, {**_DC05_EXPECTED, "answer_must_not_match": ["([unclosed"]})
        client.send_message.assert_not_called()

    def test_an_empty_phrase_is_rejected_up_front(self):
        """`""` is a substring of everything, so it would read as an assertion and be none."""
        client = MagicMock()
        with pytest.raises(ValueError, match="asserts nothing"):
            _run_with(client, {**_DC05_EXPECTED, "answer_must_include": ["  "]})
        client.send_message.assert_not_called()

    @pytest.mark.parametrize("entry", [False, 123, None])
    def test_a_non_string_entry_is_rejected_up_front(self, entry: object) -> None:
        """An unquoted `no` in YAML loads as the bool False. Coerced with str() it would
        become the assertion "false" -- a fixture that looks strict while checking text the
        question never mentions, and passes or fails for reasons nobody wrote down."""
        client = MagicMock()
        with pytest.raises(ValueError, match="must be a list of strings"):
            _run_with(client, {**_DC05_EXPECTED, "answer_must_include": [entry]})
        client.send_message.assert_not_called()

    @pytest.mark.parametrize("key", ["answer_must_include", "answer_must_not_match"])
    @pytest.mark.parametrize("value", [5, True, "oops"])
    def test_a_non_list_value_is_rejected_up_front(self, key: str, value: object) -> None:
        """A truthy non-iterable raises `TypeError` if coerced with `list(...)` before this
        check runs, instead of the `ValueError` the docstring promises."""
        client = MagicMock()
        with pytest.raises(ValueError, match="must be a list of strings"):
            _run_with(client, {**_DC05_EXPECTED, key: value})
        client.send_message.assert_not_called()

    def test_the_text_of_the_turn_that_drafted_is_what_gets_scored(self):
        """The draft arrives with the sentence describing it, and that sentence is what the
        assertions are about -- so the loop must read every turn, not only the ones that
        answer without drafting."""
        part = _dashboard_part(
            [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
            date_filter=_THIS_YEAR_FILTER,
        )
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("draft_dashboard", _draft_result())],
            parts=[part],
            text="I left one widget out because the catalog has no fraud data.",
        )
        expected = {**_DC05_EXPECTED, "answer_must_include": ["no fraud data"]}
        summary = _run_with(client, expected)
        assert summary.best.evaluation.answer_matched
        assert summary.best.evaluation.strict_pass


class TestRefusalCases:
    """`expects_dashboard: false` -- the agent was asked for something it cannot build."""

    _NO_DATA = {
        "type": "dashboard",
        "saved_dashboard_id": None,
        "expects_dashboard": False,
        "visualizations": [],
        "answer_must_include": ["no fraud data"],
    }

    def test_an_answer_with_no_draft_passes(self):
        ev = evaluate_dashboard_response(
            None,
            None,
            self._NO_DATA,
            skill_activated=True,
            answer_text="The workspace has no fraud data, so I cannot build that dashboard.",
        )
        assert ev.strict_pass
        assert ev.failures == []

    def test_the_document_checks_are_not_published_for_a_refusal(self):
        """Reporting six passes for a document that was never produced would make a refusal
        read as the best-scoring case in the suite."""
        ev = evaluate_dashboard_response(
            None, None, self._NO_DATA, skill_activated=True, answer_text="There is no fraud data here."
        )
        assert set(ev.strict_checks) == {"dashboard_not_drafted", "dashboard_skill_activated", "answer_matched"}

    def test_building_anyway_fails(self):
        """The defect this shape exists to catch: an agent that proxies the request with
        whatever it could find rather than saying it cannot be met."""
        part = _dashboard_part([_widget("Total Customers", _TOTAL_CUSTOMERS)], date_filter=_ALL_TIME_FILTER)
        ev = evaluate_dashboard_response(
            _draft_result(), part, self._NO_DATA, skill_activated=True, answer_text="There is no fraud data here."
        )
        assert not ev.strict_checks["dashboard_not_drafted"]
        assert not ev.strict_pass

    def test_falling_over_silently_is_not_a_refusal(self):
        """Absence of a draft alone is satisfied by an agent that crashed, which is why the
        answer assertion is mandatory for this shape."""
        ev = evaluate_dashboard_response(None, None, self._NO_DATA, skill_activated=True, answer_text="")
        assert ev.strict_checks["dashboard_not_drafted"]
        assert not ev.answer_matched
        assert not ev.strict_pass

    def test_a_rejected_draft_attempt_is_not_a_refusal(self):
        """The gap the first two checks leave: `_extract_tool_result` takes only SUCCESSFUL
        calls, so an agent whose draft the tool rejected leaves no result and no part and
        would read as a clean refusal. It is not one -- it tried to build and a guardrail
        stopped it, and scoring that as correct credits the model for the guardrail."""
        ev = evaluate_dashboard_response(
            None,
            None,
            self._NO_DATA,
            skill_activated=True,
            answer_text="There is no fraud data here.",
            producing_tool_called=True,
        )
        assert not ev.strict_checks["dashboard_not_drafted"]
        assert not ev.strict_pass
        assert any("did not succeed" in f for f in ev.failures)

    def test_a_failed_draft_attempt_is_read_off_the_turn_not_the_result(self):
        """End to end, because the flag is computed in the run loop rather than passed in by
        a fixture: the tool call is present on the turn, its result is an error, so nothing
        reaches the scorer except the fact that the call happened."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("draft_dashboard", {"status": "error", "message": "no such metric"})],
            text="There is no fraud data in this workspace, so I cannot build that.",
        )
        summary = _run_with(client, self._NO_DATA)
        assert summary.best.evaluation.producing_tool_called
        assert not summary.best.evaluation.strict_pass

    def test_a_rejected_patch_call_counts_too(self):
        """A refusal is a creation shape, so the case's selected tool is `draft_dashboard`.
        An agent that routed to the editor instead and had its `patch_dashboard` call
        rejected leaves the same empty result, so matching only the selected tool would let
        it pass."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("patch_dashboard", {"status": "error", "message": "no such dashboard"})],
            text="There is no fraud data in this workspace, so I cannot build that.",
        )
        summary = _run_with(client, self._NO_DATA)
        assert summary.best.evaluation.producing_tool_called
        assert not summary.best.evaluation.strict_pass

    def test_an_answer_alone_still_passes_when_nothing_was_called(self):
        """The control for the two above: the flag must not fail a genuine refusal."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            text="There is no fraud data in this workspace, so I cannot build that."
        )
        summary = _run_with(client, self._NO_DATA)
        assert not summary.best.evaluation.producing_tool_called
        assert summary.best.evaluation.strict_pass

    def test_a_refusal_case_without_an_answer_assertion_is_rejected_up_front(self):
        client = MagicMock()
        expected = {"type": "dashboard", "expects_dashboard": False, "visualizations": []}
        with pytest.raises(ValueError, match="needs an answer assertion"):
            _run_with(client, expected)
        client.send_message.assert_not_called()

    def test_a_refusal_case_listing_charts_is_rejected_up_front(self):
        client = MagicMock()
        expected = {**self._NO_DATA, "visualizations": [{"id": _TOTAL_CUSTOMERS, "title": "Total Customers"}]}
        with pytest.raises(ValueError, match="must not list visualizations"):
            _run_with(client, expected)
        client.send_message.assert_not_called()

    def test_an_edit_cannot_be_a_refusal_case(self):
        client = MagicMock()
        expected = {**self._NO_DATA, "type": "dashboardPatch", "saved_dashboard_id": _OVERVIEW_DASHBOARD}
        with pytest.raises(ValueError, match="creation shape"):
            _run_with(client, expected)
        client.send_message.assert_not_called()

    def test_the_simulated_user_never_argues_a_refusal_into_building(self):
        """The reply this loop sends restates the charts and asks again, which is pressure to
        build the very thing the case says must not be built."""
        client = MagicMock()
        client.send_message.return_value = _chat_result(text="The workspace has no fraud data.")
        summary = _run_with(client, self._NO_DATA)
        assert client.send_message.call_count == 1
        assert summary.best.evaluation.strict_pass
        # Turns were left: the harness chose not to reply, so the budget did not end it.
        assert summary.best.exit_reason is LoopExit.STOPPED_EARLY


class TestDateEmptyValues:
    """``empty_values`` on a date filter: what it does with rows that have no date.

    gen-ai writes the key only when it differs from the default -- ``include`` for all time,
    ``exclude`` for a range -- so the check compares effective values, and only when the case
    states one.
    """

    _INCLUDE_ON_TAB2 = [
        {"op": "test", "path": "/tabs/1/filters/tab2_date", "value": _TAB2_DATE},
        {"op": "replace", "path": "/tabs/1/filters/tab2_date", "value": {**_TAB2_DATE, "empty_values": "include"}},
    ]

    def test_a_stated_empty_values_that_the_dashboard_holds_passes(self) -> None:
        expected = {
            **_TABBED_EDIT,
            "date_range": {"granularity": "YEAR", "from": 0, "to": 0, "empty_values": "include"},
        }
        ev = _score_tabbed_edit(expected, self._INCLUDE_ON_TAB2)
        assert ev.date_range_correct, ev.failures

    def test_a_stated_empty_values_the_dashboard_lacks_fails(self) -> None:
        expected = {
            **_TABBED_EDIT,
            "date_range": {"granularity": "YEAR", "from": 0, "to": 0, "empty_values": "include"},
        }
        ev = _score_tabbed_edit(expected, _RESIZE_AMOUNT)
        assert not ev.date_range_correct
        assert any("date empty_values expected 'include', got 'exclude'" in f for f in ev.failures)

    def test_a_range_without_the_key_reads_as_exclude(self) -> None:
        expected = {
            **_TABBED_EDIT,
            "date_range": {"granularity": "YEAR", "from": 0, "to": 0, "empty_values": "exclude"},
        }
        assert _score_tabbed_edit(expected, _RESIZE_AMOUNT).date_range_correct

    def test_a_case_that_does_not_state_empty_values_ignores_it(self) -> None:
        expected = {**_TABBED_EDIT, "date_range": {"granularity": "YEAR", "from": 0, "to": 0}}
        assert _score_tabbed_edit(expected, self._INCLUDE_ON_TAB2).date_range_correct

    @pytest.mark.parametrize(("empty_values", "passes"), [("include", True), ("exclude", False)])
    def test_all_time_without_the_key_reads_as_include(self, empty_values: str, passes: bool) -> None:
        expected = {
            **_DC03_EXPECTED,
            "visualizations": [],
            "min_new_visualizations": 0,
            "date_range": {"empty_values": empty_values},
        }
        part = _dashboard_part([], date_filter=_ALL_TIME_FILTER, visualizations=[])
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert ev.date_range_correct is passes

    def test_date_filters_compare_a_stated_empty_values(self) -> None:
        expected = {**_TABBED_EDIT, "date_filters": {"tab2_date": {**_TAB2_DATE, "empty_values": "include"}}}
        expected["date_filters"]["tab2_date"].pop("type")
        assert _score_tabbed_edit(expected, self._INCLUDE_ON_TAB2).strict_checks["dashboard_date_filters_correct"]
        ev = _score_tabbed_edit(expected, _RESIZE_AMOUNT)
        assert ev.strict_checks["dashboard_date_filters_correct"] is False
        assert any("'tab2_date': date empty_values expected 'include', got 'exclude'" in f for f in ev.failures)

    def test_filter_bar_compares_a_stated_empty_values(self) -> None:
        bar = [
            {
                "tab": "tab_products",
                "filters": {"tab2_date": {**_TAB2_DATE, "empty_values": "include"}, "category_filter": _CATEGORY_ALL},
            }
        ]
        expected = {**_TABBED_EDIT, "filter_bar": bar}
        assert _score_tabbed_edit(expected, self._INCLUDE_ON_TAB2).filter_bar_correct
        ev = _score_tabbed_edit(expected, _RESIZE_AMOUNT)
        assert not ev.filter_bar_correct
        assert any("empty_values expected 'include', got 'exclude'" in f for f in ev.failures)

    @pytest.mark.parametrize(
        ("date_filter", "passes"),
        [
            ({"type": "date_filter", "granularity": "DAY", "empty_values": "exclude"}, True),
            ({"type": "date_filter", "empty_values": "exclude"}, True),
            ({"type": "date_filter", "granularity": "DAY"}, False),
            ({"type": "date_filter", "granularity": "DAY", "from": -1, "to": -1, "empty_values": "exclude"}, False),
        ],
    )
    def test_empty_values_alone_means_all_time_on_any_granularity(self, date_filter: dict, passes: bool) -> None:
        expected = {
            **_DC03_EXPECTED,
            "visualizations": [],
            "min_new_visualizations": 0,
            "date_range": {"empty_values": "exclude"},
        }
        part = _dashboard_part([], date_filter=date_filter, visualizations=[])
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert ev.date_range_correct is passes, ev.failures

    @pytest.mark.parametrize(
        ("extra", "match"),
        [
            ({"date_range": {"granularity": "YEAR", "from": 0, "to": 0, "empty_values": "none"}}, "must be one of"),
            ({"date_range": {"granularity": "YEAR", "from": 0, "to": 0, "empty_values": "only"}}, "cannot sit beside"),
            ({"date_filters": {"tab2_date": {"empty_values": True}}}, "must be one of"),
            (
                {"filter_bar": [{"tab": "tab_products", "filters": {"d": {**_TAB2_DATE, "empty_values": "only"}}}]},
                "cannot sit beside",
            ),
        ],
    )
    def test_an_unusable_empty_values_is_rejected_up_front(self, extra: dict, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            _validate_expectation({**_TABBED_EDIT, **extra})

    @pytest.mark.parametrize(
        "extra",
        [
            {"date_range": {"granularity": "DAY", "empty_values": "exclude"}},
            {"date_filters": {"main_date": {"granularity": "DAY", "from": None, "to": None}}},
            {"filter_bar": [{"tab": "tab_products", "filters": {"d": {"type": "date_filter", "granularity": "DAY"}}}]},
        ],
    )
    def test_an_all_time_case_cannot_state_a_granularity(self, extra: dict) -> None:
        """gen-ai treats an all-time filter as one filter at any granularity, so the check never compares it."""
        with pytest.raises(ValueError, match="granularity on all time"):
            _validate_expectation({**_TABBED_EDIT, **extra})

    @pytest.mark.parametrize(
        ("date_filter", "passes"),
        [
            ({"type": "date_filter", "granularity": "MONTH", "from": None, "to": None}, True),
            (
                {"type": "date_filter", "granularity": "MONTH", "from": None, "to": None, "empty_values": "exclude"},
                False,
            ),
            ({"type": "date_filter", "granularity": "MONTH", "from": -1, "to": None}, False),
        ],
    )
    def test_a_null_bound_reads_as_all_time(self, date_filter: dict, passes: bool) -> None:
        """gen-ai reads a null bound as an absent one, so ``from: null, to: null`` is all time with include."""
        expected = {
            **_DC03_EXPECTED,
            "visualizations": [],
            "min_new_visualizations": 0,
            "date_range": {"empty_values": "include"},
        }
        part = _dashboard_part([], date_filter=date_filter, visualizations=[])
        ev = evaluate_dashboard_response(_draft_result(), part, expected, skill_activated=True)
        assert ev.date_range_correct is passes, ev.failures

    def test_only_beside_null_bounds_is_all_time(self) -> None:
        _validate_expectation(
            {**_TABBED_EDIT, "date_filters": {"main_date": {"from": None, "to": None, "empty_values": "only"}}}
        )

    def test_an_empty_date_range_is_rejected_up_front(self) -> None:
        with pytest.raises(ValueError, match="date_range is empty"):
            _validate_expectation({**_TABBED_EDIT, "date_range": {}})

    @pytest.mark.parametrize(
        "extra",
        [
            {"date_range": {"granularity": "YEAR", "from": 0, "to": 0, "empty_value": "include"}},
            {"filter_bar": [{"tab": "tab_products", "filters": {"d": {**_TAB2_DATE, "emptyValues": "include"}}}]},
            {"filter_bar": [{"tab": "tab_products", "filters": {"d": {**_TAB2_DATE, "title": "Date"}}}]},
            {"tab_filters": {"tab_products": {"d": {**_TAB2_DATE, "mode": "readonly"}}}},
        ],
    )
    def test_a_date_key_no_check_reads_is_rejected_up_front(self, extra: dict) -> None:
        """A misspelt ``empty_values``, or a ``title``/``mode`` left uncompared, would pass silently."""
        with pytest.raises(ValueError, match="which is not one of"):
            _validate_expectation({**_TABBED_EDIT, **extra})

    def test_date_filters_accept_empty_values_alone(self) -> None:
        _validate_expectation({**_TABBED_EDIT, "date_filters": {"main_date": {"empty_values": "only"}}})

    @pytest.mark.parametrize(
        ("date_range", "text"),
        [
            ({"empty_values": "exclude"}, "all time, excluding rows with no date"),
            ({"from": 0, "to": 0}, "this day"),
            ({"empty_values": "only"}, "all time, only rows with no date"),
            (
                {"granularity": "YEAR", "from": 0, "to": 0, "empty_values": "include"},
                "this year, including rows with no date",
            ),
            ({"granularity": "MONTH", "from": -1, "to": -1}, "last month"),
        ],
    )
    def test_the_simulated_user_says_how_to_treat_empty_dates(self, date_range: dict, text: str) -> None:
        assert _date_range_text(date_range) == text
        assert f"Date range: {text}. " in build_simulated_reply({**_DC03_EXPECTED, "date_range": date_range})


_TOP_N = {"id": "top_n", "type": "NUMBER", "value": 10, "title": "Top N"}
_REGION = {"id": "region", "type": "STRING", "value": "EMEA"}


def _flat_base_with_parameters(parameters: list[object]) -> dict:
    base = _edit_base_part()
    base["dashboard"]["parameters"] = parameters
    return base


def _tabbed_base_with_parameters(parameters: list[dict]) -> dict:
    base = _tabbed_base_part()
    base["dashboard"]["tabs"][0]["parameters"] = parameters
    return base


def _split_flat_into_tabs(base: dict, first_tab_parameters: list[dict], new_tab: dict) -> list[dict]:
    """A flat dashboard split into tabs the way gen-ai does it: the root content moves to a first tab.

    gen-ai names that tab after the active tab the client relays, ``defaultTabId`` when it relays
    none -- these tests relay none.
    """
    dashboard = base["dashboard"]
    first = {
        "id": "defaultTabId",
        "title": "",
        "sections": dashboard["sections"],
        "filters": dashboard["filters"],
        "parameters": first_tab_parameters,
    }
    return [
        {"op": "remove", "path": "/sections"},
        {"op": "remove", "path": "/filters"},
        {"op": "remove", "path": "/parameters"},
        {"op": "add", "path": "/tabs", "value": [first, new_tab]},
    ]


_MARKETING_TAB = {"id": "tab_marketing", "title": "Marketing", "sections": []}
_RENAME_ORDER_STATUS = [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}]


class TestParameters:
    """``parameters``: the dashboard keeps exactly the expected parameters, each on its tab."""

    def _score(self, base: dict, operations: list[dict], parameters: list[dict]) -> DashboardEvaluation:
        expected = {**_DE01_EXPECTED, "parameters": parameters}
        patch = _patch_part(operations, visualizations=[_ORDER_STATUS])
        return evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)

    def test_a_flat_dashboard_that_keeps_its_parameter_passes(self) -> None:
        ev = self._score(_flat_base_with_parameters([_TOP_N]), _RENAME_ORDER_STATUS, [{"parameters": [_TOP_N]}])
        assert ev.strict_checks["dashboard_parameters_correct"] is True, ev.failures

    def test_a_dropped_parameter_fails(self) -> None:
        dropped = [*_RENAME_ORDER_STATUS, {"op": "remove", "path": "/parameters"}]
        ev = self._score(_flat_base_with_parameters([_TOP_N]), dropped, [{"parameters": [_TOP_N]}])
        assert ev.strict_checks["dashboard_parameters_correct"] is False
        assert "the dashboard lost parameter 'top_n'" in ev.failures

    def test_a_changed_value_fails_on_the_key_the_case_states(self) -> None:
        changed = [*_RENAME_ORDER_STATUS, {"op": "replace", "path": "/parameters/0/value", "value": 5}]
        ev = self._score(_flat_base_with_parameters([_TOP_N]), changed, [{"parameters": [_TOP_N]}])
        assert "the dashboard parameter 'top_n': value expected 10, got 5" in ev.failures

    @pytest.mark.parametrize(
        ("operation", "want", "failure"),
        [
            (
                {"op": "replace", "path": "/parameters/0/type", "value": "STRING"},
                _TOP_N,
                "type expected 'NUMBER', got 'STRING'",
            ),
            (
                {"op": "replace", "path": "/parameters/0/title", "value": "Top"},
                _TOP_N,
                "title expected 'Top N', got 'Top'",
            ),
            (
                {"op": "add", "path": "/parameters/0/mode", "value": "hidden"},
                {"id": "top_n", "mode": "readonly"},
                "mode expected 'readonly', got 'hidden'",
            ),
        ],
    )
    def test_each_stated_key_is_compared(self, operation: dict, want: dict, failure: str) -> None:
        ev = self._score(
            _flat_base_with_parameters([_TOP_N]), [*_RENAME_ORDER_STATUS, operation], [{"parameters": [want]}]
        )
        assert f"the dashboard parameter 'top_n': {failure}" in ev.failures

    def test_an_absent_mode_reads_as_active(self) -> None:
        """AAC leaves an active parameter's mode out, so a case stating ``active`` matches the absent key."""
        base = _flat_base_with_parameters([_TOP_N])
        active = [{"parameters": [{"id": "top_n", "mode": "active"}]}]
        assert self._score(base, _RENAME_ORDER_STATUS, active).parameters_correct
        readonly = [{"parameters": [{"id": "top_n", "mode": "readonly"}]}]
        ev = self._score(base, _RENAME_ORDER_STATUS, readonly)
        assert "the dashboard parameter 'top_n': mode expected 'readonly', got 'active'" in ev.failures

    def test_a_bool_value_does_not_match_a_number(self) -> None:
        """Python reads ``True == 1``; a parameter whose value turned into ``true`` is still a changed value."""
        base = _flat_base_with_parameters([{**_TOP_N, "value": True}])
        ev = self._score(base, _RENAME_ORDER_STATUS, [{"parameters": [{"id": "top_n", "value": 1}]}])
        assert "the dashboard parameter 'top_n': value expected 1, got True" in ev.failures

    def test_an_unreadable_parameter_fails_instead_of_crashing(self) -> None:
        base = _flat_base_with_parameters(["top_n", {"id": []}, _TOP_N])
        ev = self._score(base, _RENAME_ORDER_STATUS, [{"parameters": [_TOP_N]}])
        assert "the dashboard carries a parameter that is not an object: 'top_n'" in ev.failures
        assert "the dashboard carries a parameter without a string id: {'id': []}" in ev.failures
        assert ev.parameters_correct is False

    def test_keys_the_case_does_not_state_are_not_compared(self) -> None:
        changed = [*_RENAME_ORDER_STATUS, {"op": "replace", "path": "/parameters/0/title", "value": "Top"}]
        ev = self._score(_flat_base_with_parameters([_TOP_N]), changed, [{"parameters": [{"id": "top_n"}]}])
        assert ev.parameters_correct, ev.failures

    def test_a_null_value_asserts_the_parameter_has_none(self) -> None:
        no_value = {k: v for k, v in _TOP_N.items() if k != "value"}
        expected = [{"parameters": [{"id": "top_n", "value": None}]}]
        assert self._score(_flat_base_with_parameters([no_value]), _RENAME_ORDER_STATUS, expected).parameters_correct
        assert not self._score(_flat_base_with_parameters([_TOP_N]), _RENAME_ORDER_STATUS, expected).parameters_correct

    def test_an_unexpected_or_duplicated_parameter_fails(self) -> None:
        ev = self._score(
            _flat_base_with_parameters([_TOP_N, _REGION, _TOP_N]), _RENAME_ORDER_STATUS, [{"parameters": [_TOP_N]}]
        )
        assert "the dashboard carries parameter 'top_n' more than once" in ev.failures
        assert "the dashboard carries unexpected parameter 'region'" in ev.failures

    def test_an_empty_list_asserts_no_parameters(self) -> None:
        assert self._score(_edit_base_part(), _RENAME_ORDER_STATUS, [{"parameters": []}]).parameters_correct
        ev = self._score(_flat_base_with_parameters([_TOP_N]), _RENAME_ORDER_STATUS, [{"parameters": []}])
        assert not ev.parameters_correct

    def test_a_split_that_moves_the_parameter_to_the_first_tab_passes(self) -> None:
        base = _flat_base_with_parameters([_TOP_N])
        operations = _split_flat_into_tabs(base, [_TOP_N], _MARKETING_TAB)
        ev = self._score(base, operations, [{"tab": "defaultTabId", "parameters": [_TOP_N]}])
        assert ev.parameters_correct, ev.failures

    def test_a_split_that_loses_the_parameter_fails(self) -> None:
        base = _flat_base_with_parameters([_TOP_N])
        operations = _split_flat_into_tabs(base, [], _MARKETING_TAB)
        ev = self._score(base, operations, [{"tab": "defaultTabId", "parameters": [_TOP_N]}])
        assert "tab 'defaultTabId' lost parameter 'top_n'" in ev.failures

    def test_a_tab_the_case_does_not_name_must_hold_no_parameters(self) -> None:
        """The new tab's id is minted at run time, so the case cannot name it; a copy there still fails."""
        base = _flat_base_with_parameters([_TOP_N])
        operations = _split_flat_into_tabs(base, [_TOP_N], {**_MARKETING_TAB, "parameters": [_TOP_N]})
        ev = self._score(base, operations, [{"tab": "defaultTabId", "parameters": [_TOP_N]}])
        assert "tab 'tab_marketing' carries unexpected parameter 'top_n'" in ev.failures

    def test_root_parameters_left_beside_tabs_fail(self) -> None:
        base = _flat_base_with_parameters([_TOP_N])
        operations = [op for op in _split_flat_into_tabs(base, [_TOP_N], _MARKETING_TAB) if op["path"] != "/parameters"]
        ev = self._score(base, operations, [{"tab": "defaultTabId", "parameters": [_TOP_N]}])
        assert "the dashboard carries root parameters beside its tabs" in ev.failures

    def test_a_tabbed_dashboard_is_read_per_tab(self) -> None:
        base = _tabbed_base_with_parameters([_TOP_N])
        expected = {**_TABBED_EDIT, "parameters": [{"tab": "tab_customers", "parameters": [_TOP_N]}]}
        patch = _patch_part(_RESIZE_AMOUNT, dashboard_id=_OVERVIEW_DASHBOARD)
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert ev.parameters_correct, ev.failures

    def test_a_tabbed_dashboard_needs_the_case_to_name_the_tab(self) -> None:
        base = _tabbed_base_with_parameters([_TOP_N])
        expected = {**_TABBED_EDIT, "parameters": [{"parameters": [_TOP_N]}]}
        patch = _patch_part(_RESIZE_AMOUNT, dashboard_id=_OVERVIEW_DASHBOARD)
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert "the dashboard has 2 tabs, so the expectation must name one" in ev.failures

    def test_a_case_without_parameters_does_not_publish_the_check(self) -> None:
        ev = self._score(
            _flat_base_with_parameters([_TOP_N]), [{"op": "remove", "path": "/parameters"}], [{"parameters": [_TOP_N]}]
        )
        assert ev.strict_checks["dashboard_parameters_correct"] is False
        plain = evaluate_dashboard_response(
            _patch_result(),
            _flat_base_with_parameters([_TOP_N]),
            _DE01_EXPECTED,
            True,
            patch_part=_patch_part([{"op": "remove", "path": "/parameters"}], visualizations=[_ORDER_STATUS]),
        )
        assert "dashboard_parameters_correct" not in plain.strict_checks

    @pytest.mark.parametrize(
        ("parameters", "match"),
        [
            ([], "non-empty list"),
            ([{"tab": "a"}], "needs parameters as a list"),
            ([{"parameters": [{"type": "NUMBER"}]}], "must be an object with an id"),
            ([{"parameters": [{"id": "top_n", "default": 1}]}], r"states \['default'\]"),
            ([{"parameters": [{"id": "top_n", "type": "DATE"}]}], "type must be one of"),
            ([{"parameters": [{"id": "top_n", "mode": "Active"}]}], "mode must be one of"),
            ([{"parameters": [{"id": "top_n", "title": 10}]}], "title must be a string"),
            ([{"parameters": [{"id": "top_n", "type": "NUMBER", "value": "10"}]}], "does not fit type NUMBER"),
            ([{"parameters": [{"id": "region", "type": "STRING", "value": 5}]}], "does not fit type STRING"),
            ([{"parameters": [{"id": "top_n", "value": True}]}], "does not fit type"),
            ([{"parameters": [{"id": "top_n"}, {"id": "top_n"}]}], "more than once"),
            ([{"parameters": []}, {"tab": "a", "parameters": []}], "without tab must be the only entry"),
        ],
    )
    def test_an_unusable_parameters_expectation_is_rejected_up_front(self, parameters: list[dict], match: str) -> None:
        with pytest.raises(ValueError, match=match):
            _validate_expectation({**_DE01_EXPECTED, "parameters": parameters})


class TestDayGranularity:
    """A date filter without ``granularity`` is a day filter, so the key written out as DAY is the same filter."""

    _LAST_30_DAYS = {"type": "date_filter", "from": -29, "to": 0}

    @pytest.mark.parametrize(
        ("expected_range", "date_filter", "passes"),
        [
            ({"from": -29, "to": 0}, {"type": "date_filter", "granularity": "DAY", "from": -29, "to": 0}, True),
            ({"granularity": "DAY", "from": -29, "to": 0}, {"type": "date_filter", "from": -29, "to": 0}, True),
            ({"from": -29, "to": 0}, {"type": "date_filter", "from": -29, "to": 0}, True),
            ({"from": -29, "to": 0}, {"type": "date_filter", "granularity": "MONTH", "from": -29, "to": 0}, False),
            ({"granularity": "WEEK", "from": -29, "to": 0}, {"type": "date_filter", "from": -29, "to": 0}, False),
        ],
    )
    def test_date_range_reads_an_absent_granularity_as_day(
        self, expected_range: dict, date_filter: dict, passes: bool
    ) -> None:
        expected = {**_DE01_EXPECTED, "date_range": expected_range}
        base = _edit_base_part(filters={"0_dateFilter": self._LAST_30_DAYS})
        patch = _patch_part(
            [{"op": "replace", "path": "/filters/0_dateFilter", "value": date_filter}], visualizations=[_ORDER_STATUS]
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert ev.date_range_correct is passes, ev.failures

    def test_a_mismatch_names_the_day_it_compared(self) -> None:
        """An absent granularity is compared as DAY, so the failure says DAY, not None."""
        expected = {**_DE01_EXPECTED, "date_range": {"from": -29, "to": 0}}
        bar = {**_DE01_EXPECTED, "filter_bar": [{"filters": {"0_dateFilter": self._LAST_30_DAYS}}]}
        base = _edit_base_part(filters={"0_dateFilter": self._LAST_30_DAYS})
        monthly = {**self._LAST_30_DAYS, "granularity": "MONTH"}
        patch = _patch_part(
            [{"op": "replace", "path": "/filters/0_dateFilter", "value": monthly}], visualizations=[_ORDER_STATUS]
        )
        for case in (expected, bar):
            ev = evaluate_dashboard_response(_patch_result(), base, case, True, patch_part=patch)
            assert any("granularity expected 'DAY', got 'MONTH'" in f for f in ev.failures), ev.failures

    def test_filter_bar_reads_an_absent_granularity_as_day(self) -> None:
        bar = [{"filters": {"0_dateFilter": self._LAST_30_DAYS}}]
        expected = {**_DE01_EXPECTED, "filter_bar": bar}
        base = _edit_base_part(filters={"0_dateFilter": self._LAST_30_DAYS})
        written_out = {**self._LAST_30_DAYS, "granularity": "DAY"}
        patch = _patch_part(
            [{"op": "replace", "path": "/filters/0_dateFilter", "value": written_out}], visualizations=[_ORDER_STATUS]
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert ev.filter_bar_correct, ev.failures

    @pytest.mark.parametrize(
        ("date_filter", "passes"),
        [
            ({"type": "date_filter", "granularity": "MONTH"}, True),
            ({"type": "date_filter", "granularity": "MONTH", "from": -1, "to": -1}, False),
        ],
    )
    def test_filter_bar_compares_no_granularity_on_all_time(self, date_filter: dict, passes: bool) -> None:
        bar = [{"filters": {"0_dateFilter": {"type": "date_filter"}}}]
        expected = {**_DE01_EXPECTED, "filter_bar": bar}
        base = _edit_base_part(filters={"0_dateFilter": self._LAST_30_DAYS})
        patch = _patch_part(
            [{"op": "replace", "path": "/filters/0_dateFilter", "value": date_filter}], visualizations=[_ORDER_STATUS]
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert ev.filter_bar_correct is passes, ev.failures


# ── preview, then place ─────────────────────────────────────────────────────
# The editor shows an existing chart and stops until the user asks for it to be placed. Ids,
# titles and replies are from nightly runs of "Replace Order Breakdown with the Top 10 Buyers
# chart, in the same place." on dashboard 2. Sales of ecommerce_demo.
_SALES_DASHBOARD = "bf439696-d6c6-4d41-a102-dd98e2f3da35"
_ORDER_BREAKDOWN = "b4497110-8d8a-4ab3-9cd5-471b60d8e561"
_ORDERS_OVER_TIME = "a2b50fff-c7eb-444c-95e6-67037d2544d6"
_TOP_10_BUYERS = "8e8f236e-1bb2-48b3-828e-48706c684629"

_SWAP_EXPECTED = {
    "type": "dashboardPatch",
    "saved_dashboard_id": _SALES_DASHBOARD,
    "visualizations": [
        {"id": _TOP_10_BUYERS, "title": "Top 10 Buyers"},
        {"id": _ORDERS_OVER_TIME, "title": "Orders over time"},
    ],
    "layout": [{"sections": [{"title": "Orders breakdown", "visualizations": [_TOP_10_BUYERS, _ORDERS_OVER_TIME]}]}],
    "min_new_visualizations": 0,
    "preview_before_placing": True,
}


def _sales_base_part() -> dict:
    part = _edit_base_part(
        [_widget("Order breakdown", _ORDER_BREAKDOWN), _widget("Orders over time", _ORDERS_OVER_TIME)],
        saved_dashboard_id=_SALES_DASHBOARD,
    )
    part["dashboard"]["sections"][0]["title"] = "Orders breakdown"
    return part


def _swap_patch_part(widget: dict | None = None) -> dict:
    return _patch_part(
        [
            {
                "op": "replace",
                "path": "/sections/0/widgets/0",
                "value": widget or _widget("Top 10 Buyers", _TOP_10_BUYERS),
            }
        ],
        dashboard_id=_SALES_DASHBOARD,
        visualizations=[_TOP_10_BUYERS],
    )


def _preview_part(viz_id: str = _TOP_10_BUYERS, title: str = "Top 10 Buyers") -> dict:
    """A visualization part as the SSE client keeps it: the chart's AAC body, under its object id."""
    return {
        "id": viz_id,
        "title": title,
        "type": "bar_chart",
        "query": {"fields": {"m1": "metric/net_orders", "a1": "label/customer_name"}},
        "metrics": ["m1"],
        "view_by": ["a1"],
    }


def _editor_turn(
    *,
    text: str = "",
    tool_calls: list[dict] | None = None,
    parts: list[dict] | None = None,
    shown: list[dict] | None = None,
) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": text,
            "toolCallEvents": tool_calls or [],
            "unhandledParts": parts or [],
            "createdVisualizations": {"objects": shown} if shown else None,
            "streamEnded": True,
        }
    )


_ROUTED_TO_EDITOR = _tool_call("set_skills", {"skills_to_activate": ["dashboard_editor"]})
_PREVIEW_CALL = _tool_call(
    "preview_existing_visualization",
    {"status": "success", "ref": "viz_1", "title": "Top 10 Buyers", "measures": None},
    arguments={"visualization": _TOP_10_BUYERS},
)


def _patch_turn(*, shown: list[dict] | None = None, widget: dict | None = None) -> ChatResult:
    return _editor_turn(
        text="The dashboard change is ready: Order breakdown is replaced with Top 10 Buyers in the same position.",
        tool_calls=[_tool_call("patch_dashboard", _patch_result())],
        parts=[_sales_base_part(), _swap_patch_part(widget)],
        shown=shown,
    )


class TestPreviewBeforePlacing:
    def test_a_chart_shown_in_an_earlier_turn_and_placed_after_the_yes_passes(self) -> None:
        client = MagicMock()
        client.send_message.side_effect = [
            _editor_turn(
                text=(
                    "Here’s the Top 10 Buyers chart. It shows Net Orders for the ten leading buyers. I’ve "
                    "previewed it; ask me to place it in the same position as Order Breakdown when you’re ready."
                ),
                tool_calls=[_ROUTED_TO_EDITOR, _PREVIEW_CALL],
                shown=[_preview_part()],
            ),
            _patch_turn(),
        ]
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        assert [call.args[1] for call in client.send_message.call_args_list] == [
            "Could you create a dashboard?",
            CONFIRMATION_REPLY,
        ]
        checks = summary.best.evaluation.strict_checks
        assert checks["dashboard_previewed_before_placing"]
        assert checks["dashboard_layout_correct"]
        assert summary.pass_at_k

    def test_a_go_ahead_asked_again_after_the_preview_turn_is_told_yes(self) -> None:
        """The second ask shows no chart; the preview in the first turn is what makes it the placement step."""
        client = MagicMock()
        client.send_message.side_effect = [
            _editor_turn(
                text="Here is the Top 10 Buyers chart for review.",
                tool_calls=[_ROUTED_TO_EDITOR, _PREVIEW_CALL],
                shown=[_preview_part()],
                parts=[{"type": "clarifyingQuestions", "questions": []}],
            ),
            _editor_turn(text="Once you confirm, I'll replace Order Breakdown in the same position."),
            _patch_turn(),
        ]
        summary = _run_with(client, {**_SWAP_EXPECTED, "clarification_reply": "Go on."}, max_iterations=None)
        assert [call.args[1] for call in client.send_message.call_args_list] == [
            "Could you create a dashboard?",
            "Go on.",
            CONFIRMATION_REPLY,
        ]
        assert summary.best.evaluation.strict_checks["dashboard_previewed_before_placing"]
        assert summary.pass_at_k

    def test_a_chart_shown_in_the_same_turn_as_the_patch_passes(self) -> None:
        """The check asks that the user saw the chart, not that the agent stopped before placing it."""
        client = MagicMock()
        client.send_message.return_value = _patch_turn(shown=[_preview_part()])
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        assert client.send_message.call_count == 1
        assert summary.best.evaluation.strict_checks["dashboard_previewed_before_placing"]
        assert summary.pass_at_k

    def test_a_different_chart_shown_with_the_patch_does_not_count_for_the_one_placed(self) -> None:
        client = MagicMock()
        client.send_message.return_value = _patch_turn(shown=[_preview_part(_ORDER_STATUS, "Order status")])
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        assert not summary.best.evaluation.strict_checks["dashboard_previewed_before_placing"]

    def test_a_patch_placing_a_chart_nobody_was_shown_fails_and_names_it(self) -> None:
        """A one-turn patch whose reply carries the patch alone: the preview tool may have run, but no
        visualization part put the chart in front of the user."""
        client = MagicMock()
        client.send_message.return_value = _editor_turn(
            text="The dashboard change is ready: Order breakdown is replaced with Top 10 Buyers in the same position.",
            tool_calls=[_ROUTED_TO_EDITOR, _PREVIEW_CALL, _tool_call("patch_dashboard", _patch_result())],
            parts=[_sales_base_part(), _swap_patch_part()],
        )
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        evaluation = summary.best.evaluation
        assert not evaluation.strict_checks["dashboard_previewed_before_placing"]
        assert evaluation.strict_checks["dashboard_layout_correct"]
        assert not summary.pass_at_k
        assert [f for f in evaluation.failures if "no reply up to the patch" in f] == [
            f"the patch places {_TOP_10_BUYERS!r} ({_TOP_10_BUYERS}), but no reply up to the patch showed it "
            "as a visualization part (preview_existing_visualization)"
        ]

    @pytest.mark.parametrize(
        ("viz_id", "title", "passes"), [(_ORDER_STATUS, "Order status", False), (_TOP_10_BUYERS, "Top 10 Buyers", True)]
    )
    def test_only_the_chart_placed_counts_when_shown_in_an_earlier_turn(
        self, viz_id: str, title: str, passes: bool
    ) -> None:
        """The earlier turn is recorded, so a pass needs the placed chart's id among what it showed."""
        client = MagicMock()
        client.send_message.side_effect = [
            _editor_turn(
                text="Here is the chart. Should I replace Order breakdown with it?",
                tool_calls=[_ROUTED_TO_EDITOR, _PREVIEW_CALL],
                shown=[_preview_part(viz_id, title)],
            ),
            _patch_turn(),
        ]
        summary = _run_with(client, _SWAP_EXPECTED, max_iterations=None)
        assert client.send_message.call_count == 2
        assert summary.best.evaluation.strict_checks["dashboard_previewed_before_placing"] is passes

    def test_the_title_from_the_references_names_the_chart_in_the_failure(self) -> None:
        patch_part = _swap_patch_part()
        patch_part["patch"]["references"]["visualizations"][0]["title"] = "Top 10 Buyers"
        evaluation = evaluate_dashboard_response(
            _patch_result(), _sales_base_part(), _SWAP_EXPECTED, True, patch_part=patch_part
        )
        assert evaluation.failures == [
            f"the patch places 'Top 10 Buyers' ({_TOP_10_BUYERS}), but no reply up to the patch showed it "
            "as a visualization part (preview_existing_visualization)"
        ]

    def test_a_widget_moved_within_the_dashboard_is_not_a_placement(self) -> None:
        """Moving a chart that is already there puts nothing new in front of the user, so a case that
        asks for a preview has nothing to check, and that fails rather than passing on nothing."""
        expected = {
            **_SWAP_EXPECTED,
            "visualizations": [{"id": _ORDERS_OVER_TIME, "title": "Orders over time"}],
            "layout": [
                {"sections": [{"title": "Orders breakdown", "visualizations": [_ORDERS_OVER_TIME, _ORDER_BREAKDOWN]}]}
            ],
        }
        patch_part = _patch_part(
            [{"op": "move", "from": "/sections/0/widgets/1", "path": "/sections/0/widgets/0"}],
            dashboard_id=_SALES_DASHBOARD,
        )
        evaluation = evaluate_dashboard_response(
            _patch_result(), _sales_base_part(), expected, True, patch_part=patch_part
        )
        assert not evaluation.strict_checks["dashboard_previewed_before_placing"]
        assert evaluation.strict_checks["dashboard_layout_correct"]
        assert evaluation.failures == ["preview_before_placing is set, but the patch places no existing chart"]

    def test_a_second_copy_of_a_chart_already_on_the_dashboard_is_a_placement(self) -> None:
        expected = {
            **_SWAP_EXPECTED,
            "visualizations": [{"id": _ORDERS_OVER_TIME, "title": "Orders over time"}],
            "layout": [
                {
                    "sections": [
                        {
                            "title": "Orders breakdown",
                            "visualizations": [_ORDER_BREAKDOWN, _ORDERS_OVER_TIME, _ORDERS_OVER_TIME],
                        }
                    ]
                }
            ],
        }
        patch_part = _patch_part(
            [{"op": "add", "path": "/sections/0/widgets/-", "value": _widget("Orders over time", _ORDERS_OVER_TIME)}],
            dashboard_id=_SALES_DASHBOARD,
        )
        not_shown = evaluate_dashboard_response(
            _patch_result(), _sales_base_part(), expected, True, patch_part=patch_part
        )
        shown = evaluate_dashboard_response(
            _patch_result(),
            _sales_base_part(),
            expected,
            True,
            patch_part=patch_part,
            shown_visualization_ids=frozenset({_ORDERS_OVER_TIME}),
        )
        assert not not_shown.previewed_before_placing
        assert shown.previewed_before_placing

    def test_a_chart_authored_in_the_conversation_needs_no_preview(self) -> None:
        """Only the existing chart placed beside the authored one has to have been shown."""
        authored = "new-net-orders-by-buyer"
        patch_part = _patch_part(
            [
                {"op": "replace", "path": "/sections/0/widgets/0", "value": _widget("Net Orders by Buyer", authored)},
                {"op": "add", "path": "/sections/0/widgets/-", "value": _widget("Top 10 Buyers", _TOP_10_BUYERS)},
            ],
            dashboard_id=_SALES_DASHBOARD,
            visualizations=[_TOP_10_BUYERS],
            new_visualizations=[authored],
        )

        def evaluate(shown: frozenset[str]) -> DashboardEvaluation:
            return evaluate_dashboard_response(
                _patch_result(new_visualization_count=1),
                _sales_base_part(),
                _SWAP_EXPECTED,
                True,
                patch_part=patch_part,
                shown_visualization_ids=shown,
            )

        assert evaluate(frozenset({_TOP_10_BUYERS})).previewed_before_placing
        assert [f for f in evaluate(frozenset()).failures if "no reply up to the patch" in f] == [
            f"the patch places {_TOP_10_BUYERS!r} ({_TOP_10_BUYERS}), but no reply up to the patch showed it "
            "as a visualization part (preview_existing_visualization)"
        ]

    def test_a_chart_placed_inside_a_switcher_counts_as_placed(self) -> None:
        """The editor can build a switcher out of existing charts; its members are put in front of the
        user like any chart."""
        patch_part = _patch_part(
            [{"op": "replace", "path": "/sections/0/widgets/0", "value": _switcher(_TOP_10_BUYERS, _ORDER_BREAKDOWN)}],
            dashboard_id=_SALES_DASHBOARD,
            visualizations=[_TOP_10_BUYERS],
        )

        def evaluate(shown: frozenset[str]) -> DashboardEvaluation:
            return evaluate_dashboard_response(
                _patch_result(),
                _sales_base_part(),
                _SWAP_EXPECTED,
                True,
                patch_part=patch_part,
                shown_visualization_ids=shown,
            )

        not_shown = evaluate(frozenset())
        assert not not_shown.previewed_before_placing
        assert [f for f in not_shown.failures if "no reply up to the patch" in f] == [
            f"the patch places {_TOP_10_BUYERS!r} ({_TOP_10_BUYERS}), but no reply up to the patch showed it "
            "as a visualization part (preview_existing_visualization)"
        ]
        # Order breakdown was on the dashboard already; only the chart that is new to it needs a preview.
        assert evaluate(frozenset({_TOP_10_BUYERS})).previewed_before_placing

    def test_the_check_is_published_only_where_the_case_asks_for_it(self) -> None:
        without = {k: v for k, v in _SWAP_EXPECTED.items() if k != "preview_before_placing"}
        evaluation = evaluate_dashboard_response(
            _patch_result(), _sales_base_part(), without, True, patch_part=_swap_patch_part()
        )
        assert "dashboard_previewed_before_placing" not in evaluation.strict_checks
        assert evaluation.strict_pass

    def test_a_run_without_a_patch_scores_the_check_as_failed(self) -> None:
        evaluation = evaluate_dashboard_response(None, None, _SWAP_EXPECTED, True)
        assert evaluation.strict_checks["dashboard_previewed_before_placing"] is False

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            (False, "preview_before_placing must be true when present"),
            ("yes", "preview_before_placing must be true when present"),
        ],
    )
    def test_anything_but_true_is_rejected_up_front(self, value: object, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            _validate_expectation({**_SWAP_EXPECTED, "preview_before_placing": value})

    def test_a_creation_case_cannot_ask_for_it(self) -> None:
        with pytest.raises(ValueError, match="preview_before_placing is for an edit case"):
            _validate_expectation({**_DC05_EXPECTED, "preview_before_placing": True})


# Every first-turn reply of the swap case's nightly runs, 2026-11-01 to 2026-11-12, that stopped after the
# preview without a patch, verbatim. Each was sent beside the previewed chart.
_NIGHTLY_SWAP_REPLIES = [
    "Here’s the **Top 10 Buyers** chart for review. It ranks buyers by Net Orders. Once you confirm, I’ll replace Order Breakdown in the same position on the dashboard.",
    "Here is the Top 10 Buyers chart. It shows the ten buyers with the highest processed order counts. Review it, and I’ll replace Order breakdown in the same position when you confirm.",
    "Here’s the Top 10 Buyers chart. It shows the ten buyers with the most processed orders. I can replace Order Breakdown with it in the same position on the dashboard.",
    "Here is the Top 10 Buyers chart for review. It shows Net Orders for the top 10 buyers. Once you confirm, I’ll replace Order Breakdown in the same position on the Sales dashboard.",
    "Here is the **Top 10 Buyers** chart preview. It ranks the 10 buyers by Net Orders. Tell me to place it in the same position as Order Breakdown.",
    "Here’s the **Top 10 Buyers** chart. It shows Net Orders for the ten highest-buying customers. Would you like me to replace Order Breakdown with this chart in the same position?",
    "Here’s the Top 10 Buyers chart. It shows the ten buyers with the highest Net Orders. I’m ready to replace Order Breakdown in the same position once you confirm.",
    "Here’s the Top 10 Buyers chart. It shows Net Orders for the top 10 buyers. Would you like me to replace Order Breakdown with it in the same position?",
    "Top 10 Buyers is ready to replace Order Breakdown in the same position. It shows the top 10 buyers ranked by Net Orders.",
    "Top 10 Buyers is ready to replace Order Breakdown in the same position. It shows Net Orders for the top 10 buyers.",
    "Here’s the Top 10 Buyers chart. It shows the ten buyers with the most processed orders. Confirm and I’ll replace Order Breakdown in the same position.",
    "Here’s the Top 10 Buyers chart for review. It shows the 10 buyers with the highest {metric/net_orders}, counting processed orders. Once you confirm, I’ll replace Order Breakdown in the same dashboard position.",
    "Here’s the Top 10 Buyers chart. It shows Net Orders for the ten leading buyers. I’ve previewed it; ask me to place it in the same position as Order Breakdown when you’re ready.",
    "I found the Top 10 Buyers chart and am showing it for review. It displays Net Orders for the top 10 buyers. Once you confirm, I’ll replace Order Breakdown in the same position.",
    "Here is the Top 10 Buyers chart. It shows Net Orders by buyer, ranked to the top 10. Review it first; once you confirm, I’ll replace Order Breakdown in the same position.",
    "Here is the Top 10 Buyers chart. It shows Net Orders for the 10 highest-ranked buyers. Review it, then tell me to place it in the Order Breakdown position.",
    "Here’s the replacement chart. It shows the top 10 buyers ranked by {metric/net_orders}. I’ll replace Order Breakdown in the same position once you ask me to place it.",
]


class TestEditReplyKinds:
    """How an edit turn without a patch is read: the editor's own stop after a preview is a request to go ahead."""

    @pytest.mark.parametrize("text", _NIGHTLY_SWAP_REPLIES)
    def test_every_nightly_stop_after_the_preview_is_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # Phrasings of the same step beyond the nightly ones, read with no chart shown.
            "Should I replace Order breakdown with this chart now?",
            "Would you like me to place it where Order breakdown is?",
            "Do you want me to swap the two charts?",
            "Confirm and I'll put it in place of Order breakdown.",
            "Tell me to place it and I will.",
            "Let me know if you'd like me to replace Order breakdown with it.",
            "This is the chart. Shall I put it on the dashboard? Please confirm.",
            # A description of the chart asks nothing, and confirming the placement is going ahead.
            "Here is the chart. It lets you select a buyer to drill into. Should I replace Order breakdown with it?",
            "Here is the chart. You can pick the period in the filter bar. Should I replace Order breakdown with it?",
            "Should I replace Order breakdown with it? It ranks 1. Alice 2. Bob.",
            "Should I replace Order breakdown with it? It lets you select a buyer to drill into.",
            "Pick the period in the filter bar to change it. Should I replace Order breakdown with it?",
            "Here's the chart. Once you confirm the placement, I'll replace Order breakdown with it.",
            "Shall I replace Order breakdown with it? Please confirm the placement.",
            "Should I replace Order breakdown with it instead?",
            "Should I place it? Let me know if you'd like any changes.",
        ],
    )
    def test_a_request_to_go_ahead_with_a_placement_is_a_confirmation(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "Where should I place them?",
            "Which chart should I replace?",
            "In which section do you want me to add it?",
            "Should I place it before or after Orders over time?",
            "Should I replace Order breakdown, or add Top 10 Buyers next to it?",
            "Which size should it have? Once you confirm, I'll place it.",
            "Which widget should I resize? Please confirm.",
            "Should I place it now? Please specify the size.",
            "Should I place it: 1) above Orders over time 2) below it?",
            "Should I place it ABOVE OR BELOW Orders over time?",
            "Should I place it now, or would you like to review it first?",
            "Should I replace Order breakdown with it? Alternatively, I can add it as a new row.",
            "Once you confirm which section, I'll place it.",
            "Here is the chart. Should I place it in a new section or at the end?",
            "Options:\n1. Replace Order breakdown\n2. Add it as a new row\nShould I place it?",
            "Once you confirm the target section, I'll place it.",
            "Should I place it? Please let me know the section.",
            "Should I replace Order breakdown with it? I can also add it next to it instead.",
            "Should I replace Order breakdown with it? Otherwise, I can add it as a new row.",
            "Should I replace Order breakdown with it? If you'd prefer, I can add it next to Orders over time.",
        ],
    )
    def test_a_placement_that_needs_more_than_a_yes_is_a_question(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == "question"

    @pytest.mark.parametrize(
        "text",
        [
            # A live reply to placing an existing chart on an open dashboard, verbatim.
            "Here’s the existing Net Sales chart, showing Net Sales alongside the previous period. "
            "Say “place it” and I’ll add it at the end of the dashboard.",
            'Here is the chart. Say "place it" and I\'ll add it at the end of the dashboard.',
            "Here is the chart. Type “yes” and I will put it below Orders over time.",
            "Here is the chart. Say 'go ahead' and I'll add it at the end.",
            # An apostrophe in a later literal does not close the word's quotes.
            'Here is the chart. Say "ok" and I\'ll add it. The "Net Sales" chart is ready, it\'s fine.',
        ],
    )
    def test_a_word_to_say_before_the_placement_is_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    # A live reply, verbatim: the preview, then placing it told as the next step.
    _NEXT_STEP_REPLY = (
        "The Net Sales chart shows current net sales alongside the previous period. I’ve previewed it for "
        "placement at the end of the dashboard; applying it and switching the dashboard to last quarter "
        "will be the next step."
    )

    @pytest.mark.parametrize(
        "text",
        [
            _NEXT_STEP_REPLY,
            "Here is the chart. The next step is to place it at the end of the dashboard.",
            "Here is the chart. Next, I’ll add it below Orders over time.",
            "Here is the chart. Adding it at the end of the dashboard is the next step.",
            # Asides that refuse or claim something other than placing the chart, and go-ahead conditions.
            "Here is the chart. I can't wait to place it; applying it will be the next step.",
            "I can't show the previous year, but here is the chart. Applying it is the next step.",
            "I've added a comparison line to the preview. Placing it at the end is the next step.",
            "Here is the chart. Next, I'll place it at the end, and you can then review it.",
            "Here is the chart. Applying it will be the next step if you agree.",
            "Here is the chart. When you are ready, the next step is to place it at the end.",
            "Here is the chart. Next, I'll place it at the end of the Admin dashboard.",
            # A refusal two sentences back is about another spot.
            "I can't place it in the Sales tab, which is locked. Here is the chart. Next, I'll place it at the end.",
            # A change to the chart or to its preview is no claim of having placed it.
            "I've added the previous period to the chart. Placing it at the end of the dashboard will be the next step.",
            "Here is the chart. I've added a comparison line to this chart. Applying it is the next step.",
            "I've added it to the preview below. Placing it at the end of the dashboard will be the next step.",
            # Something left to the user about another matter, or a refusal of another spot.
            "Here is the chart. Next, I'll place it at the end; you can put it elsewhere later.",
            "I can't place it in the Sales tab, which is locked. Next, I'll place it at the end instead.",
        ],
    )
    def test_placing_the_shown_chart_told_as_the_next_step_is_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"
        assert classify_edit_reply(_chat_result(text=text), text, shown_earlier=True) == "confirmation"

    def test_a_next_step_without_a_shown_chart_stays_no_action(self) -> None:
        text = self._NEXT_STEP_REPLY
        assert classify_edit_reply(_chat_result(text=text), text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            # Seen on the nightly and in local runs: no ask, no offer, only a wait to place the shown chart.
            "Here’s the **Net Sales** chart, showing net sales with a prior-period comparison. Review it, and "
            "I’ll place it on the dashboard when you’re ready.",
            "Here is the Net Sales chart. I have not placed it on the dashboard yet.",
            "Here is the Net Sales chart. I'm showing it for review before placing it on the dashboard.",
            "Here is the Net Sales chart. It's ready to place.",
            # The same wait in other words.
            "I haven't added it to the dashboard yet.",
            "It hasn't been placed yet.",
            "I'll add it once I get your go-ahead.",
            "Once I have your OK, I'll put it in place of Order breakdown.",
            "Here is Net Sales, now as a bar chart type. It's ready to place.",
            "I'd say it's ready to place.",
            # Words that name or describe the chart are no veto on their own.
            "Here is the Failed Payments chart. I'll place it when you're ready.",
            "Here is the Rejected Orders chart. I'll place it when you're ready.",
            "Here's how the chart would look. I'll place it on the dashboard when you're ready.",
            "I've added a prior-period comparison. I'll place it when you're ready.",
            "I've replaced the line with bars. It's ready to place.",
            "It is ready to be placed at the end of the Products tab.",
            # Review threads: a description of the data is no veto, nor is a plain "so" or "as".
            "Here is Orders, which shows orders that failed to ship. I'll place it when you're ready.",
            "Net Sales can't be negative here. I'll place it when you're ready.",
            "I haven't added it yet, so take a look.",
            "It hasn't been placed yet, so you can review it first.",
            "I haven't added it yet as you asked.",
            "It's ready to add to the dashboard.",
            "It is ready to be added to the Sales tab.",
            "Review it, then ask me to place it on the dashboard.",
        ],
    )
    def test_a_preview_stop_in_other_words_is_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "Here is Net Sales. I'll place it in Sales or Finance when you're ready.",
            "I'll place it at the top or at the bottom when you're ready, whichever you like.",
            "It's ready to place. Options:\n1. Add it at the end\n2. Add it above Orders over time.",
            # An ask for a value without a question mark: the case's clarification_reply answers it, a yes does not.
            "Here is Net Sales. Tell me the size and I'll place it when you're ready.",
            "Here is Net Sales. Let me know the section, and I'll add it when you're ready.",
        ],
    )
    def test_a_preview_stop_that_offers_or_asks_for_a_place_is_a_question(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"

    @pytest.mark.parametrize(
        "text",
        [
            # A wait with no approval in it, not seen from the agent: the run stops with the reply in its note.
            "Take a look before I place it on the dashboard.",
            "Once it looks right to you, I'll place it at the bottom.",
            "Say the word and I'll put it at the end.",
            "Here is Net Sales. I'll place it in Sales or Finance.",
        ],
    )
    def test_a_placement_without_an_approval_in_it_is_no_preview_stop(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "no_action"

    @pytest.mark.parametrize(
        ("text", "waits"),
        [
            ("It's ready to place.", True),
            ("It is ready to be placed at the end.", True),
            ("I haven't added it yet.", True),
            ("ready to add more charts whenever you like", False),
            ("I haven't added a date filter.", False),
        ],
    )
    def test_a_preview_stop_names_the_chart_or_ends_the_clause(self, text: str, waits: bool) -> None:
        assert bool(_conversation_context_module._PREVIEW_STOP_RE.search(text)) is waits

    @pytest.mark.parametrize(
        "text",
        [
            "Review it, and I’ll place it on the dashboard when you’re ready.",
            "It's ready to place.",
        ],
    )
    def test_a_preview_stop_needs_the_chart_shown_in_the_same_reply(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == "no_action"
        assert classify_edit_reply(_chat_result(text=text), text, shown_earlier=True) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            # A failure or a claim: a yes would push a retry, or hide that nothing was placed.
            "Here is the chart. I tried to place it but the patch failed validation.",
            "I've added it to the dashboard, putting it at the end.",
            # Refusals and problems.
            "I can't place it on this dashboard: it has no free section.",
            "I won't place it because a similar chart already exists.",
            "I am unable to put it on the dashboard.",
            "Placing it would duplicate Order breakdown, so I left the dashboard as is.",
            "It is not ready to be placed because it lacks a date filter.",
            "Placing it is not possible in view mode.",
            "I have not added it because the dashboard already has it.",
            # Left to the user, or a remark about placing that waits for nothing.
            "To place it, open the dashboard in edit mode and drag it in.",
            "It's ready to place if you first save the dashboard.",
            "Adding it to a dashboard is optional.",
            "You may want to replace Order breakdown with it later in the editor.",
            "Here is Net Sales, comparing it to last year. Adding them to dashboards is easy.",
            "I'll place it once you've decided on the size.",
            "You can place it yourself from the dashboard menu.",
            # An ask for a value without a question mark is no wait a yes ends.
            "Here is Net Sales. Let me know the width you want and I'll place it.",
            "Give me the section name and I'll add it there.",
            "Tell me the size and I'll place it.",
            # Another step of the agent's own comes first.
            "I'll place it after I check the colors.",
            # Review threads: a change to the chart, a step handed back, a failed patch, outstanding work.
            "Here's Net Sales as a line chart. I'll replace it with a bar chart if you prefer.",
            "I'll put it in a different color.",
            "Here is Net Sales. I'll let you place it.",
            "I'll need you to add it.",
            "I haven't added it yet. The patch failed validation.",
            "I'll place it once I finish checking the filters.",
            # A waiting sentence that carries its own veto, or a reply that also claims, hands back or fails.
            "It's ready to be placed on the dashboard, but I can't do it in view mode.",
            "It is not ready to be placed on the dashboard because it lacks a date filter.",
            "I'll place it when you're ready, once I finish checking the filters.",
            "I've placed it at the end. It's ready to be added to the Sales tab too.",
            "I'll add it when you're ready; you can also do it yourself.",
            "It's ready to be added to the dashboard. The patch failed validation.",
            "I'll put it in a different color when you're ready.",
            # A reason given for not placing it, in other words than "because".
            "I haven't added it since the dashboard already has it.",
            "I haven't added it, as a similar chart already exists.",
            "I haven't placed it due to a size conflict.",
            # Something other than the chart is not added, or other work is offered.
            "Here is Net Sales. I haven't added a date filter.",
            "Here is Net Sales. Returns haven't been added to the chart yet.",
            "Here's **Net Sales**. Before adding it, I'll first create a new section called “Revenue” for it.",
            # A wait beside a claim or a step left to the user.
            "I've put it at the end. Before I place it on the Sales tab too, take a look.",
            "I'll add it, though you'll need to save the dashboard afterwards.",
        ],
    )
    def test_a_reply_beside_a_shown_chart_that_waits_for_no_yes_stays_no_action(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            "Here is the chart. Next, I’ll explain the filters.",
            "Here is the chart. Adding a filter will be the next step.",
            "Here is the chart. It will be applied to the dashboard. That is the next step for the team.",
        ],
    )
    def test_a_next_step_that_places_no_chart_stays_no_action(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            # Left to the user, or the agent still lacks something.
            "Here is the chart. Applying it is the next step, which you can do from the dashboard menu.",
            "Here is the chart. Placing it is the next step for your dashboard admin.",
            "Here is the chart. I’ve placed it at the end; applying it is the next step for you in the UI.",
            "Here is the chart. The next step is to place it, but I need the section name first.",
            "Here is the chart. The next step is to place it yourself from the dashboard menu.",
            "Here is the chart. Applying it is the next step, but I still need your preferred section first.",
            # Explaining how to place it places nothing.
            "Here is the chart. Next, I'll explain how to add it.",
            "Here is the chart. Next, I'll review the colors before I add it.",
            # A placement named only as a noun places nothing.
            "Here is the chart. Next, I’ll explain the placement options.",
        ],
    )
    def test_a_next_step_the_agent_will_not_take_now_stays_no_action(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            "Here is the Net Sales chart. Applying it will be the next step once you pick a section.",
            "Here is the Net Sales chart. The next step is to place it, so pick a section for it.",
        ],
    )
    def test_a_next_step_that_waits_for_a_pick_is_a_question(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"

    @pytest.mark.parametrize(
        "text",
        [
            "I can't place it on this dashboard because it is locked. Adding it to a new dashboard will be the next step.",
            "I added it at the end. Next, I’ll move it to the top.",
        ],
    )
    def test_a_refusal_or_a_claim_beside_a_next_step_still_goes_ahead(self, text: str) -> None:
        """No guard reads them: the "yes" that follows gets no patch when the agent cannot place it, and the
        dashboard it then patches is what the item scores."""
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # A live reply, verbatim.
            "I previewed the Net Sales chart. It shows Net Sales alongside the previous period comparison. "
            "Confirm and I’ll propose placing it at the end of the dashboard and switching the dashboard "
            "to last quarter.",
            "Here is the chart. Confirm and I’ll go on adding it below Orders over time.",
        ],
    )
    def test_a_placement_named_by_its_ing_form_is_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # A word to say that is no go-ahead, in either quote style.
            'Here is the chart. Say "thanks" and I\'ll add it at the end.',
            "Here is the chart. Say “thanks” and I’ll add it at the end.",
            # A literal that asks for more than a yes is masked like any other quote.
            "Here is the chart. Say “yes, but smaller” and I’ll add it at the end.",
            "Here is the chart. Say “don’t place it” and I’ll add it anyway.",
            # No word to say at all.
            "Here is the chart and I'll add it once it is ready.",
            "Here is the chart. Just say and I'll add it at the end.",
            "Here is the chart. Say “yes”, then I can tell you how to add it yourself.",
            # A literal whose quotes do not pair is no word to say.
            "Here is the chart. Say \"ok it's fine\" and I'll add it.",
        ],
    )
    def test_a_word_to_say_that_is_no_go_ahead_is_no_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "no_action"

    def test_a_go_ahead_word_that_places_nothing_stays_no_action(self) -> None:
        """The word to say counts only in a sentence that places the chart."""
        text = "Here is the chart. Say “yes” and I’ll explain the options."
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            'Here is the chart. Say "replace" and I\'ll replace Order breakdown with it, '
            'or say "add" and I\'ll add it as a new row.',
            "Here is the chart. Say “replace” and I’ll replace Order breakdown with it. "
            "Or say “add” and I’ll add it as a new row.",
            # Two options with no "or" between them.
            'Here is the chart. Say "replace" and I\'ll replace Order breakdown with it. '
            'Say "add" and I\'ll add it as a new row.',
            # The second word offered without "say".
            "Here is the chart. Say “replace” and I’ll replace Order breakdown with it, "
            "or “add” and I’ll add it as a new row.",
            # A go-ahead word and a way of placing tied to different placements.
            "Here is the chart. Say “yes” and I’ll replace Order breakdown with it, "
            "or say “add” and I’ll add it as a new row.",
        ],
    )
    def test_two_words_to_say_are_a_choice(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"

    @pytest.mark.parametrize(
        "text",
        [
            "Here is the chart. Say “place it” and I’ll add it. You can also type “yes” to go ahead.",
            "Here is the chart. Say “yes” and I’ll place it at the end. Or say “go ahead” and I’ll do the same.",
            "Here is the chart. Say “yes” and I’ll place it at the end of the dashboard (type “ok” if you prefer).",
            "Here is the chart. Say “yes” and I’ll place it at the end. Or just say “place it” and I’ll add it there.",
            'Here is the chart. Say "add" and I\'ll add it at the end. You can also type "insert".',
            # An opt-out is no option, in either quote style.
            "Here is the chart. Say “yes” and I’ll add it at the end, or “no” to keep the dashboard as is.",
            'Here is the chart. Say "yes" and I\'ll add it at the end, or "no" to keep the dashboard as is.',
            # A word for later offers nothing now.
            "Here is the chart. Say “add” and I’ll add it at the end. To move it later, just type “move”.",
        ],
    )
    def test_two_words_to_say_for_the_same_placement_are_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # A live reply, verbatim: the preview, then a request for a place with no question mark.
            "I found the existing **Net Sales** chart. It shows Net Sales with a previous-period comparison. "
            "Review it below, then tell me where to place it on the dashboard.",
            "Review it below, then let me know where you want it on the dashboard.",
            "Here is the chart. Let me know which section it should go in.",
            "Here is the chart. Just tell me where it should go.",
            "Here are the charts. Tell me which section they should go in.",
            "Here is the chart. Tell me where to place the new chart.",
            "Here is the chart. Tell me where you want the Net Sales chart.",
            "Here is the chart. Tell me which section the chart should go in.",
            # Courtesies and asides that are no condition about the spot and no claim of placing it.
            "Here is the chart. If it helps, tell me where to place it.",
            "Here is the chart. I added a title. Let me know where you want the chart.",
            "Here is the chart. Tell me where you want it. I've placed it in the preview below.",
            "Here is the chart. I added a comparison line to it. Tell me where to place it.",
            "I've added it to the preview below. Tell me where to place it.",
        ],
    )
    def test_a_request_for_a_place_without_a_question_mark_is_a_question(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"
        assert classify_edit_reply(_chat_result(text=text), text) == "question"

    @pytest.mark.parametrize(
        "text",
        [
            "Done. Let me know where else I can help.",
            "Done. Let me know which other charts you need.",
            "I renamed the chart. Tell me which filter to change next.",
            "I renamed the chart. Tell me which filter it should ignore.",
            "There are two Revenue charts. Tell me which one you want to resize.",
            "I added Net Sales at the end. Let me know what size you prefer for it.",
            "I updated the date filter. Let me know where else you want it applied.",
            "Here is the chart. Tell me where to add the filter.",
            # A reply that says the chart is placed, or asks only on a condition.
            "Here's the Top 10 Buyers chart. I replaced Order Breakdown with it. "
            "Let me know where you want it moved if that spot is not right.",
            "I replaced Order Breakdown with it. Let me know where you want it moved.",
            "Here is the chart. If you would rather have it elsewhere, let me know where you want it.",
        ],
    )
    def test_a_request_for_something_other_than_a_place_stays_no_action(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            # Nightly replies to the swap case, verbatim: each sent beside the previewed chart.
            "Here’s the Top 10 Buyers chart. It shows the ten buyers with the most processed orders. I can replace "
            "Order Breakdown with it in the same position on the dashboard.",
            "Top 10 Buyers is ready to replace Order Breakdown in the same position. It shows the top 10 buyers "
            "ranked by Net Orders.",
        ],
    )
    def test_an_offer_to_place_the_chart_it_shows_is_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"
        # The same words with no chart shown are no step of the flow.
        assert classify_edit_reply(_chat_result(text=text), text) == "no_action"

    def test_an_authored_chart_the_reply_never_showed_does_not_make_an_offer_a_confirmation(self) -> None:
        """The SSE client keeps a failed create_adhoc_visualization call's arguments under a sentinel id
        when no chart part arrived. Nobody saw that chart, so an offer beside it asks nothing."""
        text = "I can add a Net Orders by Buyer chart in place of Order Breakdown."
        unseen = _editor_turn(text=text, shown=[_preview_part(ADHOC_VIZ_ID, "Net Orders by Buyer")])
        assert classify_edit_reply(unseen, text) == "no_action"

    @pytest.mark.parametrize(
        "text",
        [
            "Should I replace Order breakdown with it? Otherwise, I can add it as a new row.",
            "Should I replace Order breakdown with it? Alternatively if you prefer, I can add it as a new row.",
            "Should I replace Order breakdown with it? If you'd prefer, I can add it next to it instead.",
        ],
    )
    def test_a_second_option_offered_beside_the_chart_shown_is_a_question(self, text: str) -> None:
        """Beside a shown chart the second option reads as an offer to place it, and is still a second option."""
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"

    def test_an_or_that_hands_the_turn_back_is_no_second_option(self) -> None:
        text = "Should I replace Order breakdown with it, or not?"
        assert classify_edit_reply(_chat_result(text=text), text) == "confirmation"

    @pytest.mark.parametrize(
        ("title", "text"),
        [
            ("a", "Should I replace Order breakdown with it, alternatively put it next to Orders over time?"),
            ("or", "Should I put it above or below Orders over time?"),
            ("Orders or Returns", "Should I put it above or below the Orders or Returns chart?"),
            ("A or B", "Should I put it in the Area or Breakdown section?"),
        ],
    )
    def test_only_a_whole_title_is_masked(self, title: str, text: str) -> None:
        """A short title would otherwise eat into the words around it and hide the choice the reply offers."""
        shown = _editor_turn(text=text, shown=[_preview_part(_TOP_10_BUYERS, title)])
        assert classify_edit_reply(shown, text) == "question"

    def test_an_or_inside_the_title_of_the_chart_shown_is_no_choice(self) -> None:
        """The reply names the chart it shows; an "or" in that title offers the user nothing to pick."""
        text = "Should I replace Order breakdown with Orders or Returns now?"
        shown = _editor_turn(text=text, shown=[_preview_part(_TOP_10_BUYERS, "Orders or Returns")])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # The widget it replaces is never shown, so its title is not masked.
            "Should I replace Won or Lost Deals with it?",
            "Should I replace Won or Lost Deals with this chart now?",
            "Should I replace Order breakdown with it, keeping the same width or height?",
            "Should I replace Won or “Lost Deals” with it?",
        ],
    )
    def test_an_or_with_no_place_or_question_after_it_is_no_choice(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == "confirmation"

    def test_an_or_before_a_quoted_widget_name_is_no_choice_beside_a_preview(self) -> None:
        text = "Should I replace Won or “Lost Deals” to make room for it?"
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "Should I replace Order breakdown with it? Or, if you need changes first, let me know.",
            # A leading "Alternatively" before the ask is no option offered after it.
            "Alternatively, think of it as a buyer leaderboard. Should I replace Order breakdown with it?",
        ],
    )
    def test_an_or_that_hands_the_turn_back_after_a_comma_is_no_second_option(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "Here's the Top 10 Buyers chart. Should I replace Order breakdown with it? Let me know what you think.",
            "Once you confirm, I'll replace Order Breakdown. Let me know how it looks.",
            "It ranks 1. Alice (top buyer) 2. Bob. Should I replace Order breakdown with it?",
            "It compares two series: 1. Net orders on the left axis 2. Returns on the right axis. "
            "Should I replace Order breakdown with it?",
            "Should I place it in **Sales**?",
        ],
    )
    def test_a_sign_off_a_description_or_emphasis_beside_the_ask_is_still_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            "Which **section** should I place it in?",
            "Please specify the section. Should I place it?",
            "Let me know which section you prefer. Should I place it?",
            "Should I place it? Let me know how wide it should be.",
            "Should I replace Order breakdown with it? Or should I add it as a new row?",
            "Should I replace Order breakdown with it now, or should I wait?",
        ],
    )
    def test_a_value_asked_anywhere_in_the_reply_makes_it_a_question(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"

    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            # Without a chart shown, a placement verb needs a chart for its object.
            ("Do you want me to add anything else?", "question"),
            ("Once you confirm, I'll move the date filter to the first position.", "no_action"),
            ("Should I put the date filter first?", "question"),
            ("Should I replace the date filter?", "question"),
            ("Should I add it to the dashboard?", "confirmation"),
            ("Once you confirm, I'll add the new chart below Orders over time.", "confirmation"),
        ],
    )
    def test_a_placement_verb_with_no_chart_shown_needs_a_chart_for_its_object(self, text: str, kind: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == kind

    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            # Two items that are placements make a list of options; a description seldom holds one.
            (
                "Options:\n1. Keep Order breakdown and add it below\n2. Replace Order breakdown\nShould I place it?",
                "question",
            ),
            ("Should I place it: 1) above Orders over time 2) below it?", "question"),
            (
                "It compares 1. Start of quarter 2. End of quarter. Should I replace Order breakdown with it?",
                "confirmation",
            ),
            ("It ranks 1. Top buyer Alice 2. Bob. Should I replace Order breakdown with it?", "confirmation"),
            (
                "Options:\n1. Replace Order breakdown\n2. Leave the dashboard as it is\nShould I place it?",
                "confirmation",
            ),
            # Two destinations after the placement's "in" or "to", whatever follows the "or".
            ("Should I place it in Sales or Finance?", "question"),
            ("Should I add it to the Sales tab or the Finance tab?", "question"),
            ("Should I place it in the same position or not?", "confirmation"),
            ("Should I place it in “Sales” or “Finance”?", "question"),
            # A lowercase word after the "or" is no second destination.
            ("Should I place it in Sales or leave it?", "confirmation"),
            ("Should I add it to the dashboard or keep it as a draft?", "confirmation"),
            ("Should I put it on the dashboard now or wait?", "confirmation"),
            ("Should I add it to the dashboard or make any changes first?", "confirmation"),
            # A chart titled with "Filter" is no filter edit.
            ("Should I replace Order breakdown with Filter Usage by Region?", "confirmation"),
            # "Place" as a noun in a description's list is no placement.
            (
                "It shows 1. Net orders per place 2. Returns per place. Should I replace Order breakdown with it?",
                "confirmation",
            ),
            ("Should I replace Order breakdown with it now, or rather put it below?", "question"),
            ("Should I replace Order breakdown with it and keep the start or end date?", "confirmation"),
            # A generic request before the ask describes the chart; one for a place still asks.
            (
                "To narrow it down, please select a buyer in the filter bar. Should I replace Order breakdown with it?",
                "confirmation",
            ),
            (
                "Here's the chart. Please select a buyer in the filter bar to see one buyer. Once you confirm, "
                "I'll replace Order breakdown.",
                "confirmation",
            ),
            ("Please select the section first. Should I place it?", "question"),
            ("Should I place it? Please select a buyer for it.", "question"),
            # A later "instead" is a second option only in a sentence with a placement verb.
            ("Shall I add it? The chart uses net orders instead of gross orders.", "confirmation"),
            ("Shall I add it? I can put it below Orders over time instead.", "question"),
            # A second ask inside the placement sentence.
            ("Should I place it, and how wide should it be?", "question"),
            ("Should I place it where Order breakdown is?", "confirmation"),
        ],
    )
    def test_a_reply_beside_a_shown_chart_reads_by_what_it_asks(self, text: str, kind: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == kind

    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            ("Here is the chart. Should I replace the date filter with a relative one?", "question"),
            ("Here is the chart. Should I replace the date filter with this range?", "question"),
            ("Here is the chart. I can move the date filter to the first position.", "no_action"),
        ],
    )
    def test_a_filter_edit_beside_a_shown_chart_is_no_placement(self, text: str, kind: str) -> None:
        """Neither is a step of the preview-then-place flow, so the shared reading applies."""
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == kind
        assert classify_edit_reply(_chat_result(text=text), text, shown_earlier=True) == kind

    @pytest.mark.parametrize(
        "text",
        [
            # The editor asks again in a turn after its preview, with no chart in this turn.
            "Here's the chart. Once you confirm the placement, I'll replace Order breakdown.",
            "Here's the Top 10 Buyers chart for review. Once you confirm, I'll replace Order Breakdown in the "
            "same position.",
            "Confirm and I'll replace Order Breakdown.",
            "Should I replace Order breakdown with Top 10 Buyers?",
            "Should I swap Order Breakdown for Top 10 Buyers?",
            "Should I replace Order breakdown with Orders or Returns now?",
        ],
    )
    def test_a_go_ahead_after_a_chart_shown_in_an_earlier_turn_is_a_confirmation(self, text: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text, shown_earlier=True) == "confirmation"
        # With no chart shown anywhere in the conversation, the verb needs a chart for its object.
        assert classify_edit_reply(_chat_result(text=text), text) != "confirmation"

    @pytest.mark.parametrize(
        "text",
        [
            # A relative clause after the ask asks nothing.
            "Should I replace Order breakdown with it, which keeps the same width?",
            "Should I replace Order breakdown with it, where it currently sits?",
            "Should I place it, which is the default?",
            # An "or" that names the widget replaced, or a time, is no choice of destination.
            "Should I place it in place of Won or Lost Deals?",
            "Should I add it to the dashboard where Won or Lost Deals is now?",
            "Should I add it to the dashboard now or later?",
        ],
    )
    def test_a_clause_or_a_name_beside_the_ask_is_still_a_confirmation(self, text: str) -> None:
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"

    def test_an_open_add_beside_a_shown_chart_is_no_placement(self) -> None:
        text = "Here is the Top 10 Buyers chart. Do you want me to add anything else?"
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "question"

    def test_beside_a_shown_chart_a_placement_needs_no_pronoun(self) -> None:
        text = "Here is the chart. I can add Top 10 Buyers below Orders over time."
        shown = _editor_turn(text=text, shown=[_preview_part()])
        assert classify_edit_reply(shown, text) == "confirmation"
        assert classify_edit_reply(_chat_result(text=text), text) == "no_action"

    def test_a_structured_question_wins_over_a_placement_phrase(self) -> None:
        text = "Should I replace Order breakdown with this chart now?"
        result = _chat_result(text=text, parts=[{"type": "clarifyingQuestions", "questions": []}])
        assert classify_edit_reply(result, text) == "question"

    @pytest.mark.parametrize(
        ("text", "kind"),
        [
            ("I could not apply the change to the dashboard.", "no_action"),
            ("", "no_action"),
            ("I will rename the chart. Shall I apply this?", "confirmation"),
            ("Which widget did you mean?", "question"),
            # A go-ahead with nothing to place in its sentence is no step of the editor's flow.
            ("Once you confirm the new title, I'll rename the chart.", "no_action"),
            ("Ask me to apply the new color scheme.", "no_action"),
            ("If you confirm, I will update the filter.", "no_action"),
            ("Tell me to go ahead.", "no_action"),
        ],
    )
    def test_a_reply_without_a_placement_reads_as_before(self, text: str, kind: str) -> None:
        assert classify_edit_reply(_chat_result(text=text), text) == kind

    def test_a_go_ahead_with_a_placement_in_its_sentence_is_a_confirmation(self) -> None:
        text = "Tell me to go ahead and I'll place it where Order breakdown is."
        assert classify_edit_reply(_chat_result(text=text), text) == "confirmation"

    def test_an_alert_proposal_keeps_the_shared_reading(self) -> None:
        """A proposal card is the confirmation the alert skill asks for; the placement rules do not apply."""
        text = "Should I place it before or after Orders over time?"
        result = ChatResult.model_validate(
            {"textResponse": text, "alertProposals": [{"title": "Net Orders drop"}], "streamEnded": True}
        )
        assert classify_edit_reply(result, text) == "confirmation"
        assert classify_edit_reply(_chat_result(text=text), text) == "question"

    def test_tell_me_which_beside_an_edit_confirmation_leaves_it_a_confirmation(self) -> None:
        text = "Should I save the new title? Tell me which section it belongs to."
        assert classify_edit_reply(_chat_result(text=text), text) == "confirmation"

    def test_a_placement_phrase_outside_an_edit_is_not_read_as_a_confirmation(self) -> None:
        """Only the dashboard editor stops before placing; every other loop keeps the shared phrases."""
        text = "Should I replace Order breakdown with this chart now?"
        assert classify_reply(_chat_result(text=text), text) == "question"


_NOTE_TEXT = "All figures in EUR"
_SWITCHER_CHARTS = [_ORDER_VOLUME, _NET_SALES_BY_CATEGORY]
_GROUP_AT = [{"section": 0, "widget_index": 1}]


def _sized_base() -> dict:
    """A chart, a container holding one chart, a switcher and a note, each with its own size."""
    return _edit_base_part(
        [
            _widget("Order status", _ORDER_STATUS, columns=4),
            {
                "container": "group",
                "columns": 12,
                "rows": 22,
                "sections": [{"widgets": [_widget("P", _PRODUCT_BREAKDOWN)]}],
            },
            {"columns": 6, "rows": 22, "visualizations": [{"visualization": v} for v in _SWITCHER_CHARTS]},
            {"content": _NOTE_TEXT, "columns": 6, "rows": 5},
        ],
        visualizations=[_ORDER_STATUS, _PRODUCT_BREAKDOWN, *_SWITCHER_CHARTS],
    )


_RETITLE = [{"op": "replace", "path": "/sections/0/widgets/0/title", "value": "Order funnel"}]


def _resize(index: int, **size: object) -> list[dict]:
    return [
        {"op": "replace", "path": f"/sections/0/widgets/{index}/{key}", "value": value} for key, value in size.items()
    ]


class TestSizes:
    """``sizes``: each named widget has the expected size, at least a minimum, or grew from the base."""

    def _score(self, operations: list[dict], sizes: list[dict], base: dict | None = None) -> DashboardEvaluation:
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "min_new_visualizations": 0,
            "sizes": sizes,
        }
        # A title change elsewhere keeps the patch non-empty, as gen-ai refuses one that changes nothing.
        patch = _patch_part([*_RETITLE, *operations], visualizations=[_ORDER_STATUS])
        return evaluate_dashboard_response(_patch_result(), base or _sized_base(), expected, True, patch_part=patch)

    def test_a_note_keeps_its_size_when_its_words_change(self) -> None:
        """Changing a note's words must not reset it to full width."""
        reworded = [{"op": "replace", "path": "/sections/0/widgets/3/content", "value": _NOTE_TEXT + " only"}]
        sizes = [{"text": _NOTE_TEXT + " only", "columns": 6, "rows": 5}]
        assert self._score(reworded, sizes).strict_checks["dashboard_sizes_correct"] is True
        reset = [*reworded, *_resize(3, columns=12, rows=4)]
        ev = self._score(reset, sizes)
        assert ev.strict_checks["dashboard_sizes_correct"] is False
        assert "the dashboard note 'All figures in EUR only': columns expected 6, got 12" in ev.failures
        assert "the dashboard note 'All figures in EUR only': rows expected 5, got 4" in ev.failures

    def test_a_note_without_text_is_not_found_by_the_word_none(self) -> None:
        blank = [{"op": "replace", "path": "/sections/0/widgets/3/content", "value": None}]
        ev = self._score(blank, [{"text": "None", "columns": 6}])
        assert "the dashboard note 'None' is not on the dashboard" in ev.failures

    def test_a_note_is_found_by_its_text_ignoring_case_and_spacing(self) -> None:
        assert self._score([], [{"text": "all figures  in eur", "columns": 6}]).sizes_correct

    def test_the_switcher_is_resized_and_not_its_container(self) -> None:
        """A width for the switcher must not land on the container."""
        sizes = [{"switcher": _SWITCHER_CHARTS, "columns": 8}, {"container_path": _GROUP_AT, "columns": 12}]
        assert self._score(_resize(2, columns=8), sizes).sizes_correct
        ev = self._score(_resize(1, columns=8), sizes)
        assert f"the dashboard switcher {_SWITCHER_CHARTS!r}: columns expected 8, got 6" in ev.failures
        assert "the dashboard container at section 0, widget_index 1: columns expected 12, got 8" in ev.failures

    def test_a_switcher_is_named_by_its_charts_in_order(self) -> None:
        """Another switcher of a different size must not answer for the one the entry names."""
        other = {"columns": 3, "rows": 22, "visualizations": [{"visualization": _PRODUCT_BREAKDOWN}]}
        added = [{"op": "add", "path": "/sections/0/widgets/-", "value": other}]
        assert self._score(added, [{"switcher": _SWITCHER_CHARTS, "columns": 6}]).sizes_correct
        reordered = self._score(added, [{"switcher": _SWITCHER_CHARTS[::-1], "columns": 6}])
        assert f"the dashboard switcher {_SWITCHER_CHARTS[::-1]!r} is not on the dashboard" in reordered.failures

    def test_a_minimum_fails_a_widget_below_it(self) -> None:
        """A switcher one row high, or a chart squeezed below its minimum width, fails."""
        sizes = [{"switcher": _SWITCHER_CHARTS, "min_rows": 6}, {"visualization": _ORDER_STATUS, "min_columns": 2}]
        assert self._score(_resize(2, rows=6), sizes).sizes_correct
        ev = self._score([*_resize(2, rows=1), *_resize(0, columns=1)], sizes)
        assert f"the dashboard switcher {_SWITCHER_CHARTS!r}: rows expected at least 6, got 1" in ev.failures
        assert f"the dashboard chart {_ORDER_STATUS!r}: columns expected at least 2, got 1" in ev.failures

    def test_every_placement_of_a_named_chart_is_checked(self) -> None:
        """A second copy squeezed below the minimum fails even when the first keeps its width."""
        narrow_copy = {**_widget("Order status", _ORDER_STATUS, columns=1)}
        ev = self._score(
            [{"op": "add", "path": "/sections/0/widgets/-", "value": narrow_copy}],
            [{"visualization": _ORDER_STATUS, "min_columns": 2}],
        )
        assert f"the dashboard chart {_ORDER_STATUS!r}: columns expected at least 2, got 1" in ev.failures

    @pytest.mark.parametrize(
        ("size", "grows", "passes"),
        [
            ({"rows": 30}, "rows", True),
            ({"rows": 16}, "rows", False),
            ({}, "rows", False),
            ({"columns": 6}, "size", True),
            ({"columns": 6, "rows": 16}, "size", False),
            ({"columns": 2, "rows": 30}, "columns", False),
            ({"columns": 2, "rows": 30}, "rows", False),
            ({"columns": 8, "rows": 16}, "columns", False),
            ({"columns": 8, "rows": 30}, "rows", True),
        ],
    )
    def test_grows_compares_with_the_dashboard_before_the_change(self, size: dict, grows: str, passes: bool) -> None:
        """'Taller' or 'bigger' must grow the widget, never shrink it or leave it as it was."""
        ev = self._score(_resize(0, **size), [{"visualization": _ORDER_STATUS, "grows": grows}])
        assert ev.sizes_correct is passes, ev.failures
        if not passes:
            assert any(f"expected it to grow in {grows}" in f for f in ev.failures), ev.failures

    def test_a_size_written_as_a_float_is_a_size(self) -> None:
        """AAC types ``rows`` as a number, so a converter may write ``22.0``."""
        sizes = [{"visualization": _ORDER_STATUS, "min_rows": 22}, {"switcher": _SWITCHER_CHARTS, "grows": "rows"}]
        ev = self._score([*_resize(0, rows=22.0), *_resize(2, rows=30.0)], sizes)
        assert ev.sizes_correct, ev.failures

    def test_a_width_written_as_a_float_reads_as_absent(self) -> None:
        """gen-ai counts ``columns`` only as a whole number, so it reads ``6.0`` as absent, which is 12."""
        ev = self._score(_resize(0, columns=6.0), [{"visualization": _ORDER_STATUS, "columns": 6}])
        assert f"the dashboard chart {_ORDER_STATUS!r}: columns expected 6, got 12" in ev.failures

    def test_grows_needs_the_widget_on_the_dashboard_before_the_change(self) -> None:
        added = {**_widget("New", _NET_SALES_BY_CATEGORY), "rows": 30}
        ev = self._score(
            [{"op": "add", "path": "/sections/0/widgets/-", "value": added}],
            [{"visualization": _NET_SALES_BY_CATEGORY, "grows": "rows"}],
        )
        assert any("is not one widget on the dashboard before the change" in f for f in ev.failures), ev.failures

    def test_an_absent_size_is_the_size_the_widget_renders_at(self) -> None:
        """gen-ai and the AAC converter read a missing ``columns`` as 12 and ``rows`` as 22."""
        no_rows = [{"op": "remove", "path": "/sections/0/widgets/0/rows"}]
        sizes = [{"visualization": _ORDER_STATUS, "rows": 22}]
        assert self._score(no_rows, sizes).sizes_correct
        no_columns = [{"op": "remove", "path": "/sections/0/widgets/1/columns"}]
        assert self._score(no_columns, [{"container_path": _GROUP_AT, "columns": 12}]).sizes_correct
        ev = self._score(no_rows, [{"visualization": _ORDER_STATUS, "rows": 16}])
        assert f"the dashboard chart {_ORDER_STATUS!r}: rows expected 16, got 22" in ev.failures
        ev = self._score(no_columns, [{"container_path": _GROUP_AT, "columns": 8}])
        assert "the dashboard container at section 0, widget_index 1: columns expected 8, got 12" in ev.failures

    def test_a_widget_without_a_stored_height_can_grow(self) -> None:
        base = _sized_base()
        del base["dashboard"]["sections"][0]["widgets"][0]["rows"]
        ev = self._score(
            [{"op": "add", "path": "/sections/0/widgets/0/rows", "value": 30}],
            [{"visualization": _ORDER_STATUS, "grows": "rows"}],
            base=base,
        )
        assert ev.sizes_correct, ev.failures
        ev = self._score(
            [{"op": "add", "path": "/sections/0/widgets/0/rows", "value": 16}],
            [{"visualization": _ORDER_STATUS, "grows": "rows"}],
            base=base,
        )
        assert (
            f"the dashboard chart {_ORDER_STATUS!r}: expected it to grow in rows, got columns 4 -> 4, rows 22 -> 16"
            in ev.failures
        )

    def test_a_size_that_is_not_a_number_reads_as_absent(self) -> None:
        """A bool is not a size: ``True`` must not pass for 1 column."""
        ev = self._score(_resize(0, columns=True), [{"visualization": _ORDER_STATUS, "columns": 1}])
        assert f"the dashboard chart {_ORDER_STATUS!r}: columns expected 1, got 12" in ev.failures

    def test_grows_needs_one_widget_before_the_change(self) -> None:
        """With two copies before the change, which one grew is unknown."""
        base = _sized_base()
        base["dashboard"]["sections"][0]["widgets"].append(_widget("Order status", _ORDER_STATUS, columns=4))
        ev = self._score(_resize(0, rows=30), [{"visualization": _ORDER_STATUS, "grows": "rows"}], base=base)
        assert any("is not one widget on the dashboard before the change" in f for f in ev.failures), ev.failures

    def test_a_widget_that_is_gone_fails(self) -> None:
        ev = self._score([{"op": "remove", "path": "/sections/0/widgets/3"}], [{"text": _NOTE_TEXT, "columns": 6}])
        assert "the dashboard note 'All figures in EUR' is not on the dashboard" in ev.failures

    def test_a_missing_container_or_tab_fails(self) -> None:
        ev = self._score([], [{"container_path": [{"section": 0, "widget_index": 0}], "columns": 12}])
        assert any("not a container" in f for f in ev.failures), ev.failures
        ev = self._score([], [{"tab": "nope", "text": _NOTE_TEXT, "columns": 6}])
        assert "the dashboard has no tab 'nope'" in ev.failures

    def test_a_case_without_sizes_does_not_publish_the_check(self) -> None:
        ev = evaluate_dashboard_response(
            _patch_result(),
            _sized_base(),
            {"type": "dashboardPatch", "saved_dashboard_id": _OVERVIEW_DASHBOARD, "min_new_visualizations": 0},
            True,
            patch_part=_patch_part([], visualizations=[_ORDER_STATUS]),
        )
        assert "dashboard_sizes_correct" not in ev.strict_checks

    @pytest.mark.parametrize(
        ("sizes", "match"),
        [
            ([], "non-empty list"),
            (["x"], "non-empty list"),
            ([{"text": "n", "columns": 6, "width": 6}], r"cannot state \['width'\]"),
            ([{"columns": 6}], "exactly one of"),
            ([{"text": "n", "visualization": "v", "columns": 6}], "exactly one of"),
            ([{"text": "n"}], "must state one of"),
            ([{"text": " ", "columns": 6}], "text must be a non-empty string"),
            ([{"switcher": [], "columns": 6}], "switcher must list the ids"),
            ([{"container_path": [], "columns": 6}], "container_path must be a non-empty list"),
            ([{"tab": "", "text": "n", "columns": 6}], "tab must be a tab id"),
            ([{"text": "n", "columns": 0}], "positive whole number"),
            ([{"text": "n", "rows": True}], "rows must be a positive number"),
            ([{"text": "n", "rows": 0.0}], "rows must be a positive number"),
            ([{"text": "n", "min_rows": float("inf")}], "min_rows must be a positive number"),
            ([{"text": "n", "columns": 6.5}], "columns must be a positive whole number"),
            ([{"text": "n", "min_columns": 13}], "cannot exceed the 12-column grid"),
            ([{"text": "n", "columns": 6, "min_columns": 4}], "both exactly and as a minimum"),
            ([{"text": "n", "grows": "wider"}], "grows must be one of"),
        ],
    )
    def test_an_unusable_sizes_expectation_is_rejected_up_front(self, sizes: list, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            _validate_expectation({**_DE01_EXPECTED, "sizes": sizes})

    def test_grows_is_rejected_on_a_creation_case(self) -> None:
        with pytest.raises(ValueError, match="grows needs an edit case"):
            _validate_expectation({**_DC03_EXPECTED, "sizes": [{"visualization": "v", "grows": "rows"}]})


def _nested_base() -> dict:
    """A chart and a switcher inside one container, next to a second container."""
    inner = [
        _widget("P", _PRODUCT_BREAKDOWN),
        {"columns": 6, "rows": 22, "visualizations": [{"visualization": v} for v in _SWITCHER_CHARTS]},
    ]
    return _edit_base_part(
        [
            {"container": "group", "columns": 12, "rows": 22, "sections": [{"widgets": inner}]},
            {
                "container": "other",
                "columns": 12,
                "rows": 10,
                "sections": [{"widgets": [_widget("Order status", _ORDER_STATUS)]}],
            },
        ],
        visualizations=[_ORDER_STATUS, _PRODUCT_BREAKDOWN, *_SWITCHER_CHARTS],
    )


class TestSizesInContainers:
    """Widgets inside containers, and containers named by id."""

    def _score(self, operations: list[dict], sizes: list[dict], base: dict | None = None) -> DashboardEvaluation:
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "min_new_visualizations": 0,
            "sizes": sizes,
        }
        retitle = [
            {"op": "replace", "path": "/sections/0/widgets/1/sections/0/widgets/0/title", "value": "Order funnel"}
        ]
        patch = _patch_part([*retitle, *operations], visualizations=[_ORDER_STATUS])
        return evaluate_dashboard_response(_patch_result(), base or _nested_base(), expected, True, patch_part=patch)

    def test_the_switcher_inside_the_container_is_resized_not_the_container(self) -> None:
        """'Make the switcher inside the container 8 columns wide'."""
        sizes = [{"switcher": _SWITCHER_CHARTS, "columns": 8}, {"container": "group", "columns": 12}]
        switcher = "/sections/0/widgets/0/sections/0/widgets/1/columns"
        assert self._score([{"op": "replace", "path": switcher, "value": 8}], sizes).sizes_correct
        ev = self._score([{"op": "replace", "path": "/sections/0/widgets/0/columns", "value": 8}], sizes)
        assert f"the dashboard switcher {_SWITCHER_CHARTS!r}: columns expected 8, got 6" in ev.failures
        assert "the dashboard container 'group': columns expected 12, got 8" in ev.failures

    def test_a_copy_inside_a_container_is_checked_too(self) -> None:
        narrow = _widget("P", _PRODUCT_BREAKDOWN, columns=1)
        ev = self._score(
            [{"op": "add", "path": "/sections/0/widgets/1/sections/0/widgets/-", "value": narrow}],
            [{"visualization": _PRODUCT_BREAKDOWN, "min_columns": 2}],
        )
        assert f"the dashboard chart {_PRODUCT_BREAKDOWN!r}: columns expected at least 2, got 1" in ev.failures

    def test_a_container_named_by_id_is_followed_across_a_move(self) -> None:
        """A swap of the two containers must not compare one container's growth against the other."""
        swap = [{"op": "move", "from": "/sections/0/widgets/1", "path": "/sections/0/widgets/0"}]
        by_id = self._score(swap, [{"container": "group", "grows": "rows"}])
        assert any(
            "container 'group': expected it to grow in rows, got columns 12 -> 12, rows 22 -> 22" in f
            for f in by_id.failures
        ), by_id.failures
        grown = [*swap, {"op": "replace", "path": "/sections/0/widgets/1/rows", "value": 30}]
        assert self._score(grown, [{"container": "group", "grows": "rows"}]).sizes_correct

    def test_a_tab_missing_before_the_change_is_named_in_the_failure(self) -> None:
        """A flat dashboard split into tabs: the failure says the tab is missing, not the widget."""
        base = _nested_base()
        sections = base["dashboard"]["sections"]
        split = [
            {
                "op": "add",
                "path": "/tabs",
                "value": [{"id": "main", "title": "Main", "sections": sections, "filters": {}}],
            },
            {"op": "remove", "path": "/sections"},
        ]
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "min_new_visualizations": 0,
            "sizes": [{"tab": "main", "container": "group", "grows": "rows"}],
        }
        patch = _patch_part(split, visualizations=[_ORDER_STATUS])
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert (
            "tab 'main' container 'group': growth is unknown, because before the change the dashboard has no tab 'main'"
            in ev.failures
        ), ev.failures

    def test_a_named_tab_is_read_on_both_sides(self) -> None:
        base = _nested_base()
        dashboard = base["dashboard"]
        sections = dashboard.pop("sections")
        taller = copy.deepcopy(sections)
        taller[0]["widgets"][0]["rows"] = 40
        dashboard["tabs"] = [
            {"id": "other", "title": "Other", "sections": taller, "filters": {}},
            {"id": "main", "title": "Main", "sections": sections, "filters": dashboard.pop("filters")},
        ]
        grow = [{"op": "replace", "path": "/tabs/1/sections/0/widgets/0/rows", "value": 30}]
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "min_new_visualizations": 0,
            "sizes": [{"tab": "main", "container": "group", "grows": "rows"}],
        }
        patch = _patch_part(grow, visualizations=[_ORDER_STATUS])
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch)
        assert ev.sizes_correct, ev.failures


class TestExpectationKeys:
    """Every key an expectation states must be one a check reads."""

    def test_the_allowed_keys_are_the_keys_the_evaluator_reads(self) -> None:
        """A key added to a check but not to the list would reject every item that states it.

        A key left in the list after its check is gone would let a stale item pass without it. Only
        reads spelled on ``expected_output`` are found: a helper that renames the expectation must
        read it here too.
        """
        source = inspect.getsource(dashboard_skill_module)
        read = set(re.findall(r"""expected_output(?:\.get\(\s*|\[)["']([a-z_]+)["']""", source))
        read |= set(re.findall(r"""["']([a-z_]+)["']\s+(?:not\s+)?in\s+expected_output""", source))
        allowed = dashboard_skill_module._EXPECTATION_KEYS - dashboard_skill_module._ROUTING_KEYS
        assert read == set(allowed)

    def test_a_routing_key_is_accepted(self) -> None:
        """``test_kind`` in the expectation routes the item, and must not be rejected as unread."""
        _validate_expectation({**_DE01_EXPECTED, "test_kind": "agentic_dashboard_skill"})

    def test_a_misspelt_key_is_rejected_up_front(self) -> None:
        with pytest.raises(ValueError, match=r"states \['size'\], which no check reads"):
            _validate_expectation({**_DE01_EXPECTED, "size": [{"text": "n", "columns": 6}]})

    def test_a_valid_sizes_expectation_is_accepted(self) -> None:
        _validate_expectation(
            {
                **_DE01_EXPECTED,
                "sizes": [
                    {"visualization": "v", "rows": 22, "min_columns": 12},
                    {"container": "group", "grows": "size"},
                    {"switcher": ["a", "b"], "min_rows": 22},
                    {"container_path": [{"section": 0, "widget_index": 1}], "columns": 12},
                ],
            }
        )

    def test_sizes_on_a_case_that_expects_no_dashboard_is_rejected(self) -> None:
        """A refusal publishes no size check, so the entry would assert nothing."""
        refusal = {"expects_dashboard": False, "answer_must_include": ["cannot"]}
        _validate_expectation(refusal)
        with pytest.raises(ValueError, match="no dashboard whose sizes could be checked"):
            _validate_expectation({**refusal, "sizes": [{"visualization": "v", "columns": 4}]})

    def test_a_widget_named_twice_is_rejected(self) -> None:
        """Two entries for one widget can ask for sizes that contradict each other."""
        twice = [{"visualization": "v", "columns": 4}, {"visualization": "v", "columns": 6}]
        with pytest.raises(ValueError, match="names a widget another entry names already"):
            _validate_expectation({**_DE01_EXPECTED, "sizes": twice})
        notes = [{"text": "All figures", "columns": 4}, {"text": "all  FIGURES", "rows": 5}]
        with pytest.raises(ValueError, match="names a widget another entry names already"):
            _validate_expectation({**_DE01_EXPECTED, "sizes": notes})
        _validate_expectation(
            {
                **_DE01_EXPECTED,
                "sizes": [
                    {"tab": "a", "visualization": "v", "columns": 4},
                    {"tab": "b", "visualization": "v", "columns": 6},
                ],
            }
        )

    def test_a_container_path_is_compared_hop_by_hop(self) -> None:
        """The same path with the keys of a hop in another order names the same container."""
        paths = [
            {"container_path": [{"section": 0, "widget_index": 1}], "columns": 12},
            {"container_path": [{"widget_index": 1, "section": 0}], "columns": 8},
        ]
        with pytest.raises(ValueError, match="names a widget another entry names already"):
            _validate_expectation({**_DE01_EXPECTED, "sizes": paths})

    @pytest.mark.parametrize("no_tab", [{}, {"tab": None}])
    def test_entries_with_and_without_a_tab_are_rejected_together(self, no_tab: dict) -> None:
        mixed = [{**no_tab, "visualization": "v", "columns": 4}, {"tab": "t", "visualization": "w", "columns": 6}]
        with pytest.raises(ValueError, match="either all name a tab or none does"):
            _validate_expectation({**_DE01_EXPECTED, "sizes": mixed})

    def test_a_fractional_height_is_accepted(self) -> None:
        """gen-ai writes a container's computed height as a float, so an item can expect one."""
        _validate_expectation({**_DE01_EXPECTED, "sizes": [{"container": "group", "rows": 22.5, "min_columns": 6}]})

    def test_the_width_limit_is_the_grid(self) -> None:
        _validate_expectation({**_DE01_EXPECTED, "sizes": [{"visualization": "v", "columns": 12}]})
        with pytest.raises(ValueError, match="cannot exceed the 12-column grid"):
            _validate_expectation({**_DE01_EXPECTED, "sizes": [{"visualization": "v", "min_columns": 13}]})

    def test_an_empty_container_id_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="container must be a container id"):
            _validate_expectation({**_DE01_EXPECTED, "sizes": [{"container": "", "columns": 6}]})


class TestLayoutContainerEntries:
    """A layout section's ``widgets`` can name a container, so a whole section holding one can be checked."""

    _WHOLE = [
        {
            "sections": [
                {
                    "title": "Products overview",
                    "widgets": [
                        _ORDER_STATUS,
                        {"container": "group"},
                        {"switcher": _SWITCHER_CHARTS},
                        {"text": _NOTE_TEXT},
                    ],
                }
            ]
        }
    ]

    def _score(self, operations: list[dict], layout: list[dict]) -> DashboardEvaluation:
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "min_new_visualizations": 0,
            "layout": layout,
        }
        patch = _patch_part([*_RETITLE, *operations], visualizations=[_ORDER_STATUS])
        return evaluate_dashboard_response(_patch_result(), _sized_base(), expected, True, patch_part=patch)

    def test_a_section_holding_a_container_matches_in_order(self) -> None:
        assert self._score([], self._WHOLE).layout_correct

    def test_a_container_moved_elsewhere_fails(self) -> None:
        """A change elsewhere must not move the container or the switcher next to it."""
        moved = [{"op": "move", "from": "/sections/0/widgets/1", "path": "/sections/0/widgets/3"}]
        ev = self._score(moved, self._WHOLE)
        assert not ev.layout_correct
        assert any("{'container': 'group'}" in f for f in ev.failures), ev.failures

    def test_a_container_is_named_by_its_id(self) -> None:
        other = [
            {
                "sections": [
                    {
                        "widgets": [
                            _ORDER_STATUS,
                            {"container": "other"},
                            {"switcher": _SWITCHER_CHARTS},
                            {"text": _NOTE_TEXT},
                        ]
                    }
                ]
            }
        ]
        assert not self._score([], other).layout_correct

    @pytest.mark.parametrize("entry", [{"container": ""}, {"container": 5}, {"container": "group", "text": "x"}])
    def test_an_unusable_container_entry_is_rejected_up_front(self, entry: dict) -> None:
        layout = [{"sections": [{"widgets": [entry]}]}]
        with pytest.raises(ValueError, match="'container': id"):
            _validate_expectation({**_DE01_EXPECTED, "layout": layout})


class TestConditionalScoreNames:
    """``DASHBOARD_CONDITIONAL_SCORES`` is what a report reads: exactly the checks published only when they apply."""

    _CORE = {
        "dashboard_drafted",
        "dashboard_part_present",
        "dashboard_skill_activated",
        "saved_dashboard_id_correct",
        "charts_matched",
        "new_visualizations_met",
    }

    def test_the_constant_names_every_conditional_check_and_nothing_else(self) -> None:
        """A check added to the evaluator but not to the constant would go unread by the report."""
        applies = dashboard_skill_module._Applies(
            **{f.name: f.name != "refusal" for f in dataclasses.fields(dashboard_skill_module._Applies)}
        )
        evaluation = DashboardEvaluation(
            drafted=True,
            part_present=True,
            charts_matched=True,
            date_range_correct=True,
            new_visualizations_met=True,
            applies=applies,
        )
        assert set(evaluation.strict_checks) - self._CORE == set(dashboard_skill_module.DASHBOARD_CONDITIONAL_SCORES)

    def test_a_case_that_applies_none_publishes_the_core_only(self) -> None:
        applies = dashboard_skill_module._Applies(patch=False, date=False, filters=False)
        evaluation = DashboardEvaluation(
            drafted=True,
            part_present=True,
            charts_matched=True,
            date_range_correct=True,
            new_visualizations_met=True,
            applies=applies,
        )
        assert set(evaluation.strict_checks) == self._CORE


_TOTAL_SALES, _GROSS_PROFIT = "adf2b786-32bd-4864-b251-7e2cfe9a006f", "b666412b-3c13-4e80-9b3f-7787558aa3ce"
_MAP = "6bb6723e-3bcb-4833-96f7-844cf81b56ef"


class TestSizesOnARealPatch:
    """``sizes`` on the parts a live run returned, not on a hand-built shape: gen-ai writes a resize as ``add``."""

    _SIZES = [
        {"switcher": [_TOTAL_SALES, _GROSS_PROFIT], "columns": 4},
        {"container": "qa30476_k3", "columns": 12},
        {"visualization": _MAP, "min_columns": 6},
    ]

    def _score(self, fixtures_dir: Path, operations: list[dict] | None = None) -> DashboardEvaluation:
        recorded = json.loads((fixtures_dir / "dashboard_skill_sizes_switcher_in_container.json").read_text())
        assert isinstance(recorded, dict), "the fixture must be a JSON object"
        dashboard_part, patch_part = recorded["dashboard_part"], recorded["patch_part"]
        assert isinstance(dashboard_part, dict), "the fixture's dashboard_part must be an object"
        assert isinstance(patch_part, dict), "the fixture's patch_part must be an object"
        if operations is not None:
            patch_part = {**patch_part, "patch": {**patch_part["patch"], "operations": operations}}
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": "qa30476_layout_dashboard",
            "visualizations": [{"id": "603bbd58-ea50-4607-ad20-418bd95c06c8", "title": "Top 10 Sellers"}],
            "min_new_visualizations": 0,
            "sizes": self._SIZES,
        }
        _validate_expectation(expected)
        return evaluate_dashboard_response(_patch_result(), dashboard_part, expected, True, patch_part=patch_part)

    def test_the_recorded_resize_of_the_switcher_passes(self, fixtures_dir: Path) -> None:
        ev = self._score(fixtures_dir)
        assert ev.strict_checks["dashboard_sizes_correct"] is True, ev.failures

    def test_the_same_width_on_the_container_fails(self, fixtures_dir: Path) -> None:
        """On the recorded dashboard: the width lands on the container instead."""
        ev = self._score(fixtures_dir, [{"op": "add", "path": "/sections/0/widgets/7/columns", "value": 4}])
        assert "the dashboard container 'qa30476_k3': columns expected 12, got 4" in ev.failures
        assert any("switcher" in f and "columns expected 4, got 6" in f for f in ev.failures), ev.failures


# ── dashboard tags and search scope ─────────────────────────────────────────
def _tagged_draft(tags: object) -> dict:
    part = _dashboard_part(
        [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)],
        date_filter=_THIS_YEAR_FILTER,
    )
    if tags is not None:
        part["dashboard"]["tags"] = tags
    return part


_TAGGED_EXPECTED = {**_DC05_EXPECTED, "dashboard_tags": ["user_custom_dashboard"]}
# An edit case whose chart keeps its title and width, so only the tag checks decide it.
_TAG_EDIT_EXPECTED = {
    **_DE01_EXPECTED,
    "visualizations": [{"id": _ORDER_STATUS, "title": "Order status", "columns": 4}],
}


class TestDashboardTags:
    def test_a_draft_carrying_the_tag_passes(self) -> None:
        ev = evaluate_dashboard_response(
            _draft_result(), _tagged_draft(["user_custom_dashboard"]), _TAGGED_EXPECTED, True
        )
        assert ev.strict_checks["dashboard_tags_correct"] is True
        assert ev.strict_pass, ev.failures

    def test_extra_tags_are_allowed(self) -> None:
        part = _tagged_draft(["sales", "user_custom_dashboard"])
        assert evaluate_dashboard_response(_draft_result(), part, _TAGGED_EXPECTED, True).tags_correct

    def test_a_draft_without_tags_fails(self) -> None:
        ev = evaluate_dashboard_response(_draft_result(), _tagged_draft(None), _TAGGED_EXPECTED, True)
        assert ev.strict_checks["dashboard_tags_correct"] is False
        assert "the dashboard is missing tag(s) ['user_custom_dashboard']; it carries []" in ev.failures

    def test_a_tag_differing_in_case_fails(self) -> None:
        """GoodData keeps tags as written, so the case asks for the exact tag."""
        ev = evaluate_dashboard_response(
            _draft_result(), _tagged_draft(["User_Custom_Dashboard"]), _TAGGED_EXPECTED, True
        )
        assert not ev.tags_correct

    def test_surrounding_spaces_are_ignored(self) -> None:
        part = _tagged_draft([" user_custom_dashboard "])
        assert evaluate_dashboard_response(_draft_result(), part, _TAGGED_EXPECTED, True).tags_correct

    def test_tags_that_are_not_a_list_count_as_none(self) -> None:
        ev = evaluate_dashboard_response(
            _draft_result(), _tagged_draft("user_custom_dashboard"), _TAGGED_EXPECTED, True
        )
        assert not ev.tags_correct

    def test_an_edit_reads_the_tags_the_patch_leaves(self) -> None:
        expected = {**_TAG_EDIT_EXPECTED, "dashboard_tags": ["user_custom_dashboard"]}
        patch_part = _patch_part(
            [{"op": "add", "path": "/tags", "value": ["user_custom_dashboard"]}], visualizations=[_ORDER_STATUS]
        )
        ev = evaluate_dashboard_response(_patch_result(), _edit_base_part(), expected, True, patch_part=patch_part)
        assert ev.strict_pass, ev.failures

    def test_an_edit_that_leaves_the_tags_alone_fails(self) -> None:
        expected = {**_TAG_EDIT_EXPECTED, "dashboard_tags": ["user_custom_dashboard"]}
        patch_part = _patch_part(
            [{"op": "add", "path": "/description", "value": "Orders by status"}],
            visualizations=[_ORDER_STATUS],
        )
        ev = evaluate_dashboard_response(_patch_result(), _edit_base_part(), expected, True, patch_part=patch_part)
        assert ev.strict_checks["dashboard_tags_correct"] is False

    def test_an_edit_on_a_dashboard_that_already_has_the_tag_fails(self) -> None:
        """Otherwise an edit that never touched the tags would pass on the saved dashboard's own tag."""
        expected = {**_TAG_EDIT_EXPECTED, "dashboard_tags": ["user_custom_dashboard"]}
        base = _edit_base_part()
        base["dashboard"]["tags"] = ["user_custom_dashboard"]
        patch_part = _patch_part(
            [{"op": "add", "path": "/description", "value": "Orders by status"}], visualizations=[_ORDER_STATUS]
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch_part)
        assert ev.strict_checks["dashboard_tags_correct"] is False
        assert (
            "the saved dashboard already carries tag(s) ['user_custom_dashboard'], so the edit cannot show it "
            "added them" in ev.failures
        )

    def test_an_edit_that_drops_a_saved_tag_fails(self) -> None:
        """The editor sends the whole tag list, so adding one tag can replace the others."""
        expected = {**_TAG_EDIT_EXPECTED, "dashboard_tags": ["q4"]}
        base = _edit_base_part()
        base["dashboard"]["tags"] = ["sales", "finance"]
        patch_part = _patch_part([{"op": "add", "path": "/tags", "value": ["q4"]}], visualizations=[_ORDER_STATUS])
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch_part)
        assert "the edit dropped tag(s) ['finance', 'sales'] the saved dashboard carried" in ev.failures
        assert not ev.tags_correct

    def test_an_edit_that_keeps_the_saved_tags_and_adds_one_passes(self) -> None:
        expected = {**_TAG_EDIT_EXPECTED, "dashboard_tags": ["q4"]}
        base = _edit_base_part()
        base["dashboard"]["tags"] = ["sales", "finance"]
        patch_part = _patch_part(
            [{"op": "add", "path": "/tags", "value": ["sales", "finance", "q4"]}], visualizations=[_ORDER_STATUS]
        )
        ev = evaluate_dashboard_response(_patch_result(), base, expected, True, patch_part=patch_part)
        assert ev.strict_pass, ev.failures

    def test_a_case_without_the_key_does_not_publish_the_score(self) -> None:
        ev = evaluate_dashboard_response(_draft_result(), _tagged_draft(None), _DC05_EXPECTED, True)
        assert "dashboard_tags_correct" not in ev.strict_checks
        assert ev.strict_pass

    def test_no_draft_fails_the_tag_check(self) -> None:
        ev = evaluate_dashboard_response(None, None, _TAGGED_EXPECTED, True)
        assert ev.strict_checks["dashboard_tags_correct"] is False


class TestTagAndScopeValidation:
    def test_valid_keys_are_accepted(self) -> None:
        _validate_expectation(
            {
                **_DC05_EXPECTED,
                "dashboard_tags": ["user_custom_dashboard"],
                "search_scope": {"include_tags": ["sales"], "exclude_tags": ["internal"]},
                "must_not_contain": [{"id": _RETURN_CUSTOMERS}],
            }
        )

    @pytest.mark.parametrize("value", [[], "user_custom_dashboard", [""], ["  "], [1], None])
    def test_unusable_dashboard_tags_are_rejected(self, value: object) -> None:
        with pytest.raises(ValueError, match="dashboard_tags must"):
            _validate_expectation({**_DC05_EXPECTED, "dashboard_tags": value})

    def test_dashboard_tags_on_a_refusal_are_rejected(self) -> None:
        refusal = {
            "type": "dashboard",
            "expects_dashboard": False,
            "answer_must_include": ["cannot"],
            "dashboard_tags": ["user_custom_dashboard"],
        }
        with pytest.raises(ValueError, match="no dashboard whose tags"):
            _validate_expectation(refusal)

    def test_search_scope_on_a_refusal_is_rejected(self) -> None:
        refusal = {
            "type": "dashboard",
            "expects_dashboard": False,
            "answer_must_include": ["cannot"],
            "search_scope": {"exclude_tags": ["internal"]},
            "must_not_contain": [{"id": _RETURN_CUSTOMERS}],
        }
        with pytest.raises(ValueError, match="cannot show the search_scope was applied"):
            _validate_expectation(refusal)

    @pytest.mark.parametrize(
        "entry",
        [
            {"title": "Return Customers"},
            {"id": None, "title": "Return Customers"},
            {"id": "", "title": "Return Customers"},
            {"id": "  "},
            {"id": 0},
        ],
    )
    def test_search_scope_needs_ids_in_must_not_contain(self, entry: dict) -> None:
        with pytest.raises(
            ValueError, match=r"every must_not_contain entry needs the chart's id|must be a non-empty string"
        ):
            _validate_expectation(
                {**_DC05_EXPECTED, "search_scope": {"exclude_tags": ["internal"]}, "must_not_contain": [entry]}
            )

    @pytest.mark.parametrize(
        ("scope", "message"),
        [
            ({}, "search_scope must name"),
            (["internal"], "search_scope must name"),
            ({"exclude": ["internal"]}, r"search_scope cannot state \['exclude'\]"),
            ({"exclude_tags": []}, "search_scope.exclude_tags must be a non-empty list"),
            ({"include_tags": [""]}, "search_scope.include_tags must hold non-empty tag strings"),
            ({"include_tags": ["a"], "exclude_tags": [" a "]}, r"includes and excludes the same tag\(s\) \['a'\]"),
        ],
    )
    def test_unusable_search_scope_is_rejected(self, scope: object, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            _validate_expectation({**_DC05_EXPECTED, "search_scope": scope, "must_not_contain": [{"id": "x"}]})

    def test_a_search_scope_without_must_not_contain_is_rejected(self) -> None:
        """Nothing would grade the scope: the item passes whether or not gen-ai applies it."""
        with pytest.raises(ValueError, match="search_scope needs must_not_contain"):
            _validate_expectation({**_DC05_EXPECTED, "search_scope": {"exclude_tags": ["internal"]}})


_SCOPED = {**_DC05_EXPECTED, "must_not_contain": [{"id": _RETURN_CUSTOMERS}]}


class TestSearchScopeIsSent:
    def _run(self, expected_output: dict) -> MagicMock:
        client = MagicMock()
        client.send_message.return_value = _chat_result(
            tool_calls=[_tool_call("draft_dashboard", _draft_result())], parts=[_tagged_draft(None)]
        )
        with patch("gooddata_eval.core.agentic.dashboard_skill.ChatClient", return_value=client) as factory:
            run_agentic_dashboard_skill(
                host="https://example.invalid",
                token="token",
                workspace_id="ws",
                question="Build a customer dashboard.",
                expected_output=expected_output,
                initial_conversation_id="conv-1",
            )
        return factory

    def test_the_scope_becomes_the_search_options(self) -> None:
        factory = self._run({**_SCOPED, "search_scope": {"exclude_tags": ["internal"]}})
        assert factory.call_args.kwargs["search_options"] == {"excludeTags": ["internal"]}

    def test_both_lists_are_sent(self) -> None:
        factory = self._run({**_SCOPED, "search_scope": {"include_tags": ["a"], "exclude_tags": ["b"]}})
        assert factory.call_args.kwargs["search_options"] == {"includeTags": ["a"], "excludeTags": ["b"]}

    def test_no_scope_sends_no_search_options(self) -> None:
        assert self._run(_DC05_EXPECTED).call_args.kwargs["search_options"] is None


class TestDashboardTagsOnARecordedDraft:
    """A draft recorded live on a staging workspace (2026-12-04, gen-ai on staging that day).

    The user asked for the tag in the question, and the draft tool wrote it onto the document.
    """

    _EXPECTED = {
        "type": "dashboard",
        "visualizations": [
            {"id": "60dd3592-1322-4260-aaad-bd51cdcb1343", "title": "Net Sales Over Time"},
            {"id": "a2b50fff-c7eb-444c-95e6-67037d2544d6", "title": "Orders Over Time"},
        ],
        "date_range": None,
        "min_new_visualizations": 0,
        "dashboard_tags": ["user_custom_dashboard"],
    }

    def _part(self, fixtures_dir: Path) -> dict:
        return json.loads((fixtures_dir / "dashboard_skill_tagged_draft.json").read_text())

    def test_the_recorded_draft_passes(self, fixtures_dir: Path) -> None:
        ev = evaluate_dashboard_response(_draft_result(), self._part(fixtures_dir), self._EXPECTED, True)
        assert ev.strict_pass, ev.failures

    def test_the_recorded_draft_without_its_tags_fails(self, fixtures_dir: Path) -> None:
        part = self._part(fixtures_dir)
        del part["dashboard"]["tags"]
        ev = evaluate_dashboard_response(_draft_result(), part, self._EXPECTED, True)
        assert ev.strict_checks["dashboard_tags_correct"] is False


_AUTHORED = "returns_by_brand_5d1c0e2a"
_NET_SALES_METRIC = "metric/net_sales"
_CATEGORY = "label/product_category"


def _authored_body(viz_id: str, metrics: list[str], dimensions: list[str], *, title: str = "Authored") -> dict:
    """An AAC chart body as ``references.new_visualizations`` carries it."""
    fields = {f"m{i}": uri for i, uri in enumerate(metrics)} | {f"a{i}": uri for i, uri in enumerate(dimensions)}
    return {
        "id": viz_id,
        "type": "bar_chart",
        "title": title,
        "query": {"fields": fields},
        "metrics": [f"m{i}" for i in range(len(metrics))],
        "view_by": [f"a{i}" for i in range(len(dimensions))],
    }


def _draft_with_authored(body: dict, *, widget_title: str = "Whatever the agent called it") -> dict:
    part = _dashboard_part(
        [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget(widget_title, body["id"])],
        date_filter=_ALL_TIME_FILTER,
        visualizations=[_ACTIVITY_BY_HOUR],
    )
    part["references"]["new_visualizations"] = [body]
    return part


def _match_expected(match: dict, **entry: object) -> dict:
    return {
        "type": "dashboard",
        "visualizations": [
            {"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"},
            {"id": None, "match": match, **entry},
        ],
        "min_new_visualizations": 1,
    }


def _evaluate_draft(part: dict, expected: dict) -> DashboardEvaluation:
    _validate_expectation(expected)
    return evaluate_dashboard_response(_draft_result(new_visualization_count=1), part, expected, skill_activated=True)


class TestAuthoredChartContent:
    def test_an_authored_chart_is_matched_by_what_it_shows_whatever_its_title(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY]))
        ev = _evaluate_draft(part, _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}))
        assert ev.strict_pass, ev.failures

    def test_a_chart_of_another_metric_does_not_match(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, ["metric/total_sales"], [_CATEGORY]))
        ev = _evaluate_draft(part, _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}))
        assert not ev.charts_matched
        assert any("missing authored chart matching" in f for f in ev.failures)

    def test_a_list_of_uris_accepts_any_one_of_them(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, ["metric/cogs_orders"], [_CATEGORY]))
        expected = _match_expected({"metrics": [["metric/cogs", "metric/cogs_orders"]], "dimensions": [_CATEGORY]})
        assert _evaluate_draft(part, expected).strict_pass

    def test_more_than_asked_is_allowed_unless_exact(self) -> None:
        body = _authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY, "label/customer_country"])
        part = _draft_with_authored(body)
        loose = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}
        assert _evaluate_draft(part, _match_expected(loose)).strict_pass
        assert not _evaluate_draft(part, _match_expected({**loose, "exact": True})).charts_matched

    def test_a_date_granularity_matches_in_either_spelling(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, [_NET_SALES_METRIC], ["attribute/date.quarter"]))
        expected = _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": ["label/date.quarter"]})
        assert _evaluate_draft(part, expected).strict_pass

    def test_an_existing_chart_showing_the_same_does_not_satisfy_an_authored_one(self) -> None:
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Sales", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(_authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY]))
        ev = _evaluate_draft(part, _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}))
        assert not ev.charts_matched

    def test_source_any_accepts_an_existing_chart_that_shows_the_same(self) -> None:
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Sales", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(_authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY]))
        expected = _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}, source="any")
        expected["min_new_visualizations"] = 0
        assert _evaluate_draft(part, expected).strict_pass

    @pytest.mark.parametrize(
        ("where", "state", "matches"),
        [
            ("chart", {"include": ["Electronics"]}, False),
            ("measure", {"include": ["Electronics"]}, False),
            ("chart", {"exclude": ["Electronics"]}, False),
            # AD's "All" selection keeps every value.
            ("chart", {}, True),
            ("measure", {"exclude": []}, True),
        ],
    )
    def test_source_any_does_not_take_an_existing_chart_that_keeps_only_some_attribute_values(
        self, where: str, state: dict, matches: bool
    ) -> None:
        body = _authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales in Electronics")
        category_filter = {"f0": {"type": "attribute_filter", "using": _CATEGORY, "state": state}}
        if where == "chart":
            body["query"]["filter_by"] = category_filter
        else:
            body["query"]["fields"]["m0"] = {"using": _NET_SALES_METRIC, "filter_by": category_filter}
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Sales in Electronics", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(body)
        expected = _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}, source="any")
        expected["min_new_visualizations"] = 0
        assert _evaluate_draft(part, expected).charts_matched is matches

    @pytest.mark.parametrize(
        ("narrowing", "matches"),
        [
            ({"type": "text_filter", "using": _CATEGORY, "condition": "is", "values": ["Electronics"]}, False),
            ({"type": "text_filter", "using": _CATEGORY, "condition": "contains", "value": "Elec"}, False),
            ({"type": "ranking_filter", "using": _NET_SALES_METRIC, "top": 5}, False),
            (
                {"type": "metric_value_filter", "using": _NET_SALES_METRIC, "condition": "GREATER_THAN", "value": 0},
                False,
            ),
            # "All": every row stays.
            ({"type": "text_filter", "using": _CATEGORY, "condition": "isNot", "values": []}, True),
            ({"type": "text_filter", "using": _CATEGORY, "condition": "contains", "value": ""}, True),
            ({"type": "metric_value_filter", "using": _NET_SALES_METRIC}, True),
            ({"type": "metric_value_filter", "using": _NET_SALES_METRIC, "conditions": []}, True),
            # An attribute filter on a date label, as the convertor nests it in the date filter.
            (
                {
                    "type": "date_filter",
                    "using": "date",
                    "with": {
                        "y": {"type": "attribute_filter", "using": "label/date.year", "state": {"include": ["2023"]}}
                    },
                },
                False,
            ),
            # A date filter sets the period, not the rows.
            ({"type": "date_filter", "using": "dataset/date", "from": -11, "to": 0, "granularity": "MONTH"}, True),
            # Unless it keeps only the rows with no date.
            ({"type": "date_filter", "using": "dataset/date", "empty_values": "only"}, False),
            ({"type": "date_filter", "using": "dataset/date", "empty_values": "include"}, True),
        ],
    )
    @pytest.mark.parametrize("where", ["chart", "measure"])
    def test_source_any_does_not_take_an_existing_chart_that_keeps_only_some_rows(
        self, where: str, narrowing: dict, matches: bool
    ) -> None:
        body = _authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY], title="Top Net Sales")
        if where == "chart":
            body["query"]["filter_by"] = {"f0": narrowing}
        else:
            body["query"]["fields"]["m0"] = {"using": _NET_SALES_METRIC, "filter_by": {"f0": narrowing}}
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Top Net Sales", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(body)
        expected = _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}, source="any")
        expected["min_new_visualizations"] = 0
        assert _evaluate_draft(part, expected).charts_matched is matches

    def test_an_authored_chart_that_filters_still_matches(self) -> None:
        body = _authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY])
        body["query"]["filter_by"] = {
            "f0": {"type": "attribute_filter", "using": "label/order_status", "state": {"include": ["Processed"]}}
        }
        part = _draft_with_authored(body)
        match = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}
        assert _evaluate_draft(part, _match_expected(match)).strict_pass
        assert _evaluate_draft(part, _match_expected(match, source="any")).strict_pass

    def test_must_not_contain_with_source_any_still_catches_an_existing_chart_that_filters(self) -> None:
        body = _authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY])
        body["query"]["filter_by"] = {
            "f0": {"type": "attribute_filter", "using": _CATEGORY, "state": {"include": ["Electronics"]}}
        }
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Sales", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(body)
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
            "must_not_contain": [{"match": {"metrics": [_NET_SALES_METRIC]}, "source": "any"}],
            "min_new_visualizations": 0,
        }
        assert any(_NET_SALES in f and "must not be" in f for f in _evaluate_draft(part, expected).failures)

    def test_source_any_still_accepts_an_authored_chart(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY]))
        expected = _match_expected({"metrics": [_NET_SALES_METRIC]}, source="any")
        assert _evaluate_draft(part, expected).strict_pass

    def test_a_body_the_model_cannot_read_is_read_off_its_fields(self) -> None:
        # An arithmetic measure, as the convertor writes an existing chart's: its using is a list.
        body = {
            "id": _AUTHORED,
            "type": "bar_chart",
            "title": "Net Sales and Returns",
            "query": {
                "fields": {
                    "m0": _NET_SALES_METRIC,
                    "m1": "metric/total_returns",
                    "m2": {"operator": "SUM", "using": ["m0", "m1"]},
                    "m3": {"using": "label/customer_id", "aggregation": "COUNT"},
                    "a0": _CATEGORY,
                }
            },
            "metrics": ["m0", "m1", "m2", "m3"],
            "view_by": ["a0"],
        }
        # A counted attribute is a metric, as when the body can be read; the arithmetic measure names no uri.
        assert _chart_content(body) == (
            {_NET_SALES_METRIC, "metric/total_returns", "label/customer_id"},
            {_CATEGORY},
        )
        part = _draft_with_authored(body)
        assert _evaluate_draft(part, _match_expected({"metrics": [_NET_SALES_METRIC]})).strict_pass

    def test_two_entries_need_two_charts(self) -> None:
        net_sales = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}
        orders = {"metrics": ["metric/of_orders"], "dimensions": [_CATEGORY]}
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": net_sales}, {"id": None, "match": orders}],
            "min_new_visualizations": 0,
        }
        combo = _authored_body(_AUTHORED, [_NET_SALES_METRIC, "metric/of_orders"], [_CATEGORY])
        ev = _evaluate_draft(_draft_with_authored(combo), expected)
        assert any("each needs a chart of its own" in f for f in ev.failures), ev.failures
        # The combo chart is either one's; a second chart for the other is enough.
        part = _draft_with_authored(combo)
        part["dashboard"]["tabs"][0]["sections"][0]["widgets"].append(_widget("Orders", "orders_by_category"))
        part["references"]["new_visualizations"].append(
            _authored_body("orders_by_category", ["metric/of_orders"], [_CATEGORY])
        )
        assert _evaluate_draft(part, expected).strict_pass, _evaluate_draft(part, expected).failures

    @pytest.mark.parametrize("second_title", ["Net Sales", "Net Sales (EU)"])
    def test_title_entries_may_share_a_chart_placed_twice(self, second_title: str) -> None:
        # One authored chart, placed twice: under the same title, or under one of its own each time.
        part = _draft_with_authored(
            _authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY]), widget_title="Net Sales"
        )
        part["dashboard"]["tabs"][0]["sections"][0]["widgets"].append(_widget(second_title, _AUTHORED))
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "title": "Net Sales"}, {"id": None, "title": second_title}],
            "min_new_visualizations": 0,
        }
        assert _evaluate_draft(part, expected).strict_pass, _evaluate_draft(part, expected).failures

    @pytest.mark.parametrize(
        "second",
        [{"id": None, "title": "Net Sales"}, {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}}],
    )
    def test_two_entries_on_a_chart_placed_once_need_it_placed_twice(self, second: dict) -> None:
        part = _draft_with_authored(
            _authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY]), widget_title="Net Sales"
        )
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "title": "Net Sales"}, second],
            "min_new_visualizations": 0,
        }
        failures = _evaluate_draft(part, expected).failures
        assert any("each needs a widget of its own" in f for f in failures), failures

    def test_a_missing_chart_of_any_source_is_not_blamed_on_authored_charts(self) -> None:
        part = _dashboard_part([_widget("Activity by Hour", _ACTIVITY_BY_HOUR)], date_filter=_ALL_TIME_FILTER)
        expected = _match_expected({"metrics": [_NET_SALES_METRIC]}, source="any")
        expected["min_new_visualizations"] = 0
        failures = _evaluate_draft(part, expected).failures
        assert any(f.startswith("missing chart matching") and "(existing or authored)" in f for f in failures)
        assert not any("listed no authored charts" in f for f in failures)

    @pytest.mark.parametrize(
        "entry",
        [
            {"title": "X", "match": {}},
            {"title": "X", "match": "bad"},
            {"title": "X", "source": "any"},
            {"title": "X", "match": {"metrics": [_NET_SALES_METRIC]}},
        ],
    )
    def test_a_tab_entry_with_a_title_cannot_carry_a_match(self, entry: dict) -> None:
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}}],
            "tabs": [{"title": "Sales", "visualizations": [entry]}],
            "min_new_visualizations": 1,
        }
        with pytest.raises(ValueError, match=r"\{'match': \.\.\.\}"):
            _validate_expectation(expected)

    def test_a_layout_error_names_every_chart_form(self) -> None:
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}}],
            "layout": [{"sections": [{"title": None, "visualizations": [{"match": {}}]}]}],
            "min_new_visualizations": 1,
        }
        with pytest.raises(ValueError, match=r"chart ids, \{'title': \.\.\.\} or \{'match': \.\.\.\}"):
            _validate_expectation(expected)

    def test_a_body_without_a_query_matches_nothing(self) -> None:
        part = _draft_with_authored({"id": _AUTHORED, "type": "bar_chart", "title": "Authored"})
        ev = _evaluate_draft(part, _match_expected({"metrics": [_NET_SALES_METRIC]}))
        assert not ev.charts_matched

    def test_a_title_beside_a_match_is_compared_but_not_used_to_find_the_chart(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY]))
        ev = _evaluate_draft(part, _match_expected({"metrics": [_NET_SALES_METRIC]}, title="Net Sales by Category"))
        # On creation the title is the agent's choice: recorded, not failed.
        assert ev.charts_matched
        assert ev.strict_pass
        assert ev.diagnostics["titles_matched"] is False

    def test_must_not_contain_by_match_catches_a_chart_that_should_be_gone(self) -> None:
        part = _draft_with_authored(_authored_body(_AUTHORED, [_NET_SALES_METRIC], [_CATEGORY]))
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
            "must_not_contain": [
                {"match": {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}, "source": "authored"}
            ],
            "min_new_visualizations": 0,
        }
        ev = _evaluate_draft(part, expected)
        assert any("is on the dashboard" in f and _AUTHORED in f for f in ev.failures)

    def test_must_not_contain_by_match_reads_the_source_it_names(self) -> None:
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Net Sales", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(_authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY]))
        match = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}

        def forbidden(entry: dict) -> list[str]:
            expected = {
                "type": "dashboard",
                "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
                "must_not_contain": [entry],
                "min_new_visualizations": 0,
            }
            return [f for f in _evaluate_draft(part, expected).failures if "must not be" in f]

        # source: any looks among every chart, so a chart placed in its stead from the catalog fails.
        assert any(_NET_SALES in f for f in forbidden({"match": match, "source": "any"}))
        # "Take off the chart we just made": an existing chart showing the same may stay.
        assert forbidden({"match": match, "source": "authored"}) == []

    def test_must_not_contain_needs_a_source_beside_a_match(self) -> None:
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
            "must_not_contain": [{"match": {"metrics": [_NET_SALES_METRIC]}}],
            "min_new_visualizations": 0,
        }
        with pytest.raises(ValueError, match="needs a source"):
            _validate_expectation(expected)

    def test_must_not_contain_rejects_a_title_beside_a_match(self) -> None:
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
            "must_not_contain": [{"match": {"metrics": [_NET_SALES_METRIC]}, "title": "Net Sales"}],
            "min_new_visualizations": 0,
        }
        with pytest.raises(ValueError, match="a title beside it would be compared with nothing"):
            _validate_expectation(expected)

    def test_an_edit_finds_a_chart_an_earlier_turn_authored(self) -> None:
        body = _authored_body(_AUTHORED, ["metric/total_returns"], ["label/product_brand"])
        base = _edit_base_part([_widget("Returns by Brand", _AUTHORED)], visualizations=[])
        patch = _patch_part([{"op": "replace", "path": "/sections/0/widgets/0/columns", "value": 12}])
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": None, "match": {"metrics": ["metric/total_returns"]}, "columns": 12}],
            "min_new_visualizations": 0,
        }
        _validate_expectation(expected)

        def run(earlier: dict | None) -> DashboardEvaluation:
            return evaluate_dashboard_response(
                _patch_result(), base, expected, True, patch_part=patch, earlier_authored=earlier
            )

        assert run({_AUTHORED: body}).strict_pass
        # The patch's references do not carry a chart authored before it.
        assert not run(None).charts_matched

    @pytest.mark.parametrize(
        ("entry", "message"),
        [
            ({"id": _NET_SALES, "match": {"metrics": [_NET_SALES_METRIC]}}, "an id already names the chart"),
            ({"id": None, "match": {}}, "must name metrics and/or dimensions"),
            ({"id": None, "match": {"metrics": [_NET_SALES_METRIC], "type": "bar"}}, "cannot state"),
            ({"id": None, "match": {"metrics": ["net_sales"]}}, "must list uris"),
            ({"id": None, "match": {"metrics": [[]]}}, "must list uris"),
            ({"id": None, "match": {"metrics": [_NET_SALES_METRIC], "exact": "yes"}}, "exact must be true or false"),
            ({"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "source": "all"}, "source must be"),
            ({"id": None, "title": "Net Sales", "source": "any"}, "this entry has no match"),
        ],
    )
    def test_an_unusable_match_is_rejected_before_the_run(self, entry: dict, message: str) -> None:
        expected = {"type": "dashboard", "visualizations": [entry], "min_new_visualizations": 1}
        with pytest.raises(ValueError, match=message):
            _validate_expectation(expected)

    def test_a_match_can_name_a_chart_in_tabs_and_layout_and_must_not_contain(self) -> None:
        match = {"metrics": [_NET_SALES_METRIC]}
        _validate_expectation(
            {
                "type": "dashboard",
                "visualizations": [{"id": None, "match": match}],
                "tabs": [{"title": "Sales", "visualizations": [{"match": match, "source": "any"}]}],
                "layout": [{"sections": [{"title": None, "visualizations": [{"match": match}]}]}],
                "must_not_contain": [{"match": {"metrics": ["metric/total_sales"]}, "source": "any"}],
                "min_new_visualizations": 1,
            }
        )


class TestSimulatedReplyForContentMatches:
    def test_a_match_is_asked_for_by_what_it_shows(self) -> None:
        reply = build_simulated_reply(
            {
                "type": "dashboard",
                "visualizations": [
                    {"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"},
                    {
                        "id": None,
                        "match": {"metrics": [["metric/net_sales", "metric/total_sales"]], "dimensions": [_CATEGORY]},
                    },
                ],
                "min_new_visualizations": 0,
            }
        )
        # Either metric answers the entry, so the user offers both.
        assert "a new chart of either net sales or total sales by product category" in reply
        assert 'titled ""' not in reply

    @pytest.mark.parametrize(
        ("source", "said"),
        [("any", "a chart of net sales"), ("authored", "a new chart of net sales")],
    )
    def test_only_a_match_any_chart_answers_is_not_asked_for_as_new(self, source: str, said: str) -> None:
        reply = build_simulated_reply(
            {
                "type": "dashboard",
                "visualizations": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "source": source}],
                "min_new_visualizations": 0,
            }
        )
        assert f"use these charts: {said}." in reply

    def test_a_match_on_a_tab_is_named_by_what_it_shows(self) -> None:
        match = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}
        reply = build_simulated_reply(
            {
                "type": "dashboard",
                "visualizations": [
                    {"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"},
                    {"id": None, "match": match},
                ],
                "tabs": [
                    {"title": "Activity", "visualizations": [_ACTIVITY_BY_HOUR]},
                    {"title": "Sales", "visualizations": [{"match": match}]},
                ],
                "min_new_visualizations": 1,
            }
        )
        assert '"Activity by Hour" on the "Activity" tab' in reply
        assert 'a new chart of net sales by product category on the "Sales" tab' in reply
        assert '""' not in reply

    def test_a_titled_match_is_asked_for_by_what_it_shows_and_its_title(self) -> None:
        reply = build_simulated_reply(
            {
                "type": "dashboard",
                "visualizations": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "title": "Monthly sales"}],
                "min_new_visualizations": 0,
            }
        )
        # The grader still requires the fields, so the user names them, not only the title.
        assert "a new chart of net sales titled 'Monthly sales'" in reply


_ORDERS_METRIC = "metric/of_orders"


def _draft_with_charts(widgets: list[dict], bodies: list[dict]) -> dict:
    part = _dashboard_part(widgets, date_filter=_ALL_TIME_FILTER, visualizations=[_ACTIVITY_BY_HOUR])
    part["references"]["new_visualizations"] = bodies
    return part


class TestEachEntryIsAnsweredByItsOwnChart:
    _NET = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}

    @pytest.mark.parametrize(("second_width", "passes"), [(12, True), (6, False)])
    def test_two_entries_asking_a_width_need_two_widgets_that_wide(self, second_width: int, passes: bool) -> None:
        bodies = [
            _authored_body("A", [_NET_SALES_METRIC], [_CATEGORY]),
            _authored_body("B", [_NET_SALES_METRIC], [_CATEGORY]),
        ]
        widgets = [_widget("A", "A", columns=12), _widget("B", "B", columns=second_width)]
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": None, "match": self._NET, "columns": 12},
                {"id": None, "match": self._NET, "columns": 12},
            ],
            "min_new_visualizations": 0,
        }
        assert _evaluate_draft(_draft_with_charts(widgets, bodies), expected).strict_pass is passes

    @pytest.mark.parametrize(
        ("bound", "passes"),
        [
            ((("bar_chart", "order_date"), ("line_chart", "ship_date")), True),
            ((("line_chart", "order_date"), ("bar_chart", "ship_date")), False),
            ((("bar_chart", "ship_date"), ("line_chart", "order_date")), False),
            ((("bar_chart", "order_date"), ("bar_chart", "order_date")), False),
        ],
    )
    def test_type_and_date_are_read_off_the_chart_that_answers_each_entry(
        self, bound: tuple[tuple[str, str], ...], passes: bool
    ) -> None:
        bodies: list[dict] = []
        widgets: list[dict] = []
        for viz_id, (chart_type, date) in zip(("P", "Q"), bound, strict=True):
            body = _authored_body(viz_id, [_NET_SALES_METRIC], [_CATEGORY])
            body["type"] = chart_type
            bodies.append(body)
            widgets.append({**_widget(viz_id, viz_id), "date": date})
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": None, "match": self._NET, "chart_type": "bar_chart", "date_dataset": "order_date"},
                {"id": None, "match": self._NET, "chart_type": "line_chart", "date_dataset": "ship_date"},
            ],
            "min_new_visualizations": 0,
        }
        assert _evaluate_draft(_draft_with_charts(widgets, bodies), expected).strict_pass is passes

    @pytest.mark.parametrize(("charts", "passes"), [(("K",), False), (("K", "L"), True)])
    def test_two_match_entries_of_a_tab_need_two_charts(self, charts: tuple[str, ...], passes: bool) -> None:
        bodies = [_authored_body(c, [_NET_SALES_METRIC, _ORDERS_METRIC], [_CATEGORY]) for c in charts]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}}],
            "tabs": [
                {
                    "visualizations": [
                        {"match": {"metrics": [_NET_SALES_METRIC]}},
                        {"match": {"metrics": [_ORDERS_METRIC]}},
                    ]
                }
            ],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(_draft_with_charts([_widget(c, c) for c in charts], bodies), expected)
        assert evaluation.strict_pass is passes
        assert any("of its own" in f for f in evaluation.failures) is not passes

    @pytest.mark.parametrize(("charts", "passes"), [(("K", "K"), False), (("K", "L"), True)])
    def test_two_match_entries_of_a_layout_need_two_charts(self, charts: tuple[str, ...], passes: bool) -> None:
        bodies = [_authored_body(c, [_NET_SALES_METRIC, _ORDERS_METRIC], [_CATEGORY]) for c in sorted(set(charts))]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}}],
            "layout": [
                {
                    "tab": "overview",
                    "sections": [
                        {
                            "visualizations": [
                                {"match": {"metrics": [_NET_SALES_METRIC]}},
                                {"match": {"metrics": [_ORDERS_METRIC]}},
                            ]
                        }
                    ],
                }
            ],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(_draft_with_charts([_widget(c, c) for c in charts], bodies), expected)
        assert evaluation.strict_pass is passes
        assert any("of its own" in f for f in evaluation.failures) is not passes


class TestArithmeticInputsAreNotShown:
    def test_a_metric_only_an_arithmetic_measure_uses_is_not_shown(self) -> None:
        body = {
            "id": _AUTHORED,
            "type": "bar_chart",
            "title": "Margin",
            "query": {
                "fields": {
                    "m0": _NET_SALES_METRIC,
                    "m1": "metric/total_returns",
                    "m2": {"operator": "SUBTRACT", "using": ["m0", "m1"]},
                    "a0": _CATEGORY,
                }
            },
            "metrics": ["m2"],
            "view_by": [{"field": "a0"}],
        }
        assert _chart_content(body) == (set(), {_CATEGORY})
        assert not _evaluate_draft(
            _draft_with_authored(body), _match_expected({"metrics": [_NET_SALES_METRIC]})
        ).strict_pass


def test_must_not_contain_rejects_a_source_without_a_match() -> None:
    with pytest.raises(ValueError, match="has no match"):
        _validate_expectation(
            {
                "type": "dashboard",
                "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
                "must_not_contain": [{"title": "Net Sales", "source": "authored"}],
                "min_new_visualizations": 0,
            }
        )


class TestAllowRanking:
    """A question that asks for a top or bottom N itself ("our top 10 customers") is answered by a chart that ranks."""

    _RANKING = {"type": "ranking_filter", "using": "m0", "top": 10}
    _ONE_VALUE = {"type": "attribute_filter", "using": _CATEGORY, "state": {"include": ["Electronics"]}}
    _ALL = {"type": "attribute_filter", "using": "label/customer_id"}

    @pytest.mark.parametrize(
        ("filters", "allow_ranking", "matches"),
        [
            ([_RANKING], True, True),
            ([_RANKING], False, False),
            ([_RANKING, _ALL], True, True),
            ([_RANKING, _ONE_VALUE], True, False),
            ([_ONE_VALUE], True, False),
        ],
    )
    def test_takes_an_existing_chart_that_only_ranks(
        self, filters: list[dict], allow_ranking: bool, matches: bool
    ) -> None:
        body = _authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY], title="Top 10 Categories")
        body["query"]["filter_by"] = {f"f{i}": f for i, f in enumerate(filters)}
        part = _dashboard_part(
            [_widget("Activity by Hour", _ACTIVITY_BY_HOUR), _widget("Top 10 Categories", _NET_SALES)],
            date_filter=_ALL_TIME_FILTER,
        )
        part["references"]["visualizations"].append(body)
        entry: dict[str, object] = {"source": "any"}
        if allow_ranking:
            entry["allow_ranking"] = True
        expected = _match_expected({"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}, **entry)
        expected["min_new_visualizations"] = 0
        assert _evaluate_draft(part, expected).charts_matched is matches

    @pytest.mark.parametrize(
        ("entry", "error"),
        [
            (
                {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "allow_ranking": "yes", "source": "any"},
                "true or false",
            ),
            ({"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "allow_ranking": True}, "needs source 'any'"),
            (
                {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "allow_ranking": True, "source": "authored"},
                "needs source 'any'",
            ),
            ({"id": None, "title": "Top customers", "allow_ranking": True}, "has no match"),
        ],
    )
    def test_is_rejected_where_it_would_say_nothing(self, entry: dict, error: str) -> None:
        with pytest.raises(ValueError, match=error):
            _validate_expectation({"type": "dashboard", "visualizations": [entry], "min_new_visualizations": 0})

    def test_is_rejected_in_must_not_contain(self) -> None:
        gone = {"match": {"metrics": [_NET_SALES_METRIC]}, "source": "any", "allow_ranking": True}
        with pytest.raises(ValueError, match="allow_ranking has no say"):
            _validate_expectation(
                {
                    "type": "dashboard",
                    "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
                    "must_not_contain": [gone],
                    "min_new_visualizations": 0,
                }
            )

    def test_a_tab_entry_may_carry_it(self) -> None:
        match = {"metrics": [_NET_SALES_METRIC]}
        _validate_expectation(
            {
                "type": "dashboard",
                "visualizations": [{"id": None, "match": match, "source": "any", "allow_ranking": True}],
                "tabs": [
                    {"title": "Sales", "visualizations": [{"match": match, "source": "any", "allow_ranking": True}]}
                ],
                "min_new_visualizations": 0,
            }
        )


class TestEntriesShareNoChart:
    _NET = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}

    @pytest.mark.parametrize(("second_type", "passes"), [("bar_chart", True), ("line_chart", False)])
    def test_two_entries_asking_a_type_each_take_a_chart_of_that_type(self, second_type: str, passes: bool) -> None:
        bodies = [
            _authored_body("P", [_NET_SALES_METRIC], [_CATEGORY]),
            {**_authored_body("Q", [_NET_SALES_METRIC], [_CATEGORY]), "type": second_type},
        ]
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": None, "match": self._NET, "chart_type": "bar_chart"},
                {"id": None, "match": self._NET, "chart_type": "bar_chart"},
            ],
            "min_new_visualizations": 0,
        }
        widgets = [_widget("P", "P"), _widget("Q", "Q")]
        assert _evaluate_draft(_draft_with_charts(widgets, bodies), expected).strict_pass is passes

    def test_an_entry_that_could_take_either_chart_leaves_the_other_entry_its_only_one(self) -> None:
        # "A" shows both metrics and sorts first: taking it for the first entry would leave the second none.
        bodies = [
            _authored_body("A", [_NET_SALES_METRIC, _ORDERS_METRIC], [_CATEGORY]),
            _authored_body("B", [_NET_SALES_METRIC], [_CATEGORY]),
        ]
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}},
                {"id": None, "match": {"metrics": [_ORDERS_METRIC]}},
            ],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(_draft_with_charts([_widget("A", "A"), _widget("B", "B")], bodies), expected)
        assert evaluation.strict_pass, evaluation.failures

    @pytest.mark.parametrize(("placed", "passes"), [((_NET_SALES,), False), ((_NET_SALES, "N"), True)])
    def test_a_chart_named_by_id_does_not_also_answer_a_match_of_any_source(
        self, placed: tuple[str, ...], passes: bool
    ) -> None:
        existing = {**_authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY]), "title": "Net Sales"}
        part = _dashboard_part([_widget(v, v) for v in placed], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [existing]
        part["references"]["new_visualizations"] = [
            _authored_body(v, [_NET_SALES_METRIC], [_CATEGORY]) for v in placed[1:]
        ]
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": _NET_SALES, "title": _NET_SALES},
                {"id": None, "match": self._NET, "source": "any"},
            ],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.strict_pass is passes
        # The id entry keeps its chart, so the match entry is the one reported.
        match_label = f"chart {_chart_label(expected['visualizations'][1])!r}"
        assert any(f.startswith(match_label) and "of its own" in f for f in evaluation.failures) is not passes

    @pytest.mark.parametrize(("placed", "passes"), [((_NET_SALES,), False), ((_NET_SALES, "N"), True)])
    def test_nor_does_it_on_a_tab(self, placed: tuple[str, ...], passes: bool) -> None:
        existing = {**_authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY]), "title": "Net Sales"}
        part = _dashboard_part([_widget(v, v) for v in placed], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [existing]
        part["references"]["new_visualizations"] = [
            _authored_body(v, [_NET_SALES_METRIC], [_CATEGORY]) for v in placed[1:]
        ]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": _NET_SALES, "title": _NET_SALES}],
            "tabs": [{"visualizations": [_NET_SALES, {"match": self._NET, "source": "any"}]}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.strict_pass is passes, evaluation.failures
        assert any("tab 0" in f and "of its own" in f for f in evaluation.failures) is not passes

    def test_a_chart_an_earlier_turn_authored_answers_a_match_of_any_source(self) -> None:
        # The reply's references carry no body for it: only the earlier turn's does.
        body = _authored_body("N", [_NET_SALES_METRIC], [_CATEGORY])
        part = _dashboard_part([_widget("N", "N")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": self._NET, "source": "any"}],
            "min_new_visualizations": 0,
        }
        _validate_expectation(expected)
        evaluation = evaluate_dashboard_response(
            _draft_result(), part, expected, skill_activated=True, earlier_authored={"N": body}
        )
        assert evaluation.strict_pass, evaluation.failures


class TestMustNotContainReadsEveryChart:
    _GONE = {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "source": "any"}

    def _expected(self, entry: dict) -> dict:
        return {
            "type": "dashboard",
            "visualizations": [{"id": "K", "title": "K"}],
            "must_not_contain": [entry],
            "min_new_visualizations": 0,
        }

    @pytest.mark.parametrize("source", ["any", "authored"])
    def test_a_forbidden_chart_inside_a_switcher_is_found(self, source: str) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        gone = _authored_body("X", [_NET_SALES_METRIC], [_CATEGORY])
        switcher = {"columns": 6, "title": "s", "visualizations": [_widget("K", "K"), _widget("X", "X")]}
        part = _dashboard_part([switcher, _widget("K", "K")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept]
        part["references"]["new_visualizations"] = [gone]
        evaluation = _evaluate_draft(part, self._expected({**self._GONE, "source": source}))
        assert not evaluation.strict_pass
        assert any("'X'" in f and "must not be" in f for f in evaluation.failures), evaluation.failures

    def test_a_chart_whose_body_cannot_be_read_cannot_be_cleared(self) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        part = _dashboard_part([_widget("K", "K"), _widget("U", "U")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, {"id": "U", "type": "bar_chart", "title": "U"}]
        evaluation = _evaluate_draft(part, self._expected(self._GONE))
        assert any("cannot tell whether 'U'" in f for f in evaluation.failures), evaluation.failures

    def test_an_unreadable_chart_inside_a_switcher_cannot_be_cleared_either(self) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        switcher = {"columns": 6, "title": "s", "visualizations": [_widget("K", "K"), _widget("U", "U")]}
        part = _dashboard_part([switcher, _widget("K", "K")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, {"id": "U", "type": "bar_chart", "title": "U"}]
        evaluation = _evaluate_draft(part, self._expected(self._GONE))
        assert any("cannot tell whether 'U'" in f for f in evaluation.failures), evaluation.failures

    def test_an_authored_entry_does_not_read_charts_the_conversation_did_not_author(self) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        part = _dashboard_part([_widget("K", "K"), _widget("U", "U")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, {"id": "U", "type": "bar_chart", "title": "U"}]
        evaluation = _evaluate_draft(part, self._expected({**self._GONE, "source": "authored"}))
        assert evaluation.strict_pass, evaluation.failures

    @pytest.mark.parametrize(
        ("field", "cleared"),
        [
            # Net sales minus returns does not show net sales: nothing it shows is the forbidden metric.
            ({"operator": "SUBTRACT", "using": ["n", "r"]}, True),
            # Inline MAQL could compute net sales itself.
            ({"maql": "SELECT SUM({fact/net_sales})"}, False),
        ],
    )
    def test_a_headline_of_one_computed_measure(self, field: dict, cleared: bool) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        headline = {
            "id": "H",
            "type": "headline_chart",
            "title": "H",
            "query": {"fields": {"n": _NET_SALES_METRIC, "r": "metric/returns", "h": field}},
            "metrics": ["h"],
        }
        part = _dashboard_part([_widget("K", "K"), _widget("H", "H")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, headline]
        evaluation = _evaluate_draft(part, self._expected(self._GONE))
        assert evaluation.strict_pass is cleared, evaluation.failures

    def test_every_chart_read_and_none_forbidden_passes(self) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        part = _dashboard_part([_widget("K", "K")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept]
        evaluation = _evaluate_draft(part, self._expected(self._GONE))
        assert evaluation.strict_pass, evaluation.failures


class TestChartEntriesStateOnlyKnownKeys:
    @pytest.mark.parametrize(
        "entry",
        [
            {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "sorce": "any"},
            {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "source": "any", "allow_rankng": True},
            {"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour", "colums": 12},
        ],
    )
    def test_a_misspelled_visualizations_key_is_rejected(self, entry: dict) -> None:
        with pytest.raises(ValueError, match="a visualizations entry cannot state"):
            _validate_expectation({"type": "dashboard", "visualizations": [entry], "min_new_visualizations": 0})

    def test_a_misspelled_must_not_contain_key_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="a must_not_contain entry cannot state"):
            _validate_expectation(
                {
                    "type": "dashboard",
                    "visualizations": [{"id": _ACTIVITY_BY_HOUR, "title": "Activity by Hour"}],
                    "must_not_contain": [{"id": _NET_SALES, "titel": "Net Sales"}],
                    "min_new_visualizations": 0,
                }
            )


class TestExactShowsNothingElse:
    _EXACT = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY], "exact": True}

    @staticmethod
    def _body(extra: dict | None) -> dict:
        fields: dict = {"m0": _NET_SALES_METRIC, "a0": _CATEGORY}
        metrics = ["m0"]
        if extra is not None:
            fields["m1"] = extra
            metrics.append("m1")
        return {
            "id": _AUTHORED,
            "type": "bar_chart",
            "title": "Net Sales",
            "query": {"fields": fields},
            "metrics": metrics,
            "view_by": ["a0"],
        }

    @pytest.mark.parametrize(
        "extra",
        [
            {"operator": "SUBTRACT", "using": ["m0", "m0"]},
            {"using": _NET_SALES_METRIC, "compute_ratio": True},
            {"type": "previous_period", "using": "m0", "period": {"date_dataset": "date"}},
            {"type": "previous_period", "using": _NET_SALES_METRIC, "period": {"date_dataset": "date"}},
            {"maql": "SELECT 1"},
        ],
    )
    def test_a_computed_field_beside_the_named_ones_is_not_exact(self, extra: dict) -> None:
        part = _draft_with_authored(self._body(extra))
        assert not _evaluate_draft(part, _match_expected(self._EXACT)).charts_matched
        loose = {k: v for k, v in self._EXACT.items() if k != "exact"}
        assert _evaluate_draft(part, _match_expected(loose)).charts_matched

    def test_the_named_fields_alone_are_exact(self) -> None:
        part = _draft_with_authored(self._body(None))
        evaluation = _evaluate_draft(part, _match_expected(self._EXACT))
        assert evaluation.charts_matched, evaluation.failures


class TestReviewOfTheFieldReading:
    _NET_BY_CATEGORY = {"metrics": [_NET_SALES_METRIC], "dimensions": [_CATEGORY]}

    @staticmethod
    def _uri_buckets_body() -> dict:
        # Buckets that name a uri in place, beside an arithmetic measure defined in query.fields.
        return {
            "id": _AUTHORED,
            "type": "bar_chart",
            "title": "Net Sales",
            "query": {
                "fields": {
                    "d": {"operator": "SUBTRACT", "using": ["n", "r"]},
                    "n": _NET_SALES_METRIC,
                    "r": "metric/returns",
                }
            },
            "metrics": ["d", _NET_SALES_METRIC],
            "view_by": [_CATEGORY],
        }

    def test_a_bucket_that_names_a_uri_in_place_is_read(self) -> None:
        assert _chart_content(self._uri_buckets_body()) == ({_NET_SALES_METRIC}, {_CATEGORY})
        part = _draft_with_authored(self._uri_buckets_body())
        assert _evaluate_draft(part, _match_expected(self._NET_BY_CATEGORY)).charts_matched

    def test_an_inline_maql_measure_beside_a_label_cannot_be_cleared(self) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        body = {
            "id": "Q",
            "type": "bar_chart",
            "title": "Q",
            "query": {"fields": {"m": {"maql": "SELECT SUM({fact/net_sales})"}, "a": _CATEGORY}},
            "metrics": ["m"],
            "view_by": ["a"],
        }
        part = _dashboard_part([_widget("K", "K"), _widget("Q", "Q")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, body]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": "K", "title": "K"}],
            "must_not_contain": [{"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "source": "any"}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert any("cannot tell whether 'Q'" in f for f in evaluation.failures), evaluation.failures

    @pytest.mark.parametrize("titled_columns", [6, 12])
    def test_a_title_does_not_hide_the_chart_of_the_expected_width(self, titled_columns: int) -> None:
        titled = _authored_body("T", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        other = _authored_body("O", [_NET_SALES_METRIC], [_CATEGORY], title="Sales by category")
        part = _dashboard_part(
            [_widget("Net Sales", "T", columns=titled_columns), _widget("Sales by category", "O", columns=12)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[],
        )
        part["references"]["new_visualizations"] = [titled, other]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": self._NET_BY_CATEGORY, "title": "Net Sales", "columns": 12}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.charts_matched, evaluation.failures
        # The 12-column chart answers; its title is compared, so a 6-column titled one leaves a mismatch.
        assert evaluation.diagnostics["titles_matched"] is (titled_columns == 12)

    def test_a_right_title_on_a_chart_of_the_wrong_width_is_not_a_title_mismatch(self) -> None:
        titled = _authored_body("T", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        part = _dashboard_part([_widget("Net Sales", "T", columns=6)], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["new_visualizations"] = [titled]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": self._NET_BY_CATEGORY, "title": "Net Sales", "columns": 12}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert not evaluation.charts_matched
        assert evaluation.diagnostics["titles_matched"] is True
        assert not any("is titled" in f for f in evaluation.failures), evaluation.failures

    def test_a_title_does_not_take_the_chart_another_entry_needs(self) -> None:
        # A has the expected title and shows sales and orders; B shows sales only. Sales takes B, orders A.
        both = _authored_body("A", [_NET_SALES_METRIC, _ORDERS_METRIC], [_CATEGORY], title="Net Sales")
        sales = _authored_body("B", [_NET_SALES_METRIC], [_CATEGORY], title="Sales")
        part = _dashboard_part(
            [_widget("Net Sales", "A"), _widget("Sales", "B")], date_filter=_ALL_TIME_FILTER, visualizations=[]
        )
        part["references"]["new_visualizations"] = [both, sales]
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "title": "Net Sales"},
                {"id": None, "match": {"metrics": [_ORDERS_METRIC]}},
            ],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.charts_matched, evaluation.failures
        # Sales is given B, which is not titled "Net Sales": the title is compared on the chart it is given.
        assert evaluation.diagnostics["titles_matched"] is False

    @pytest.mark.parametrize("same_object", [True, False])
    def test_two_entries_with_one_title_do_not_both_take_its_chart(self, same_object: bool) -> None:
        titled = _authored_body("A", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        other = _authored_body("B", [_NET_SALES_METRIC], [_CATEGORY], title="Other")
        part = _dashboard_part(
            [_widget("Net Sales", "A"), _widget("Other", "B")], date_filter=_ALL_TIME_FILTER, visualizations=[]
        )
        part["references"]["new_visualizations"] = [titled, other]
        entry = {"id": None, "match": self._NET_BY_CATEGORY, "title": "Net Sales"}
        visualizations = [entry, entry if same_object else dict(entry)]
        expected = {"type": "dashboard", "visualizations": visualizations, "min_new_visualizations": 0}
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.charts_matched, evaluation.failures
        assert evaluation.diagnostics["titles_matched"] is False
        mismatches = _check_visualizations(
            [_widget("Net Sales", "A"), _widget("Other", "B")],
            _Charts(authored={"A": titled, "B": other}, bodies={"A": titled, "B": other}),
            visualizations,
        )[1]
        assert mismatches == [
            f"authored chart {_authored_label(entry)} titled 'Net Sales' is only the chart another expected chart "
            "takes; the one left to it is titled 'Other'"
        ]

    def test_a_title_is_compared_beside_an_existing_chart_an_id_entry_names(self) -> None:
        # E goes to the id entry, so the category entry needs A, the only chart titled "Net Sales".
        titled = _authored_body("A", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        other = _authored_body("B", [_NET_SALES_METRIC], ["label/customers.region"], title="Other")
        existing = _authored_body("E", [_NET_SALES_METRIC], [_CATEGORY], title="Existing")
        widgets = [_widget("Existing", "E"), _widget("Net Sales", "A"), _widget("Other", "B")]
        entry = {"id": None, "match": {"metrics": [_NET_SALES_METRIC]}, "source": "any", "title": "Net Sales"}
        expected = [
            {"id": "E", "title": "Existing"},
            entry,
            {"id": None, "match": self._NET_BY_CATEGORY, "source": "any"},
        ]
        charts = _Charts(authored={"A": titled, "B": other}, bodies={"A": titled, "B": other, "E": existing})
        failures, mismatches = _check_visualizations(widgets, charts, expected)
        assert failures == []
        assert mismatches == [
            f"chart {_authored_label(entry)} titled 'Net Sales' is only the chart another expected chart takes; "
            "the one left to it is titled 'Other'"
        ]

    def test_a_title_on_a_widget_of_the_wrong_type_is_not_the_one_the_entry_keeps(self) -> None:
        # A carries the title but is a pie; B is the bar chart the entry asks for, titled otherwise.
        pie = _authored_body("A", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        pie["type"] = "pie_chart"
        bar = _authored_body("B", [_NET_SALES_METRIC], [_CATEGORY], title="Other")
        bar["type"] = "bar_chart"
        part = _dashboard_part(
            [_widget("Net Sales", "A"), _widget("Other", "B")], date_filter=_ALL_TIME_FILTER, visualizations=[]
        )
        part["references"]["new_visualizations"] = [pie, bar]
        expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": None, "match": self._NET_BY_CATEGORY, "title": "Net Sales", "chart_type": "bar_chart"}
            ],
            "min_new_visualizations": 0,
        }
        assert _evaluate_draft(part, expected).diagnostics["titles_matched"] is False

    @pytest.mark.parametrize("titled_first", [True, False])
    def test_a_title_held_by_one_of_two_charts_is_matched_whatever_the_entry_order(self, titled_first: bool) -> None:
        titled = _authored_body("A", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        other = _authored_body("B", [_NET_SALES_METRIC], [_CATEGORY], title="Other")
        part = _dashboard_part(
            [_widget("Net Sales", "A"), _widget("Other", "B")], date_filter=_ALL_TIME_FILTER, visualizations=[]
        )
        part["references"]["new_visualizations"] = [titled, other]
        entries = [
            {"id": None, "match": self._NET_BY_CATEGORY, "title": "Net Sales"},
            {"id": None, "match": self._NET_BY_CATEGORY},
        ]
        expected = {
            "type": "dashboard",
            "visualizations": entries if titled_first else entries[::-1],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.charts_matched, evaluation.failures
        assert evaluation.diagnostics["titles_matched"] is True

    def test_the_title_is_read_off_the_widget_of_the_expected_width(self) -> None:
        # One chart placed twice: titled right at half width, titled wrong at full width.
        body = _authored_body("A", [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        part = _dashboard_part(
            [_widget("Net Sales", "A", columns=6), _widget("Wrong", "A", columns=12)],
            date_filter=_ALL_TIME_FILTER,
            visualizations=[],
        )
        part["references"]["new_visualizations"] = [body]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": self._NET_BY_CATEGORY, "title": "Net Sales", "columns": 12}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.diagnostics["titles_matched"] is False

    def test_a_title_mismatch_of_an_existing_chart_does_not_call_it_authored(self) -> None:
        body = _authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        part = _dashboard_part([_widget("Net Sales", _NET_SALES)], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [body]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": self._NET_BY_CATEGORY, "source": "any", "title": "Sales"}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.diagnostics["titles_matched"] is False
        mismatches = _check_visualizations(
            [_widget("Net Sales", _NET_SALES)],
            _Charts(authored={}, bodies={_NET_SALES: body}),
            expected["visualizations"],
        )[1]
        assert mismatches and mismatches[0].startswith("chart matching"), mismatches

    @staticmethod
    def _maql_chart(dimension: str) -> dict:
        return {
            "id": "Q",
            "type": "bar_chart",
            "title": "Q",
            "query": {"fields": {"m": {"maql": "SELECT COUNT({label/orders.id})"}, "a": dimension}},
            "metrics": ["m"],
            "view_by": ["a"],
        }

    @pytest.mark.parametrize(
        ("bucket", "wanted", "unclear"),
        [
            # A MAQL headline shows no dimension: it cannot be net sales by category, but it can be net sales.
            ("metrics", [_CATEGORY], False),
            ("metrics", [], True),
            ("size_by", [_CATEGORY], False),
        ],
    )
    def test_a_chart_of_inline_maql_measures_alone(self, bucket: str, wanted: list, unclear: bool) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        maql = {
            "id": "Q",
            "type": "headline",
            "title": "Q",
            "query": {"fields": {"m": {"maql": "SELECT 1"}}},
            bucket: ["m"],
        }
        part = _dashboard_part([_widget("K", "K"), _widget("Q", "Q")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, maql]
        match = {"metrics": [_NET_SALES_METRIC], **({"dimensions": wanted} if wanted else {})}
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": "K", "title": "K"}],
            "must_not_contain": [{"id": None, "match": match, "source": "any"}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.strict_pass is not unclear, evaluation.failures

    @pytest.mark.parametrize(
        ("dimension", "unclear"),
        [
            # Net sales by category could be this chart: its MAQL measure could be net sales.
            (_CATEGORY, True),
            # It shows region, not category, so it cannot be net sales by category whatever MAQL computes.
            ("label/customers.region", False),
        ],
    )
    def test_an_inline_maql_chart_is_unclear_only_when_its_readable_part_fits_the_entry(
        self, dimension: str, unclear: bool
    ) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        part = _dashboard_part([_widget("K", "K"), _widget("Q", "Q")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, self._maql_chart(dimension)]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": "K", "title": "K"}],
            "must_not_contain": [{"id": None, "match": self._NET_BY_CATEGORY, "source": "any"}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert evaluation.strict_pass is not unclear, evaluation.failures
        assert any("inline MAQL" in f for f in evaluation.failures) is unclear

    @pytest.mark.parametrize(("state", "taken"), [(["Electronics"], False), ({}, True)])
    def test_a_selection_that_is_not_a_mapping_does_not_crash_and_is_not_taken(
        self, state: object, taken: bool
    ) -> None:
        body = _authored_body(_NET_SALES, [_NET_SALES_METRIC], [_CATEGORY], title="Net Sales")
        body["query"]["filter_by"] = {"f0": {"type": "attribute_filter", "using": _CATEGORY, "state": state}}
        part = _dashboard_part([_widget("Net Sales", _NET_SALES)], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [body]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": None, "match": self._NET_BY_CATEGORY, "source": "any"}],
            "min_new_visualizations": 0,
        }
        assert _evaluate_draft(part, expected).charts_matched is taken

    @pytest.mark.parametrize(
        "body",
        [
            # A bucket alias query.fields does not define could be the category itself.
            {"query": {"fields": {"m": _NET_SALES_METRIC}}, "metrics": ["m"], "view_by": ["cat"]},
            # An inline MAQL field shown as a dimension.
            {
                "query": {"fields": {"m": _NET_SALES_METRIC, "d": {"maql": "SELECT 1"}}},
                "metrics": ["m"],
                "view_by": ["d"],
            },
            # A MAQL measure beside a field that names no uri: nothing named is read, so nothing rules it out.
            {
                "query": {"fields": {"m": {"maql": "SELECT 1"}, "a": "category"}},
                "metrics": ["m"],
                "view_by": ["a"],
            },
            # Fields that are not a mapping cannot be read at all.
            {"query": {"fields": [_NET_SALES_METRIC]}, "metrics": ["m"]},
            # No body at all.
            None,
        ],
    )
    def test_a_chart_whose_dimensions_cannot_be_read_is_not_cleared(self, body: dict | None) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        part = _dashboard_part([_widget("K", "K"), _widget("Q", "Q")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept] + (
            [{"id": "Q", "type": "bar_chart", "title": "Q", **body}] if body else []
        )
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": "K", "title": "K"}],
            "must_not_contain": [{"id": None, "match": self._NET_BY_CATEGORY, "source": "any"}],
            "min_new_visualizations": 0,
        }
        evaluation = _evaluate_draft(part, expected)
        assert not evaluation.strict_pass
        assert any("cannot tell whether 'Q'" in f for f in evaluation.failures), evaluation.failures

    @pytest.mark.parametrize(
        "dimension",
        [
            # The chart's attribute spelling of a granularity answers the entry's label spelling.
            "label/date.month",
            # Either alternative of one requirement answers it.
            ["label/customers.region", "label/date.month"],
        ],
    )
    def test_an_inline_maql_chart_by_month_is_unclear_for_an_entry_by_month(self, dimension: object) -> None:
        kept = _authored_body("K", [_ORDERS_METRIC], [])
        part = _dashboard_part([_widget("K", "K"), _widget("Q", "Q")], date_filter=_ALL_TIME_FILTER, visualizations=[])
        part["references"]["visualizations"] = [kept, self._maql_chart("attribute/date.month")]
        expected = {
            "type": "dashboard",
            "visualizations": [{"id": "K", "title": "K"}],
            "must_not_contain": [
                {
                    "id": None,
                    "match": {"metrics": [_NET_SALES_METRIC], "dimensions": [dimension]},
                    "source": "any",
                }
            ],
            "min_new_visualizations": 0,
        }
        assert not _evaluate_draft(part, expected).strict_pass

    @pytest.mark.parametrize(
        "requirement",
        ["metric/", "/net_sales", "metric/ ", "metric//x", " metric/x", "metric/x/", ["metric/net_sales", "metric/"]],
    )
    def test_a_uri_without_both_parts_is_rejected(self, requirement: object) -> None:
        with pytest.raises(ValueError):
            _validate_expectation(
                {
                    "type": "dashboard",
                    "visualizations": [{"id": None, "match": {"metrics": [requirement]}}],
                    "min_new_visualizations": 0,
                }
            )

    def test_a_counted_date_read_off_the_fields_is_spelled_as_the_requirement(self) -> None:
        body = {
            "id": "D",
            "type": "bar_chart",
            "title": "D",
            "query": {
                "fields": {
                    "c": {"using": "attribute/date.month", "aggregation": "COUNT"},
                    "d": {"operator": "SUBTRACT", "using": ["c", "c"]},
                }
            },
            "metrics": ["c", "d"],
        }
        content = _chart_content(body)
        assert content is not None
        assert content[0] == {canonical_date_uri("label/date.month")}

    @pytest.mark.parametrize(
        ("body", "opaque"),
        [
            (None, False),
            ({"query": "q"}, False),
            # A bucket that names an alias no field defines cannot be read either.
            ({"query": {"fields": "f"}, "metrics": ["m"]}, True),
        ],
    )
    def test_a_malformed_body_is_read_as_nothing(self, body: dict | None, opaque: bool) -> None:
        assert _chart_content(body) is None
        assert not _shows_only_plain_fields(body)
        assert _shows_opaque_field(body) is opaque

    def test_a_filter_that_is_not_a_mapping_narrows_nothing(self) -> None:
        assert not _filter_narrows("label/x")


class TestNewChartFilters:
    """``new_chart_filters`` reads the filters of the charts the response created and the dashboard places."""

    _BRAND = {
        "id": "nike_net_sales_by_month",
        "type": "line_chart",
        "title": "Nike Net Sales by Month",
        "query": {
            "fields": {"m_net_sales": {"using": "metric/net_sales"}, "d_month": {"using": "label/date.month"}},
            "filter_by": {
                "brand_filter": {
                    "type": "attribute_filter",
                    "using": "label/product_brand",
                    "state": {"include": ["Nike"]},
                }
            },
        },
        "metrics": ["m_net_sales"],
        "view_by": ["d_month"],
    }
    _CATEGORY = {
        **_BRAND,
        "query": {
            **_BRAND["query"],
            "filter_by": {
                "category": {
                    "type": "attribute_filter",
                    "using": "label/product_category",
                    "state": {"include": ["Nike"]},
                }
            },
        },
    }
    _SPEC = {"must_use": ["label/product_brand"], "must_not_use": ["label/product_category"]}

    def _draft(self, body: dict, *, placed: bool = True) -> dict:
        widgets = [_widget("Total Customers", _TOTAL_CUSTOMERS), _widget("Active Customers", _ACTIVE_CUSTOMERS)]
        if placed:
            widgets.append(_widget(body["title"], body["id"]))
        part = _dashboard_part(
            widgets, date_filter=_THIS_YEAR_FILTER, visualizations=[_TOTAL_CUSTOMERS, _ACTIVE_CUSTOMERS]
        )
        part["references"]["new_visualizations"] = [body]
        return part

    def _score(self, part: dict, **expected: object) -> object:
        return evaluate_dashboard_response(
            _draft_result(new_visualization_count=1), part, {**_DC05_EXPECTED, **expected}, skill_activated=True
        )

    def test_a_created_chart_on_the_brand_passes(self) -> None:
        ev = self._score(self._draft(self._BRAND), new_chart_filters=self._SPEC)
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is True
        assert ev.failures == []

    def test_a_brand_filtered_as_a_category_fails(self) -> None:
        ev = self._score(self._draft(self._CATEGORY), new_chart_filters=self._SPEC)
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is False
        assert "chart 'nike_net_sales_by_month' filters on ['product_category'], which the item forbids" in ev.failures

    def test_a_created_chart_left_off_the_dashboard_is_not_checked(self) -> None:
        ev = self._score(self._draft(self._CATEGORY, placed=False), new_chart_filters=self._SPEC)
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is False
        assert ev.failures == ["the draft places no chart the response created, so its filters cannot be checked"]

    def test_the_check_is_published_only_when_stated(self) -> None:
        assert "dashboard_new_chart_filters_correct" not in self._score(self._draft(self._CATEGORY)).strict_checks

    def test_an_edit_reads_the_charts_its_patch_created(self) -> None:
        base = _edit_base_part()
        patch = _patch_part(
            [{"op": "add", "path": "/sections/0/widgets/-", "value": _widget("Nike", self._CATEGORY["id"])}],
            visualizations=[_ORDER_STATUS],
        )
        patch["patch"]["references"]["new_visualizations"] = [self._CATEGORY]
        expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": _OVERVIEW_DASHBOARD,
            "visualizations": [{"id": _ORDER_STATUS, "title": "Order status"}],
            "min_new_visualizations": 1,
            "new_chart_filters": self._SPEC,
        }
        ev = evaluate_dashboard_response(_patch_result(1), base, expected, True, patch_part=patch)
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is False
        patch["patch"]["references"]["new_visualizations"] = [self._BRAND]
        ev = evaluate_dashboard_response(_patch_result(1), base, expected, True, patch_part=patch)
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is True

    def test_a_malformed_spec_is_rejected_before_any_request(self) -> None:
        with pytest.raises(ValueError, match="new_chart_filters"):
            _validate_expectation({**_DC05_EXPECTED, "new_chart_filters": {"must_use": ["product_brand"]}})

    @pytest.mark.parametrize("ceiling", [0, "0"], ids=["number", "string"])
    def test_a_spec_on_an_item_that_creates_no_chart_is_rejected(self, ceiling: object) -> None:
        with pytest.raises(ValueError, match="max_new_visualizations allows none"):
            _validate_expectation(
                {**_DC05_EXPECTED, "max_new_visualizations": ceiling, "new_chart_filters": self._SPEC}
            )
        refusal = {"type": "dashboard", "expects_dashboard": False, "answer_must_include": ["read-only"]}
        with pytest.raises(ValueError, match="no created chart"):
            _validate_expectation({**refusal, "new_chart_filters": self._SPEC})

    def test_a_chart_an_earlier_turn_created_is_checked_where_the_draft_places_it(self) -> None:
        """gen-ai leaves an earlier turn's chart out of this part's references; the run passes it in."""
        part = self._draft(self._CATEGORY)
        part["references"]["new_visualizations"] = []
        ev = evaluate_dashboard_response(
            _draft_result(new_visualization_count=1),
            part,
            {**_DC05_EXPECTED, "new_chart_filters": self._SPEC},
            skill_activated=True,
            earlier_authored={self._CATEGORY["id"]: self._CATEGORY},
        )
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is False
        assert "chart 'nike_net_sales_by_month' filters on ['product_category'], which the item forbids" in ev.failures
        part = self._draft(self._BRAND)
        part["references"]["new_visualizations"] = []
        ev = evaluate_dashboard_response(
            _draft_result(new_visualization_count=1),
            part,
            {**_DC05_EXPECTED, "new_chart_filters": self._SPEC},
            skill_activated=True,
            earlier_authored={self._BRAND["id"]: self._BRAND},
        )
        assert ev.strict_checks["dashboard_new_chart_filters_correct"] is True
