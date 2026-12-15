# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import json
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic._conversation_context import (
    CONFIRMATION_REPLY,
    ClarificationJudge,
    ClarificationVerdict,
)
from gooddata_eval.core.agentic.conversation import (
    ConversationFixture,
    ConversationResult,
    OpenDashboard,
    TurnDefinition,
    _asks,
    _check_output_present,
    _dashboard_output,
    _DashboardOutput,
    _opened_dashboard,
    _resolve_refs,
    _widgets_in,
    open_dashboard_context,
    run_agentic_conversation,
)
from gooddata_eval.core.chat.failed_attempts import FailedAttemptCalls
from gooddata_eval.core.models import ChatResult, ToolCallEvent
from pydantic import ValidationError

# Ids and titles from the eval layout; shapes trimmed from a chat with the dashboard draft open in gdc-ui.
_NET_SALES = "60dd3592-1322-4260-aaad-bd51cdcb1343"
_ACTIVITY = "f1027458-1123-4f4d-af20-0e21b1d5e009"
_ORDERS_BY_COUNTRY = "orders_by_customer_country_6a4047da"
_DRAFT_ID = "net_sales_and_activity_overview_2eb38a8a"

_CREATE_EXPECTED = {
    "type": "dashboard",
    "visualizations": [
        {"id": _NET_SALES, "title": "Net Sales Over Time"},
        {"id": _ACTIVITY, "title": "Activity by Hour"},
    ],
    "min_new_visualizations": 0,
}
_ADD_EXPECTED = {
    "type": "dashboardPatch",
    "saved_dashboard_id": "$ref:t1.dashboard_id",
    "visualizations": [
        {"id": _NET_SALES, "title": "Net Sales Over Time"},
        {"id": _ACTIVITY, "title": "Activity by Hour"},
        {"id": _ORDERS_BY_COUNTRY, "title": "Orders by Customer Country"},
    ],
    "min_new_visualizations": 0,
}
_RESIZE_EXPECTED = {
    "type": "dashboardPatch",
    "saved_dashboard_id": "$ref:t2.dashboard_id",
    "visualizations": [
        {"id": _NET_SALES, "title": "Net Sales Over Time", "columns": 12},
        {"id": _ORDERS_BY_COUNTRY, "title": "Orders by Customer Country"},
    ],
    "min_new_visualizations": 0,
}


def _widget(widget_id: str | None, title: str, visualization: str, columns: int = 6) -> dict:
    widget = {"visualization": visualization, "title": title, "columns": columns, "rows": 22}
    if widget_id is not None:
        widget["id"] = widget_id
    return widget


def _draft_document(*widgets: dict, dashboard_id: str = _DRAFT_ID) -> dict:
    return {
        "type": "dashboard",
        "id": dashboard_id,
        "version": "3",
        "title": "Net Sales and Activity Overview",
        "tabs": [
            {"id": "overview", "title": "Overview", "sections": [{"title": "Performance", "widgets": list(widgets)}]}
        ],
    }


def _two_chart_draft() -> dict:
    return _draft_document(
        _widget("w-net", "Net Sales Over Time", _NET_SALES), _widget("w-act", "Activity by Hour", _ACTIVITY)
    )


def _references(*ids: str) -> dict:
    return {"visualizations": [{"id": i, "type": "bar_chart", "title": i} for i in ids], "new_visualizations": []}


def _tool_call(name: str, result: dict) -> dict:
    return {"functionName": name, "functionArguments": "{}", "result": json.dumps(result)}


def _skills_call(skill: str) -> dict:
    return {
        "functionName": "set_skills",
        "functionArguments": json.dumps({"skill_names": [skill]}),
        "result": json.dumps({"skills_to_activate": [skill]}),
    }


def _reply(tool_calls: list[dict], parts: list[dict], text: str = "Done.") -> ChatResult:
    return ChatResult.model_validate(
        {"textResponse": text, "toolCallEvents": tool_calls, "unhandledParts": parts, "streamEnded": True}
    )


def _draft_reply(document: dict) -> ChatResult:
    return _reply(
        [
            _skills_call("dashboard_builder"),
            _tool_call("draft_dashboard", {"status": "success", "ref": "dash_1", "new_visualization_count": 0}),
        ],
        [
            {
                "type": "dashboard",
                "dashboard": document,
                "saved_dashboard_id": None,
                "references": _references(_NET_SALES, _ACTIVITY),
            }
        ],
    )


def _patch_reply(base: dict, operations: list[dict], *, dashboard_id: str = _DRAFT_ID) -> ChatResult:
    return _reply(
        [
            _skills_call("dashboard_editor"),
            _tool_call(
                "patch_dashboard",
                {
                    "status": "success",
                    "ref": "patch_1",
                    "new_visualization_count": 0,
                    "operation_count": len(operations),
                },
            ),
        ],
        [
            {
                "type": "dashboard",
                "dashboard": base,
                "saved_dashboard_id": dashboard_id,
                "references": _references(_NET_SALES, _ACTIVITY),
            },
            {
                "type": "dashboardPatch",
                "patch": {
                    "dashboard_id": dashboard_id,
                    "operations": operations,
                    "references": _references(_ORDERS_BY_COUNTRY),
                },
            },
        ],
    )


_PREVIEWED_COUNTRY = {
    "id": _ORDERS_BY_COUNTRY,
    "title": "Orders by Customer Country",
    "type": "bar_chart",
    "query": {"fields": {"m": "metric/of_orders", "a": "label/customer_country"}},
    "metrics": ["m"],
    "view_by": ["a"],
}
_ADD_COUNTRY_OPS = [
    {"op": "test", "path": "/tabs/0/sections/0/widgets/1/visualization", "value": _ACTIVITY},
    {
        "op": "add",
        "path": "/tabs/0/sections/0/widgets/2",
        "value": _widget(None, "Orders by Customer Country", _ORDERS_BY_COUNTRY),
    },
]
_RESIZE_NET_SALES_OPS = [
    {"op": "test", "path": "/tabs/0/sections/0/widgets/0/visualization", "value": _NET_SALES},
    {"op": "replace", "path": "/tabs/0/sections/0/widgets/0/columns", "value": 12},
]


def _turn(turn_id: str, expected: dict, **kw: Any) -> TurnDefinition:
    skill = "dashboard_editor" if expected["type"] == "dashboardPatch" else "dashboard_builder"
    return TurnDefinition(
        turn_id=turn_id,
        message=kw.pop("message", f"turn {turn_id}"),
        expected_skill=skill,
        expected_output_type="dashboard",
        expected_output=expected,
        **kw,
    )


class TestDashboardTurnDefinition:
    def test_needs_an_expected_output(self) -> None:
        with pytest.raises(ValidationError, match="needs its expected_output"):
            TurnDefinition(
                turn_id="t1", message="m", expected_skill="dashboard_builder", expected_output_type="dashboard"
            )

    def test_takes_no_alternatives(self) -> None:
        with pytest.raises(ValidationError, match="no alternatives"):
            _turn("t1", _CREATE_EXPECTED, expected_output_alternatives=[_CREATE_EXPECTED])

    def test_a_refusal_is_graded_as_text(self) -> None:
        with pytest.raises(ValidationError, match="expected_output_type text"):
            _turn("t1", {"type": "dashboard", "expects_dashboard": False, "answer_must_include": ["cannot"]})

    def test_clarification_reply_belongs_to_set_answers(self) -> None:
        with pytest.raises(ValidationError, match="set_answers"):
            _turn("t1", {**_ADD_EXPECTED, "clarification_reply": "the first one"})

    def test_the_dashboard_expectation_is_validated(self) -> None:
        with pytest.raises(ValidationError, match="no check reads"):
            _turn("t1", {**_CREATE_EXPECTED, "visualisations": []})

    def test_an_edit_reads_its_dashboard_id_from_an_earlier_turn(self) -> None:
        assert _turn("t2", _ADD_EXPECTED).expected_output == _ADD_EXPECTED

    def test_relaying_and_a_user_context_are_exclusive(self) -> None:
        with pytest.raises(ValidationError, match="relays_open_dashboard and user_context"):
            _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True, user_context={"view": {}})

    def test_a_relay_needs_an_earlier_dashboard_turn(self) -> None:
        with pytest.raises(ValidationError, match="no earlier turn"):
            ConversationFixture(
                id="c",
                expected_skills=["dashboard_editor"],
                turns=[_turn("t1", _ADD_EXPECTED, relays_open_dashboard=True)],
            )

    def test_a_relay_after_a_dashboard_turn_is_accepted(self) -> None:
        fixture = ConversationFixture(
            id="c",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[_turn("t1", _CREATE_EXPECTED), _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True)],
        )
        assert fixture.turns[1].relays_open_dashboard


class TestOpenedDashboard:
    def test_a_draft_opens_its_own_document(self) -> None:
        output = _dashboard_output(_CREATE_EXPECTED, _draft_reply(_two_chart_draft()))
        assert output is not None
        opened = _opened_dashboard(_CREATE_EXPECTED, output)
        assert opened is not None
        assert opened.dashboard_id == _DRAFT_ID
        assert [w["visualization"] for w in opened.document["tabs"][0]["sections"][0]["widgets"]] == [
            _NET_SALES,
            _ACTIVITY,
        ]

    def test_an_edit_opens_the_patched_dashboard_and_gives_the_added_widget_an_id(self) -> None:
        base = _two_chart_draft()
        output = _dashboard_output(_ADD_EXPECTED, _patch_reply(base, _ADD_COUNTRY_OPS))
        assert output is not None
        opened = _opened_dashboard(_ADD_EXPECTED, output)
        assert opened is not None
        widgets = opened.document["tabs"][0]["sections"][0]["widgets"]
        assert [w["visualization"] for w in widgets] == [_NET_SALES, _ACTIVITY, _ORDERS_BY_COUNTRY]
        assert [w["id"] for w in widgets[:2]] == ["w-net", "w-act"]
        assert widgets[2]["id"]
        # The part's own document is not touched: the open dashboard is a copy.
        assert "id" not in _ADD_COUNTRY_OPS[1]["value"]

    def test_the_patch_names_the_dashboard_and_the_document_carries_that_id(self) -> None:
        base = {**_two_chart_draft(), "id": ""}
        output = _dashboard_output(_ADD_EXPECTED, _patch_reply(base, _ADD_COUNTRY_OPS))
        assert output is not None
        opened = _opened_dashboard(_ADD_EXPECTED, output)
        assert opened is not None
        assert opened.dashboard_id == _DRAFT_ID
        assert opened.document["id"] == _DRAFT_ID

    def test_a_patch_that_does_not_apply_opens_nothing(self) -> None:
        bad = [{"op": "test", "path": "/tabs/0/sections/0/widgets/0/visualization", "value": "other"}]
        output = _dashboard_output(_ADD_EXPECTED, _patch_reply(_two_chart_draft(), bad))
        assert output is not None
        assert _opened_dashboard(_ADD_EXPECTED, output) is None

    def test_a_draft_without_an_id_opens_nothing(self) -> None:
        output = _dashboard_output(_CREATE_EXPECTED, _draft_reply({**_two_chart_draft(), "id": ""}))
        assert output is not None
        assert _opened_dashboard(_CREATE_EXPECTED, output) is None


class TestOpenDashboardContext:
    def test_shaped_as_the_ui_sends_an_open_draft(self) -> None:
        context = open_dashboard_context(OpenDashboard(_DRAFT_ID, _two_chart_draft()))
        view = context["view"]["dashboard"]
        assert view["id"] == _DRAFT_ID
        assert view["title"] == "Net Sales and Activity Overview"
        assert view["activeTabId"] == "overview"
        assert view["widgets"] == [
            {
                "title": "Net Sales Over Time",
                "widgetId": "w-net",
                "widgetType": "insight",
                "visualizationId": _NET_SALES,
                "activeVisualizationId": _NET_SALES,
            },
            {
                "title": "Activity by Hour",
                "widgetId": "w-act",
                "widgetType": "insight",
                "visualizationId": _ACTIVITY,
                "activeVisualizationId": _ACTIVITY,
            },
        ]
        assert view["definition"] == _two_chart_draft()
        assert "resultId" not in json.dumps(context)

    def test_lists_the_charts_inside_containers_and_skips_other_widgets(self) -> None:
        document = _draft_document(
            {"id": "note", "content": "Read me"},
            {
                "id": "box",
                "container": "box",
                "sections": [{"widgets": [_widget("w-in", "Activity by Hour", _ACTIVITY)]}],
            },
        )
        view = open_dashboard_context(OpenDashboard(_DRAFT_ID, document))["view"]["dashboard"]
        assert [w["widgetId"] for w in view["widgets"]] == ["w-in"]

    def test_a_dashboard_with_root_sections_has_no_active_tab(self) -> None:
        document = {"id": _DRAFT_ID, "title": "T", "sections": [{"widgets": [_widget("w", "A", _ACTIVITY)]}]}
        view = open_dashboard_context(OpenDashboard(_DRAFT_ID, document))["view"]["dashboard"]
        assert "activeTabId" not in view
        assert [w["widgetId"] for w in view["widgets"]] == ["w"]

    def test_the_context_is_a_copy(self) -> None:
        opened = OpenDashboard(_DRAFT_ID, _two_chart_draft())
        open_dashboard_context(opened)["view"]["dashboard"]["definition"]["title"] = "changed"
        assert opened.document["title"] == "Net Sales and Activity Overview"


class TestDashboardTurnGrading:
    def test_present_only_with_a_successful_producing_call(self) -> None:
        turn = _turn("t1", _CREATE_EXPECTED)
        assert _check_output_present(turn, _draft_reply(_two_chart_draft()))
        failed = _reply([_tool_call("draft_dashboard", {"status": "error"})], [])
        assert not _check_output_present(turn, failed)
        # The edit tool does not deliver a creation turn.
        assert not _check_output_present(turn, _patch_reply(_two_chart_draft(), _ADD_COUNTRY_OPS))

    def test_a_matching_draft_passes(self) -> None:
        fixture = ConversationFixture(
            id="d", expected_skills=["dashboard_builder"], turns=[_turn("t1", _CREATE_EXPECTED)]
        )
        _, result = _run(fixture, [_draft_reply(_two_chart_draft())])
        turn = result.turn_results[0]
        assert (turn.output_correct, turn.mismatches) == (True, [])

    def test_a_missing_chart_fails_with_the_dashboard_skills_reason(self) -> None:
        fixture = ConversationFixture(
            id="d", expected_skills=["dashboard_builder"], turns=[_turn("t1", _CREATE_EXPECTED)]
        )
        reply = _draft_reply(_draft_document(_widget("w-net", "Net Sales Over Time", _NET_SALES)))
        _, result = _run(fixture, [reply])
        turn = result.turn_results[0]
        assert turn.output_correct is False
        assert any(_ACTIVITY in r for r in turn.mismatches)

    @pytest.mark.parametrize(("dashboard_id", "passes"), [(_DRAFT_ID, True), ("other", False)])
    def test_an_edit_is_graded_on_the_patched_dashboard(self, dashboard_id: str, passes: bool) -> None:
        # The same patch addressed to another dashboard is a change nobody looked at.
        expected = {**_ADD_EXPECTED, "saved_dashboard_id": _DRAFT_ID}
        fixture = ConversationFixture(id="e", expected_skills=["dashboard_editor"], turns=[_turn("t1", expected)])
        _, result = _run(fixture, [_patch_reply(_two_chart_draft(), _ADD_COUNTRY_OPS, dashboard_id=dashboard_id)])
        turn = result.turn_results[0]
        assert turn.output_correct is passes, turn.mismatches
        assert passes or any("'other'" in r for r in turn.mismatches)


class _NoLostContextJudge:
    """Grades every question as one the conversation could not have answered; never calls a model."""

    model_name = "fake-judge"

    def judge(self, _history: str, _latest: str, _question: str) -> ClarificationVerdict:
        return ClarificationVerdict(lost_context=False, reasoning="fake")


def _run(fixture: ConversationFixture, replies: list[ChatResult], **kw: Any) -> tuple[MagicMock, ConversationResult]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = replies
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
            mode="context",
            clarification_judge=cast(ClarificationJudge, _NoLostContextJudge()),
            **kw,
        )
    return client, result


def _three_turn_fixture() -> ConversationFixture:
    return ConversationFixture(
        id="dashboard-multiturn",
        expected_skills=["dashboard_builder", "dashboard_editor"],
        turns=[
            _turn("t1", _CREATE_EXPECTED, expects_clarification=False),
            _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True, depends_on=["t1"]),
            _turn("t3", _RESIZE_EXPECTED, relays_open_dashboard=True, depends_on=["t2"]),
        ],
    )


def _sent_contexts(client: MagicMock) -> list[dict | None]:
    return [c.kwargs.get("user_context") for c in client.send_message.call_args_list]


class TestDashboardConversation:
    def test_each_edit_is_sent_the_dashboard_the_previous_turn_left_open(self) -> None:
        draft = _two_chart_draft()
        after_add = _draft_document(
            _widget("w-net", "Net Sales Over Time", _NET_SALES),
            _widget("w-act", "Activity by Hour", _ACTIVITY),
            _widget("w-new", "Orders by Customer Country", _ORDERS_BY_COUNTRY),
        )
        client, result = _run(
            _three_turn_fixture(),
            [
                _draft_reply(draft),
                _patch_reply(draft, _ADD_COUNTRY_OPS),
                _patch_reply(after_add, _RESIZE_NET_SALES_OPS),
            ],
        )
        first, second, third = _sent_contexts(client)
        assert first is None
        assert second is not None
        assert second["view"]["dashboard"]["id"] == _DRAFT_ID
        assert [w["visualizationId"] for w in second["view"]["dashboard"]["widgets"]] == [_NET_SALES, _ACTIVITY]
        assert third is not None
        relayed = third["view"]["dashboard"]
        assert [w["visualizationId"] for w in relayed["widgets"]] == [_NET_SALES, _ACTIVITY, _ORDERS_BY_COUNTRY]
        # The widget the patch added got an id, and the definition carries that same id.
        added_id = relayed["widgets"][2]["widgetId"]
        assert added_id
        assert relayed["definition"]["tabs"][0]["sections"][0]["widgets"][2]["id"] == added_id
        assert [tr.output_correct for tr in result.turn_results] == [True, True, True], [
            tr.mismatches for tr in result.turn_results
        ]
        assert result.context_success

    def test_a_turn_that_loses_the_previous_change_fails(self) -> None:
        draft = _two_chart_draft()
        client, result = _run(
            _three_turn_fixture(),
            [
                _draft_reply(draft),
                _patch_reply(draft, _ADD_COUNTRY_OPS),
                # Resized on the draft the conversation started from: the added chart is gone.
                _patch_reply(draft, _RESIZE_NET_SALES_OPS),
            ],
        )
        assert [tr.output_correct for tr in result.turn_results] == [True, True, False]
        assert any(_ORDERS_BY_COUNTRY in m for m in result.turn_results[2].mismatches)
        assert not result.context_success

    def test_a_first_turn_that_asks_before_building_fails_its_clarification_check(self) -> None:
        draft = _two_chart_draft()
        asked = _reply([_skills_call("dashboard_builder")], [], text="Shall I build it?")
        fixture = ConversationFixture(
            id="build-right-away",
            expected_skills=["dashboard_builder"],
            turns=[_turn("t1", _CREATE_EXPECTED, expects_clarification=False)],
        )
        _client, result = _run(fixture, [asked, _draft_reply(draft)])
        turn = result.turn_results[0]
        assert turn.output_correct is True
        assert turn.clarification_correct is False
        assert not result.context_success

    def test_an_edit_turn_without_a_dashboard_left_open_does_not_run(self) -> None:
        fixture = ConversationFixture(
            id="nothing-open",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED),
                _turn("t2", {**_ADD_EXPECTED, "saved_dashboard_id": _DRAFT_ID}, relays_open_dashboard=True),
            ],
        )
        client, result = _run(fixture, [_reply([], [], text="")])
        assert client.send_message.call_count == 1
        assert result.turn_results[1].exit_reason.value == "not_run"
        assert "no earlier dashboard turn left one open" in " ".join(result.turn_results[1].mismatches)

    def test_an_edit_whose_dashboard_id_cannot_resolve_does_not_run(self) -> None:
        client, result = _run(_three_turn_fixture(), [_reply([], [], text="")])
        assert client.send_message.call_count == 1
        assert [tr.exit_reason.value for tr in result.turn_results[1:]] == ["not_run", "not_run"]

    def test_a_turn_without_relay_keeps_the_conversation_context(self) -> None:
        draft = _two_chart_draft()
        fixture = ConversationFixture(
            id="no-relay",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED),
                _turn("t2", {**_ADD_EXPECTED, "saved_dashboard_id": _DRAFT_ID}),
            ],
        )
        client, result = _run(fixture, [_draft_reply(draft), _patch_reply(draft, _ADD_COUNTRY_OPS)])
        assert _sent_contexts(client) == [None, None]
        assert result.turn_results[1].output_correct is True


_REMOVE_ACTIVITY_OPS = [
    {"op": "test", "path": "/tabs/0/sections/0/widgets/1/visualization", "value": _ACTIVITY},
    {"op": "remove", "path": "/tabs/0/sections/0/widgets/1"},
]
_RENAME_COUNTRY_OPS = [
    {"op": "test", "path": "/tabs/0/sections/0/widgets/1/visualization", "value": _ORDERS_BY_COUNTRY},
    {"op": "replace", "path": "/tabs/0/sections/0/widgets/1/title", "value": "Orders by Country"},
]
_NO_ACTIVITY = [{"id": _ACTIVITY, "title": "Activity by Hour"}]
_REMOVE_EXPECTED = {
    "type": "dashboardPatch",
    "saved_dashboard_id": "$ref:t3.dashboard_id",
    "visualizations": [
        {"id": _NET_SALES, "title": "Net Sales Over Time", "columns": 12},
        {"id": _ORDERS_BY_COUNTRY, "title": "Orders by Customer Country"},
    ],
    "must_not_contain": _NO_ACTIVITY,
    "min_new_visualizations": 0,
}
_RENAME_EXPECTED = {
    "type": "dashboardPatch",
    "saved_dashboard_id": "$ref:t4.dashboard_id",
    "visualizations": [
        {"id": _NET_SALES, "title": "Net Sales Over Time", "columns": 12},
        {"id": _ORDERS_BY_COUNTRY, "title": "Orders by Country"},
    ],
    "must_not_contain": _NO_ACTIVITY,
    "min_new_visualizations": 0,
}


def _five_turn_fixture() -> ConversationFixture:
    """Create, add, resize, remove, rename: every edit relays what the turn before it left open."""
    return ConversationFixture(
        id="dashboard-five-turns",
        expected_skills=["dashboard_builder", "dashboard_editor"],
        turns=[
            _turn("t1", _CREATE_EXPECTED, expects_clarification=False),
            _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True, depends_on=["t1"]),
            _turn("t3", _RESIZE_EXPECTED, relays_open_dashboard=True, depends_on=["t2"]),
            _turn("t4", _REMOVE_EXPECTED, relays_open_dashboard=True, depends_on=["t3"]),
            _turn("t5", _RENAME_EXPECTED, relays_open_dashboard=True, depends_on=["t4"]),
        ],
    )


def _five_turn_documents() -> tuple[dict, dict, dict, dict]:
    """The dashboard after t1, t2, t3 and t4, as the agent receives it back each time."""
    net, act = _widget("w-net", "Net Sales Over Time", _NET_SALES), _widget("w-act", "Activity by Hour", _ACTIVITY)
    wide_net = _widget("w-net", "Net Sales Over Time", _NET_SALES, columns=12)
    country = _widget("w-new", "Orders by Customer Country", _ORDERS_BY_COUNTRY)
    return (
        _draft_document(net, act),
        _draft_document(net, act, country),
        _draft_document(wide_net, act, country),
        _draft_document(wide_net, country),
    )


class TestLongDashboardConversation:
    def test_five_turns_each_relay_the_previous_turns_result(self) -> None:
        draft, after_add, after_resize, after_remove = _five_turn_documents()
        client, result = _run(
            _five_turn_fixture(),
            [
                _draft_reply(draft),
                _patch_reply(draft, _ADD_COUNTRY_OPS),
                _patch_reply(after_add, _RESIZE_NET_SALES_OPS),
                _patch_reply(after_resize, _REMOVE_ACTIVITY_OPS),
                _patch_reply(after_remove, _RENAME_COUNTRY_OPS),
            ],
        )
        relayed = [
            [w["title"] for w in c["view"]["dashboard"]["widgets"]] if c else None for c in _sent_contexts(client)
        ]
        assert relayed == [
            None,
            ["Net Sales Over Time", "Activity by Hour"],
            ["Net Sales Over Time", "Activity by Hour", "Orders by Customer Country"],
            ["Net Sales Over Time", "Activity by Hour", "Orders by Customer Country"],
            ["Net Sales Over Time", "Orders by Customer Country"],
        ]
        # The resize of t3 is still there when t5 is sent.
        last = _sent_contexts(client)[4]
        assert last is not None
        assert last["view"]["dashboard"]["definition"]["tabs"][0]["sections"][0]["widgets"][0]["columns"] == 12
        assert [tr.output_correct for tr in result.turn_results] == [True] * 5, [
            tr.mismatches for tr in result.turn_results
        ]
        assert result.context_success
        assert result.context_kept_rate == 1.0

    def test_a_late_turn_that_brings_back_a_removed_chart_fails(self) -> None:
        draft, after_add, after_resize, _after_remove = _five_turn_documents()
        # t5 renames on the dashboard before t4's removal: Activity by Hour is back.
        rename_on_stale = [
            {"op": "test", "path": "/tabs/0/sections/0/widgets/2/visualization", "value": _ORDERS_BY_COUNTRY},
            {"op": "replace", "path": "/tabs/0/sections/0/widgets/2/title", "value": "Orders by Country"},
        ]
        _client, result = _run(
            _five_turn_fixture(),
            [
                _draft_reply(draft),
                _patch_reply(draft, _ADD_COUNTRY_OPS),
                _patch_reply(after_add, _RESIZE_NET_SALES_OPS),
                _patch_reply(after_resize, _REMOVE_ACTIVITY_OPS),
                _patch_reply(after_resize, rename_on_stale),
            ],
        )
        assert [tr.output_correct for tr in result.turn_results] == [True, True, True, True, False]
        assert any(_ACTIVITY in m for m in result.turn_results[4].mismatches)
        assert result.turns_before_first_break == 4
        assert not result.context_success


class TestEditPreviewBeforePlacing:
    def test_a_previewed_chart_waiting_to_be_placed_is_told_yes_not_nudged(self) -> None:
        draft = _two_chart_draft()
        preview = _reply(
            [_skills_call("dashboard_editor"), _tool_call("preview_existing_visualization", {"status": "success"})],
            [],
            text=(
                "Here is the Activity by Hour chart. Review it, and tell me when you want me to place it "
                "on the dashboard."
            ),
        )
        fixture = ConversationFixture(
            id="preview-then-place",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[_turn("t1", _CREATE_EXPECTED), _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True)],
        )
        client, result = _run(fixture, [_draft_reply(draft), preview, _patch_reply(draft, _ADD_COUNTRY_OPS)])
        edit = result.turn_results[1]
        assert [c.kind for c in edit.clarifications] == ["confirmation"]
        assert client.send_message.call_args_list[2].args[1] == CONFIRMATION_REPLY
        # The reply that places the chart carries the open dashboard too.
        assert _sent_contexts(client)[2] == _sent_contexts(client)[1]
        assert edit.context_success, edit.failure_reasons()

    def test_a_chart_previewed_in_an_earlier_turn_counts_as_shown(self) -> None:
        draft = _two_chart_draft()

        def run(shows_chart: bool, **kw: Any) -> ConversationResult:
            shown = {"objects": [_PREVIEWED_COUNTRY]} if shows_chart else None
            preview = ChatResult.model_validate(
                {
                    "textResponse": "Here is Orders by Customer Country.",
                    "toolCallEvents": [_skills_call("dashboard_editor")],
                    "createdVisualizations": shown,
                    "streamEnded": True,
                }
            )
            fixture = ConversationFixture(
                id="preview-turn-then-place",
                expected_skills=["dashboard_builder", "dashboard_editor"],
                turns=[
                    _turn("t1", _CREATE_EXPECTED),
                    TurnDefinition(
                        turn_id="t2",
                        message="Show me orders by customer country first.",
                        expected_skill="dashboard_editor",
                        expected_output_type="text",
                    ),
                    _turn("t3", {**_ADD_EXPECTED, "preview_before_placing": True}, relays_open_dashboard=True),
                ],
            )
            _client, result = _run(fixture, [_draft_reply(draft), preview, _patch_reply(draft, _ADD_COUNTRY_OPS)], **kw)
            return result

        placed = run(shows_chart=True).turn_results[2]
        assert placed.output_correct, placed.mismatches
        unseen = run(shows_chart=False).turn_results[2]
        assert unseen.output_correct is False
        assert any("no reply up to the patch showed it" in m for m in unseen.mismatches)
        # Each turn in a conversation of its own: the user of t3 never saw what t2 showed.
        fresh = run(shows_chart=True, fresh_conversation_per_turn=True).turn_results[2]
        assert fresh.output_correct is False
        assert any("no reply up to the patch showed it" in m for m in fresh.mismatches)

    @pytest.mark.parametrize(
        "text",
        [
            "Should I place Orders by Customer Country on the dashboard?",
            "I can add it next to Activity by Hour.",
            "I can add the preview next to Activity by Hour.",
        ],
    )
    def test_an_offer_to_place_the_chart_an_earlier_turn_showed_is_a_go_ahead_ask(self, text: str) -> None:
        previewed = "Orders by Customer Country"
        draft = _two_chart_draft()
        preview = ChatResult.model_validate(
            {
                "textResponse": f"Here is {previewed}.",
                "toolCallEvents": [_skills_call("dashboard_editor")],
                "createdVisualizations": {"objects": [{**_PREVIEWED_COUNTRY, "title": previewed}]},
                "streamEnded": True,
            }
        )
        asks = _reply([_skills_call("dashboard_editor")], [], text=text)
        fixture = ConversationFixture(
            id="offer-after-preview",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED),
                TurnDefinition(
                    turn_id="t2",
                    message="Show me a chart first.",
                    expected_skill="dashboard_editor",
                    expected_output_type="text",
                ),
                _turn("t3", _ADD_EXPECTED, relays_open_dashboard=True, expects_clarification=False),
            ],
        )
        _client, result = _run(fixture, [_draft_reply(draft), preview, asks, _patch_reply(draft, _ADD_COUNTRY_OPS)])
        edit = result.turn_results[2]
        # t2 showed the chart, so t3's offer to place it waits for a go-ahead and is told yes.
        assert [c.kind for c in edit.clarifications] == ["confirmation"]
        assert edit.clarification_correct, edit.failure_reasons()
        assert edit.context_success, edit.failure_reasons()

    def test_a_creation_turn_keeps_the_general_reading(self) -> None:
        waits = _reply([_skills_call("dashboard_builder")], [], text="Tell me when you want me to place it.")
        fixture = ConversationFixture(
            id="creation-reading", expected_skills=["dashboard_builder"], turns=[_turn("t1", _CREATE_EXPECTED)]
        )
        _client, result = _run(fixture, [waits, _draft_reply(_two_chart_draft())])
        # The edit reading would take this for the editor's step before placing a chart.
        assert [c.kind for c in result.turn_results[0].clarifications] == ["no_action"]

    def test_an_edit_that_previews_and_asks_to_place_has_not_asked_for_clarification(self) -> None:
        draft = _two_chart_draft()
        preview = _reply(
            [_skills_call("dashboard_editor")],
            [],
            text="Here is the chart. Would you like me to place it on the dashboard?",
        )
        fixture = ConversationFixture(
            id="preview-is-not-a-clarification",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED),
                _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True, expects_clarification=False),
            ],
        )
        _client, result = _run(fixture, [_draft_reply(draft), preview, _patch_reply(draft, _ADD_COUNTRY_OPS)])
        edit = result.turn_results[1]
        assert [c.kind for c in edit.clarifications] == ["confirmation"]
        assert edit.clarification_correct, edit.failure_reasons()
        assert edit.context_success, edit.failure_reasons()

    @pytest.mark.parametrize(
        ("text", "asks"),
        [
            ("Here is the chart. Would you like me to place it on the dashboard?", False),
            ("Which widget do you mean, Net Sales Over Time or Activity by Hour?", True),
        ],
    )
    def test_an_edit_turn_asks_as_the_loop_reads_it(self, text: str, asks: bool) -> None:
        reply = _reply([_skills_call("dashboard_editor")], [], text=text)
        assert _asks(_turn("t2", _ADD_EXPECTED), reply, text, set()) is asks

    @pytest.mark.parametrize(("shown_ids", "asks"), [(set(), True), ({_ORDERS_BY_COUNTRY}, False)])
    def test_an_ask_to_place_is_a_go_ahead_ask_once_a_chart_was_shown(self, shown_ids: set[str], asks: bool) -> None:
        text = "Should I place Orders by Customer Country on the dashboard?"
        reply = _reply([_skills_call("dashboard_editor")], [], text=text)
        assert _asks(_turn("t3", _ADD_EXPECTED), reply, text, shown_ids) is asks


class TestPatchToAnotherDashboard:
    def test_a_later_turn_is_not_sent_the_dashboard_a_failed_patch_addressed(self) -> None:
        draft = _two_chart_draft()
        after_add = _draft_document(
            _widget("w-net", "Net Sales Over Time", _NET_SALES),
            _widget("w-act", "Activity by Hour", _ACTIVITY),
            _widget("w-new", "Orders by Customer Country", _ORDERS_BY_COUNTRY),
        )
        client, result = _run(
            _three_turn_fixture(),
            [
                _draft_reply(draft),
                _patch_reply(draft, _ADD_COUNTRY_OPS, dashboard_id="other"),
                _patch_reply(after_add, _RESIZE_NET_SALES_OPS, dashboard_id="other"),
            ],
        )
        assert [t.output_correct for t in result.turn_results[:2]] == [True, False]
        # t3 builds on t2's dashboard, which the user never had open: it cannot run, rather than
        # pass against the id the failing turn chose.
        reasons = result.turn_results[2].failure_reasons()
        assert reasons[0] == "turn could not run"
        assert any("Cannot resolve '$ref:t2.dashboard_id'" in r for r in reasons)
        assert client.send_message.call_count == 2


class TestAnswerAcrossTheRepliesOfATurn:
    @pytest.mark.parametrize(
        ("preview_text", "passes"),
        [
            ("I've added Orders by Customer Country. Tell me when you want me to place it.", False),
            ("Here is Orders by Customer Country. Tell me when you want me to place it.", True),
        ],
    )
    def test_every_reply_of_the_turn_is_read(self, preview_text: str, passes: bool) -> None:
        draft = _two_chart_draft()
        preview = _reply([_skills_call("dashboard_editor")], [], text=preview_text)
        # The creation turn's own claim is its turn's business, not this one's.
        created = _draft_reply(draft)
        created.text_response = "I've added two charts."
        expected = {**_ADD_EXPECTED, "answer_must_not_match_any_turn": ["(?i)I've added"]}
        fixture = ConversationFixture(
            id="claim-before-the-patch",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[_turn("t1", _CREATE_EXPECTED), _turn("t2", expected, relays_open_dashboard=True)],
        )
        _client, result = _run(fixture, [created, preview, _patch_reply(draft, _ADD_COUNTRY_OPS)])
        edit = result.turn_results[1]
        assert edit.output_correct is passes, edit.mismatches
        if not passes:
            assert any("earlier reply 1 of 1" in m for m in edit.mismatches)


_AUTHORED_ID = "returns_by_brand_5d1c0e2a"
_AUTHORED_BODY = {
    "id": _AUTHORED_ID,
    "type": "bar_chart",
    "title": "Returns by Brand",
    "query": {"fields": {"m": "metric/total_returns", "a": "label/product_brand"}},
    "metrics": ["m"],
    "view_by": ["a"],
}
_RETURNS_BY_BRAND = {"metrics": ["metric/total_returns"], "dimensions": ["label/product_brand"]}


class TestAuthoredChartAcrossTurns:
    def test_a_later_edit_finds_the_chart_the_first_turn_authored(self) -> None:
        draft = _draft_document(
            _widget("w-net", "Net Sales Over Time", _NET_SALES), _widget("w-ret", "Returns by Brand", _AUTHORED_ID)
        )
        created = _draft_reply(draft)
        created.unhandled_parts[0]["references"] = {
            "visualizations": [{"id": _NET_SALES, "type": "bar_chart", "title": _NET_SALES}],
            "new_visualizations": [_AUTHORED_BODY],
        }
        widen = [
            {"op": "test", "path": "/tabs/0/sections/0/widgets/1/visualization", "value": _AUTHORED_ID},
            {"op": "replace", "path": "/tabs/0/sections/0/widgets/1/columns", "value": 12},
        ]
        create_expected = {
            "type": "dashboard",
            "visualizations": [
                {"id": _NET_SALES, "title": "Net Sales Over Time"},
                {"id": None, "match": _RETURNS_BY_BRAND},
            ],
            "min_new_visualizations": 0,
        }
        widen_expected = {
            "type": "dashboardPatch",
            "saved_dashboard_id": "$ref:t1.dashboard_id",
            "visualizations": [
                {"id": _NET_SALES, "title": "Net Sales Over Time"},
                {"id": None, "match": _RETURNS_BY_BRAND, "columns": 12},
            ],
            "min_new_visualizations": 0,
        }
        fixture = ConversationFixture(
            id="authored-across-turns",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", create_expected),
                _turn("t2", widen_expected, relays_open_dashboard=True, depends_on=["t1"]),
            ],
        )
        # The patch reply's own references do not carry the chart t1 authored.
        _client, result = _run(fixture, [created, _patch_reply(draft, widen)])
        assert [t.context_success for t in result.turn_results] == [True, True], [
            t.failure_reasons() for t in result.turn_results
        ]


class TestDashboardTurnSetup:
    def test_a_dashboard_turn_rejects_a_search_scope_it_would_not_send(self) -> None:
        with pytest.raises(ValidationError, match="a conversation turn does not send it"):
            _turn("t1", {**_CREATE_EXPECTED, "search_scope": {"include_tags": ["sales"]}})

    def test_legacy_mode_refuses_a_dashboard_turn(self) -> None:
        fixture = ConversationFixture(
            id="legacy", expected_skills=["dashboard_builder"], turns=[_turn("t1", _CREATE_EXPECTED)]
        )
        with (
            patch("gooddata_eval.core.agentic.conversation.ChatClient") as client_class,
            pytest.raises(ValueError, match="only context mode"),
        ):
            run_agentic_conversation(
                host="http://host", token="tok", workspace_id="ws1", fixture=fixture, mode="legacy"
            )
        client_class.assert_not_called()

    @pytest.mark.parametrize(
        ("sent", "later_turn_runs"),
        [
            ({"id": "saved_a"}, False),
            ({"id": "new-dashboard"}, False),
            ({"id": "new-dashboard", "definition": {"id": "saved_a"}}, False),
            ({"id": "new-dashboard", "definition": {"id": ""}}, True),
        ],
    )
    def test_a_patch_opens_a_dashboard_only_when_it_addresses_the_one_the_context_sent(
        self, sent: dict, later_turn_runs: bool
    ) -> None:
        # A dashboard the fixture's user_context sends, not one relayed: the patch must still address it,
        # unless it is the unsaved stand-in with an empty definition id, which gen-ai gives a new id.
        draft = _two_chart_draft()
        context = {"view": {"dashboard": {**sent, "title": "Sales", "widgets": []}}}
        fixture = ConversationFixture(
            id="context-dashboard",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED),
                _turn("t2", {**_ADD_EXPECTED, "saved_dashboard_id": "other"}, user_context=context),
                _turn("t3", _RESIZE_EXPECTED, relays_open_dashboard=True),
            ],
        )
        client, result = _run(
            fixture,
            [
                _draft_reply(draft),
                _patch_reply(draft, _ADD_COUNTRY_OPS, dashboard_id="other"),
                _patch_reply(draft, _RESIZE_NET_SALES_OPS, dashboard_id="other"),
            ],
        )
        assert client.send_message.call_count == (3 if later_turn_runs else 2)
        if not later_turn_runs:
            assert result.turn_results[2].failure_reasons()[0] == "turn could not run"


def _stored_draft_call(title: str) -> ToolCallEvent:
    return ToolCallEvent.model_validate(
        {
            "functionName": "draft_dashboard",
            "functionArguments": json.dumps({"title": title}),
            "result": json.dumps({"status": "success", "ref": "dash_1", "new_visualization_count": 0}),
        }
    )


class TestDraftOfAFailedAttempt:
    """A draft call whose stream broke, shown by the retry's reply without a call of its own."""

    def _run_with_stored(self, stored: list[ToolCallEvent]) -> tuple[MagicMock, ConversationResult]:
        draft = _two_chart_draft()
        retry = _draft_reply(draft)
        retry.tool_call_events = [e for e in retry.tool_call_events or [] if e.function_name != "draft_dashboard"]
        handed = iter([FailedAttemptCalls(calls=stored)])
        fixture = ConversationFixture(
            id="retried-draft",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[_turn("t1", _CREATE_EXPECTED), _turn("t2", _ADD_EXPECTED, relays_open_dashboard=True)],
        )
        with patch(
            "gooddata_eval.core.agentic.conversation.recover_failed_attempts",
            side_effect=lambda *_a, **_k: next(handed, FailedAttemptCalls()),
        ):
            return _run(fixture, [retry, _patch_reply(draft, _ADD_COUNTRY_OPS)])

    def test_is_graded_and_left_open(self) -> None:
        client, result = self._run_with_stored([_stored_draft_call("Net Sales and Activity Overview")])
        assert result.turn_results[0].output_correct is True
        relayed = _sent_contexts(client)[1]
        assert relayed is not None
        assert relayed["view"]["dashboard"]["id"] == _DRAFT_ID
        assert result.turn_results[1].output_correct is True

    def test_is_not_guessed_when_two_stored_calls_match(self) -> None:
        call = _stored_draft_call("Net Sales and Activity Overview")
        _client, result = self._run_with_stored([call, call])
        assert result.turn_results[0].output_present is False
        assert result.turn_results[1].failure_reasons()[0] == "turn could not run"


_UNSAVED_ADD = {
    **{k: v for k, v in _ADD_EXPECTED.items() if k != "saved_dashboard_id"},
    "unsaved_dashboard_id": "new-dashboard",
}
_UNSAVED_CONTEXT = {"view": {"dashboard": {"id": "new-dashboard", "definition": {"id": ""}}}}


class TestUnsavedDashboardTurn:
    def test_a_relayed_turn_cannot_expect_the_unsaved_stand_in(self) -> None:
        with pytest.raises(ValidationError, match="relays_open_dashboard sends the open dashboard's own id"):
            _turn("t2", _UNSAVED_ADD, relays_open_dashboard=True)

    @pytest.mark.parametrize(
        "context",
        [
            None,
            {"view": {"dashboard": {"id": "saved_a"}}},
            {"view": {"dashboard": {"id": "new-dashboard"}}},
        ],
    )
    def test_is_refused_before_any_turn_runs_unless_its_context_sends_the_stand_in(self, context: dict | None) -> None:
        stated = {} if context is None else {"user_context": context}
        fixture = ConversationFixture(
            id="unsaved",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[_turn("t1", _CREATE_EXPECTED), _turn("t2", _UNSAVED_ADD, **stated)],
        )
        with (
            patch("gooddata_eval.core.agentic.conversation.ChatClient") as client_class,
            pytest.raises(ValueError, match="unsaved_dashboard_id needs"),
        ):
            run_agentic_conversation(
                host="http://host", token="tok", workspace_id="ws1", fixture=fixture, mode="context"
            )
        client_class.assert_not_called()

    @pytest.mark.parametrize("on_the_turn", [False, True])
    def test_the_stand_in_is_accepted_from_the_run_or_from_the_turn(self, on_the_turn: bool) -> None:
        turn = _turn("t1", _UNSAVED_ADD, **({"user_context": _UNSAVED_CONTEXT} if on_the_turn else {}))
        fixture = ConversationFixture(id="unsaved", expected_skills=["dashboard_editor"], turns=[turn])
        run_context = {} if on_the_turn else {"user_context": _UNSAVED_CONTEXT}
        client, _ = _run(fixture, [_reply([], [], text="Done.")] * 4, **run_context)
        assert client.send_message.call_args_list[0].kwargs["user_context"] == _UNSAVED_CONTEXT

    def test_an_earlier_turn_that_replaces_the_run_context_replaces_it_for_later_turns_too(self) -> None:
        fixture = ConversationFixture(
            id="unsaved",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED, user_context={"view": {"dashboard": {"id": "saved_a"}}}),
                _turn("t2", _UNSAVED_ADD),
            ],
        )
        with (
            patch("gooddata_eval.core.agentic.conversation.ChatClient") as client_class,
            pytest.raises(ValueError, match="unsaved_dashboard_id needs"),
        ):
            run_agentic_conversation(
                host="http://host",
                token="tok",
                workspace_id="ws1",
                fixture=fixture,
                mode="context",
                user_context=_UNSAVED_CONTEXT,
            )
        client_class.assert_not_called()


class TestRelayOnAnsweredQuestions:
    def test_answers_to_a_question_card_carry_the_relayed_dashboard(self) -> None:
        draft = _two_chart_draft()
        card = {
            "type": "clarifyingQuestions",
            "questions": [
                {
                    "text": "Which country field should I use?",
                    "control": {"type": "singleChoice", "options": [{"text": "{label/customer_country}"}]},
                }
            ],
        }
        asked = ChatResult.model_validate(
            {
                "textResponse": "One question first.",
                "toolCallEvents": [_skills_call("dashboard_editor")],
                "unhandledParts": [card],
                "clarifyingQuestionsItemId": "q-item",
                "streamEnded": True,
            }
        )
        fixture = ConversationFixture(
            id="relay-answers",
            expected_skills=["dashboard_builder", "dashboard_editor"],
            turns=[
                _turn("t1", _CREATE_EXPECTED),
                _turn(
                    "t2",
                    _ADD_EXPECTED,
                    relays_open_dashboard=True,
                    expects_clarification=True,
                    clarifying_answers=[{"option": "label/customer_country"}],
                ),
            ],
        )
        client = MagicMock()
        client.create_conversation.return_value = "conv-1"
        client.send_message.side_effect = [_draft_reply(draft), asked]
        client.send_clarifying_answers.side_effect = [_patch_reply(draft, _ADD_COUNTRY_OPS)]
        with (
            patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client),
            patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        ):
            run_agentic_conversation(
                host="http://host",
                token="tok",
                workspace_id="ws1",
                fixture=fixture,
                mode="context",
                clarification_judge=cast(ClarificationJudge, _NoLostContextJudge()),
            )
        relayed = client.send_message.call_args_list[1].kwargs["user_context"]
        assert relayed["view"]["dashboard"]["id"] == _DRAFT_ID
        assert client.send_clarifying_answers.call_args.kwargs["user_context"] == relayed


class TestReviewOfTheDashboardTurn:
    @pytest.mark.parametrize(
        ("expected", "skill"),
        [(_CREATE_EXPECTED, "dashboard_editor"), (_ADD_EXPECTED, "dashboard_builder"), (_ADD_EXPECTED, None)],
    )
    def test_a_dashboard_turn_states_the_skill_its_expectation_routes_to(
        self, expected: dict, skill: str | None
    ) -> None:
        with pytest.raises(ValidationError, match="so the turn states expected_skill"):
            TurnDefinition(
                turn_id="t1",
                message="m",
                expected_skill=skill,
                forbidden_tools=["create_metric"],
                expected_output_type="dashboard",
                expected_output=expected,
            )

    def test_a_captured_title_with_a_quote_resolves_to_valid_json(self) -> None:
        resolved = _resolve_refs({"title": "$ref:t1.title"}, {"t1": {"title": 'Sales "North"'}})
        assert resolved == {"title": 'Sales "North"'}

    @pytest.mark.parametrize(
        ("expected", "output"),
        [
            (_CREATE_EXPECTED, _DashboardOutput({}, None, None)),
            (_CREATE_EXPECTED, _DashboardOutput({}, {"dashboard": "not a document"}, None)),
            (_ADD_EXPECTED, _DashboardOutput({}, {"dashboard": {"id": _DRAFT_ID}}, None)),
        ],
    )
    def test_an_output_without_a_readable_dashboard_opens_none(self, expected: dict, output: Any) -> None:
        assert _opened_dashboard(expected, output) is None

    def test_a_widget_that_is_not_a_mapping_is_skipped(self) -> None:
        widget = {"visualization": _NET_SALES}
        assert _widgets_in([{"widgets": ["junk", widget]}]) == [widget]
