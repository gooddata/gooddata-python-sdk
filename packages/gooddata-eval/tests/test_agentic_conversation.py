# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import inspect
import json as _json
import sys
import types
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from gooddata_api_client.exceptions import ApiException, NotFoundException
from gooddata_eval.core.agentic import _conversation_context as ctx_mod
from gooddata_eval.core.agentic._clarification import (
    ClarifyingPick,
    QuestionOptions,
    WorkspaceObjects,
    after_answers_mismatches,
    build_clarifying_answers,
    fetch_workspace_objects,
    off_candidate_options,
    read_first_reply,
    skipped_needing_titles,
    ungrounded_refs,
    untitled_options,
)
from gooddata_eval.core.agentic._conversation_context import (
    CONFIRMATION_REPLY,
    NO_ANSWER_REPLY,
    NUDGE_MESSAGE,
    ClarificationJudge,
    ClarificationVerdict,
    _ClarificationLLM,
    asks_in_text,
    classify_reply,
    judge_prompt,
    reply_from_facts,
    reply_restating,
)
from gooddata_eval.core.agentic.conversation import (
    ConversationAssertionError,
    ConversationFixture,
    ConversationResult,
    TurnDefinition,
    TurnResult,
    _canonical_maql,
    _check_output_correct,
    _check_output_present,
    _created_alert_ids,
    _expected_viz,
    _get_sim_user_response,
    _metric_creations,
    _resolve_refs,
    _WorkspaceObjects,
    evaluate_agentic_conversation,
    resolve_conversation_mode,
    run_agentic_conversation,
)
from gooddata_eval.core.chat.failed_attempts import FailedAttemptCalls
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID, ChatError, TurnIncompleteError, TurnTimeoutError
from gooddata_eval.core.chat.sse_client import ChatError as ChatError_
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.models import ChatResult, LoopExit, ToolCallEvent
from urllib3.exceptions import ProtocolError

from tests._stored_items import (
    created_metric_items,
    reply_item,
    set_skills_call_item,
    set_skills_items,
    tool_call_item,
    tool_result_item,
    user_item,
)


def _skills_tc(*skills):
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    # `skill_names` is the key the real set_skills tool declares and reads. These tests
    # previously used a bare `skills`, which only passed via _activated_skills' fallback
    # spelling -- so they exercised a payload shape the platform never actually sends.
    tc.parsed_arguments = lambda: {"skill_names": list(skills)}
    tc.result = '{"skills_to_activate": []}'  # a call that ran, as the stream carries it
    return tc


def _create_metric_tc(metric_id):
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "create_metric"
    tc.result = "{}"  # truthy so cleanup collection processes it; content comes from parsed_result
    tc.parsed_result = lambda mid=metric_id: {"data": {"metric_id": mid, "maql": "SELECT 1"}}
    return tc


def _create_metric_tc_error(message):
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "create_metric"
    tc.result = "{}"  # truthy; content comes from parsed_result
    tc.parsed_result = lambda msg=message: {"data": {"isError": True, "error": {"text": msg}}}
    return tc


def _metric_turn_result(tool_calls):
    r = MagicMock()
    r.text_response = "done"
    r.created_visualizations = None
    r.tool_call_events = tool_calls
    r.reasoning_step_events = []
    r.turn_wall_clock_sec = None
    r.failed_attempts = 0
    return r


def test_turn_definition_model():
    t = TurnDefinition(
        turn_id="t1",
        message="Make a chart",
        expected_skill="visualization",
        expected_output_type="visualization",
    )
    assert t.turn_id == "t1"


def test_conversation_fixture_model():
    f = ConversationFixture(
        id="test-1",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            )
        ],
    )
    assert len(f.turns) == 1


def test_turn_result_skill_success():
    r = TurnResult(
        turn_id="t1",
        expected_skill="visualization",
        skill_routing=True,
        output_present=True,
        no_error=True,
        activated_skills=["visualization"],
        clarification_turns_used=0,
        output_correct=None,
    )
    assert r.skill_success is True


def _turn_result() -> TurnResult:
    return TurnResult(
        turn_id="t1",
        expected_skill="visualization",
        skill_routing=True,
        output_present=True,
        no_error=True,
        activated_skills=["visualization"],
        clarification_turns_used=0,
        output_correct=None,
    )


def test_turn_result_detail_copies_activated_skills():
    """A caller mutating the returned dict must not reach back into the TurnResult."""
    r = _turn_result()
    d = r.detail()
    d["activated_skills"].append("mutated")
    assert r.activated_skills == ["visualization"]


def test_turn_result_detail_fields_all_exist_on_the_model():
    """_DETAIL_FIELDS is a hand-listed subset, so a renamed field must fail here rather
    than silently drop a key from every report."""
    assert set(TurnResult.model_fields) >= TurnResult._DETAIL_FIELDS
    assert set(_turn_result().detail()) == TurnResult._DETAIL_FIELDS | {"context_success", "failure_reasons"}


def test_resolve_refs_no_refs():
    assert _resolve_refs({"key": "value"}, {}) == {"key": "value"}


def test_resolve_refs_substitutes():
    turn_outputs = {"t1": {"maql": "SELECT {metric/foo}"}}
    result = _resolve_refs({"maql": "$ref:t1.maql"}, turn_outputs)
    assert result == {"maql": "SELECT {metric/foo}"}


def test_get_sim_user_response_metric_branch_forwards_the_turn_message():
    """QA-29094 follow-up: every test in this file patches out `_get_sim_user_response`
    itself, so its metric branch (which forwards to
    ``metric_skill.generate_simulated_response``) had 0% coverage -- a future signature
    change there would raise inside the bare ``except Exception`` and silently fall through
    to the generic fallback prompt instead of failing loudly."""
    turn = TurnDefinition(
        turn_id="t1",
        message="I need a metric for total ordered units",
        expected_skill="metric",
        expected_output_type="metric",
    )
    expected_output = {"maql": "SELECT SUM({fact/order_unit_quantity})"}

    with patch(
        "gooddata_eval.core.agentic.metric_skill.generate_simulated_response",
        return_value="Yes, that works.",
    ) as mock_sim:
        reply = _get_sim_user_response("Should I create this metric?", turn, expected_output)

    assert reply == "Yes, that works."
    mock_sim.assert_called_once_with("Should I create this metric?", [expected_output], turn.message)


def test_run_agentic_conversation_single_turn():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    tc.parsed_arguments = lambda: {"skills": ["visualization"]}
    mock_chat_result = MagicMock()
    mock_chat_result.text_response = "Here is your visualization"
    mock_chat_result.created_visualizations = SimpleNamespace(objects=[MagicMock()])
    mock_chat_result.tool_call_events = [tc]
    mock_chat_result.reasoning_step_events = []
    mock_chat_result.turn_wall_clock_sec = None
    mock_chat_result.failed_attempts = 0
    mock_client.send_message.return_value = mock_chat_result

    fixture = ConversationFixture(
        id="test-1",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            )
        ],
    )
    with patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.conversation_id == "conv-1"
    assert len(result.turn_results) == 1
    mock_client.close.assert_called_once()


def test_run_agentic_conversation_uses_initial_conversation_id():
    mock_client = MagicMock()
    mock_chat_result = MagicMock()
    mock_chat_result.text_response = "Here is your visualization"
    mock_chat_result.created_visualizations = SimpleNamespace(objects=[MagicMock()])
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    tc.parsed_arguments = lambda: {"skills": ["visualization"]}
    mock_chat_result.tool_call_events = [tc]
    mock_chat_result.reasoning_step_events = []
    mock_chat_result.turn_wall_clock_sec = None
    mock_chat_result.failed_attempts = 0
    mock_client.send_message.return_value = mock_chat_result

    fixture = ConversationFixture(
        id="test-1",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            )
        ],
    )
    with patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
            initial_conversation_id="existing-conv",
        )
    assert result.conversation_id == "existing-conv"
    mock_client.create_conversation.assert_not_called()
    mock_client.delete_conversation.assert_not_called()


def test_run_agentic_conversation_creates_and_deletes_conversation():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "new-conv"
    mock_chat_result = MagicMock()
    mock_chat_result.text_response = "Here is your visualization"
    mock_chat_result.created_visualizations = SimpleNamespace(objects=[MagicMock()])
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    tc.parsed_arguments = lambda: {"skills": ["visualization"]}
    mock_chat_result.tool_call_events = [tc]
    mock_chat_result.reasoning_step_events = []
    mock_chat_result.turn_wall_clock_sec = None
    mock_chat_result.failed_attempts = 0
    mock_client.send_message.return_value = mock_chat_result

    fixture = ConversationFixture(
        id="test-1",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            )
        ],
    )
    with patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )
    assert result.conversation_id == "new-conv"
    mock_client.create_conversation.assert_called_once()
    mock_client.delete_conversation.assert_called_once_with("new-conv")


def test_run_agentic_conversation_deletes_created_metrics():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _metric_turn_result([_skills_tc("metric"), _create_metric_tc("foo_metric")])

    fixture = ConversationFixture(
        id="test-metric",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Create a metric counting x",
                expected_skill="metric",
                expected_output_type="metric",
            )
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk") as mock_sdk_cls,
    ):
        mock_sdk = mock_sdk_cls.create.return_value
        run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )
    # The metric created during the conversation is deleted after it completes, via the SDK.
    mock_sdk._client.entities_api.delete_entity_metrics.assert_called_once_with("ws1", "foo_metric")


def _two_metric_turn_fixture():
    return ConversationFixture(
        id="test-multi",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(
                turn_id="t1", message="Create shared", expected_skill="metric", expected_output_type="metric"
            ),
            TurnDefinition(
                turn_id="t2", message="Create extra", expected_skill="metric", expected_output_type="metric"
            ),
        ],
    )


def test_run_agentic_conversation_deletes_every_unique_metric_across_turns():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    # Turn 1 creates "shared"; turn 2 re-creates "shared" (duplicate) and adds "extra".
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("shared")]),
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("shared"), _create_metric_tc("extra")]),
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk") as mock_sdk_cls,
    ):
        mock_sdk = mock_sdk_cls.create.return_value
        run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )

    # Metrics from all turns are cleaned up, and each unique id is deleted exactly once.
    deleted = sorted(c.args for c in mock_sdk._client.entities_api.delete_entity_metrics.call_args_list)
    assert deleted == [("ws1", "extra"), ("ws1", "shared")]


def test_run_agentic_conversation_skill_routing_persists_across_turns():
    """A skill activated in an earlier turn stays credited when a later turn reuses it
    without re-issuing set_skills -- the platform keeps a skill active once set, so an
    agent correctly omits a redundant set_skills call. Requiring a fresh call every turn
    produced false FAILs on turns that did the right thing (found via
    debug_conversation.py replaying analyst-explores-dynamic-currency-conversion,
    turns t4/t5: create_adhoc_visualization/create_metric both ran and succeeded, but
    skill_routing was False solely because set_skills wasn't repeated)."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        _metric_turn_result([_create_metric_tc("m2")]),  # no set_skills -- skill already active
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )

    assert result.turn_results[0].skill_routing is True
    assert result.turn_results[1].skill_routing is True

    # The two fields measure different scopes (see TurnResult's docstring), so the reused
    # turn reports routing credit alongside an empty own-declarations list. Asserted so the
    # combination is pinned as intended output rather than read as a scoring bug by whoever
    # triages the report next.
    assert result.turn_results[0].activated_skills == ["metric"]
    assert result.turn_results[1].activated_skills == []
    # active_skills shows where t2's credit came from -- without it, skill_routing=True
    # next to an empty activated_skills reads as a scoring bug.
    assert result.turn_results[0].active_skills == ["metric"]
    assert result.turn_results[1].active_skills == ["metric"]


def _run_one_metric_turn(
    mock_client: MagicMock, initial_conversation_id: str | None = None, initial_conversation_is_new: bool = False
) -> ConversationResult:
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        return run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=ConversationFixture(
                id="retried",
                expected_skills=["metric"],
                turns=[
                    TurnDefinition(
                        turn_id="t1", message="Create m", expected_skill="metric", expected_output_type="metric"
                    )
                ],
            ),
            initial_conversation_id=initial_conversation_id,
            initial_conversation_is_new=initial_conversation_is_new,
        )


def _retried_result(tool_calls: list[Any], failed_attempts: int, response_id: str | None = None) -> MagicMock:
    r = _metric_turn_result(tool_calls)
    r.failed_attempts = failed_attempts
    # A MagicMock id would be truthy and match no stored id, which opens the cleanup gate unbounded.
    r.response_id = response_id
    return r


_FAILED_ATTEMPT_ITEMS = [user_item("Create m", "r1"), *set_skills_items("r1", "metric"), user_item("Create m", "r2")]


def test_skills_a_failed_attempt_declared_count_for_the_retried_message() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
    mock_client.list_items.return_value = _FAILED_ATTEMPT_ITEMS

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    mock_client.list_items.assert_called_once_with("conv-1")
    assert turn.skill_routing is True
    assert turn.activated_skills == ["metric"]
    detail = turn.detail()
    assert (detail["failed_attempts"], detail["skills_from_failed_attempts"]) == (1, ["metric"])
    assert "skills_unreadable" not in detail
    assert "skills_unconfirmed" not in detail


def test_the_output_checks_do_not_read_the_calls_of_failed_attempts() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
    mock_client.list_items.return_value = _FAILED_ATTEMPT_ITEMS
    checked: list[list[str]] = []

    def check(turn: TurnDefinition, result: ChatResult, calls: list[ToolCallEvent]) -> tuple[bool, list[str]]:
        checked.append([c.function_name for c in calls])
        return True, []

    with patch("gooddata_eval.core.agentic.conversation._check_output_correct", side_effect=check):
        turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert turn.skill_routing is True
    assert checked == [["create_metric"]]


def test_a_set_skills_call_without_a_result_is_named_in_the_routing_failure() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
    mock_client.list_items.return_value = [
        user_item("Create m", "r1"),
        set_skills_call_item("r1", "metric"),
        user_item("Create m", "r2"),
    ]

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert turn.skill_routing is False
    assert turn.failure_reasons() == [
        "skill 'metric' not active (a failed attempt declared ['metric'] in a call that never ran or failed, so not counted)"
    ]
    assert turn.detail()["skills_unconfirmed"] == ["metric"]


def test_skills_a_failed_attempt_declared_count_for_a_partial_result() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    partial = ChatResult(text_response="half", failed_attempts=1)
    mock_client.send_message.side_effect = [
        TurnIncompleteError("max iterations", partial_result=partial),
        _retried_result([_create_metric_tc("m1")], failed_attempts=0),
    ]
    mock_client.list_items.return_value = _FAILED_ATTEMPT_ITEMS

    with patch("gooddata_eval.core.agentic.conversation._get_sim_user_response", return_value="Go on."):
        turn = _run_one_metric_turn(mock_client).turn_results[0]

    mock_client.list_items.assert_called_once_with("conv-1")
    assert turn.skill_routing is True


def test_a_chat_error_after_failed_attempts_reports_them_and_keeps_their_skills() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    partial = ChatResult(text_response="half", failed_attempts=2)
    mock_client.send_message.side_effect = ChatError("stream broke", partial_result=partial)
    mock_client.list_items.return_value = _FAILED_ATTEMPT_ITEMS

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert turn.no_error is False
    mock_client.list_items.assert_called_once_with("conv-1")
    # The next turn starts from what this one left active.
    assert turn.active_skills == ["metric"]
    detail = turn.detail()
    assert (detail["failed_attempts"], detail["skills_from_failed_attempts"]) == (2, ["metric"])


def test_a_message_that_needed_no_retry_does_not_read_the_conversation() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=0)

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    mock_client.list_items.assert_not_called()
    assert turn.skill_routing is False
    assert "failed_attempts" not in turn.detail()


def test_a_retried_message_that_declared_its_own_skills_takes_none_from_its_failed_attempts() -> None:
    # Still read back, for what the failed attempts created; only routing ignores them.
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result(
        [_skills_tc("visualization"), _create_metric_tc("m1")], failed_attempts=1
    )
    mock_client.list_items.return_value = _FAILED_ATTEMPT_ITEMS

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    mock_client.list_items.assert_called_once_with("conv-1")
    assert turn.skill_routing is False
    assert turn.activated_skills == ["visualization"]
    assert turn.detail()["skills_from_failed_attempts"] == []


def test_a_retried_message_whose_own_set_skills_never_ran_takes_none_from_its_failed_attempts() -> None:
    # Routing reads the turn's last declaration, result or not, so the failed attempt's skills must not
    # be added under it: they would be reported while the routing says otherwise.
    never_ran = _skills_tc("alert")
    never_ran.result = None
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([never_ran], failed_attempts=1)
    mock_client.list_items.return_value = _FAILED_ATTEMPT_ITEMS

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert turn.active_skills == ["alert"]
    assert turn.detail()["skills_from_failed_attempts"] == []


def test_a_failed_read_is_not_blamed_for_a_retry_that_routed_itself_elsewhere() -> None:
    # The retry's own declaration replaced whatever the failed attempts set: the read cannot be the cause.
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result(
        [_skills_tc("visualization"), _create_metric_tc("m1")], failed_attempts=1
    )
    mock_client.list_items.side_effect = RuntimeError("boom")

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert turn.failure_reasons() == ["skill 'metric' not active"]
    assert "skills_unreadable" not in turn.detail()


_METRIC_FROM_A_FAILED_ATTEMPT = [
    user_item("Create m", "r1"),
    *set_skills_items("r1", "metric"),
    *created_metric_items("r1", "m_failed"),
    tool_call_item("create_metric_alert", "r1", call_id="c-alert"),
    tool_result_item("r1", "c-alert", id="alert_failed"),
    user_item("Create m", "r2"),
]


def test_cleanup_deletes_what_a_failed_attempt_created() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result(
        [_skills_tc("metric"), _create_metric_tc("m1")], failed_attempts=1
    )
    mock_client.list_items.return_value = _METRIC_FROM_A_FAILED_ATTEMPT

    with (
        patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric,
        patch("gooddata_eval.core.agentic.conversation._delete_alert") as del_alert,
    ):
        turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert sorted(c.args[2] for c in del_metric.call_args_list) == ["m1", "m_failed"]
    assert [c.args[2] for c in del_alert.call_args_list] == ["alert_failed"]
    # Cleanup only: the output checks read the attempt that answered.
    assert turn.skill_routing is True


def test_cleanup_deletes_a_metric_a_failed_attempt_created_and_the_retry_rewrote() -> None:
    # The resent create_metric finds the metric the failed attempt wrote and updates it in place.
    rewrite = ToolCallEvent(
        functionName="create_metric",
        functionArguments="{}",
        result=_json.dumps({"data": {"metric_id": "m_same", "maql": "SELECT 1", "created_new": False}}),
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([_skills_tc("metric"), rewrite], failed_attempts=1)
    mock_client.list_items.return_value = [
        user_item("Create m", "r1"),
        *created_metric_items("r1", "m_same"),
        user_item("Create m", "r2"),
    ]

    with patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric:
        _run_one_metric_turn(mock_client)

    assert [c.args[2] for c in del_metric.call_args_list] == ["m_same"]


def test_a_handed_conversation_deletes_nothing_from_before_the_run_s_first_answer() -> None:
    # The first attempt was refused before gen-ai stored it, so the walk back reaches the conversation's
    # earlier message with the same text, which the run did not send.
    mock_client = MagicMock()
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
    mock_client.list_items.return_value = [
        user_item("Create m", "r0"),
        *set_skills_items("r0", "metric"),
        *created_metric_items("r0", "m_seed"),
        reply_item("r0"),
        user_item("Create m", "r2"),
    ]

    with patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric:
        turn = _run_one_metric_turn(mock_client, initial_conversation_id="seed").turn_results[0]

    assert [c.args[2] for c in del_metric.call_args_list] == ["m1"]
    # Routing still reads them: the seed's set_skills took effect either way.
    assert turn.detail()["skills_from_failed_attempts"] == ["metric"]
    assert turn.skill_routing is True


def test_a_conversation_created_new_for_the_run_deletes_what_its_first_failed_attempt_created() -> None:
    # The shape of a Tavern run: the conversation is created empty just before the evaluator gets it.
    mock_client = MagicMock()
    mock_client.send_message.return_value = _retried_result(
        [_skills_tc("metric"), _create_metric_tc("m1")], failed_attempts=1
    )
    mock_client.list_items.return_value = _METRIC_FROM_A_FAILED_ATTEMPT

    with (
        patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric,
        patch("gooddata_eval.core.agentic.conversation._delete_alert") as del_alert,
    ):
        _run_one_metric_turn(mock_client, initial_conversation_id="fresh", initial_conversation_is_new=True)

    assert sorted(c.args[2] for c in del_metric.call_args_list) == ["m1", "m_failed"]
    assert [c.args[2] for c in del_alert.call_args_list] == ["alert_failed"]
    # Still the caller's conversation: the run does not delete it.
    mock_client.delete_conversation.assert_not_called()


def test_a_later_message_s_failed_attempts_stop_at_the_run_s_last_answer(capsys: pytest.CaptureFixture[str]) -> None:
    # Every message has the same text. Two of the second message's three failed attempts were refused
    # before gen-ai stored them, so only the run's first answer keeps the walk out of the seed.
    first = _retried_result([_skills_tc("metric"), _create_metric_tc("m1")], failed_attempts=0, response_id="r1")
    second = _retried_result([_create_metric_tc("m2")], failed_attempts=3, response_id="r2")
    mock_client = MagicMock()
    mock_client.send_message.side_effect = [first, second]
    mock_client.list_items.return_value = [
        user_item("Create m", "r0"),
        *created_metric_items("r0", "m_seed"),
        user_item("Create m", "r1"),
        user_item("Create m", "rF"),
        *created_metric_items("rF", "m_failed"),
        user_item("Create m", "r2"),
    ]
    fixture = ConversationFixture(
        id="two-messages",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(turn_id=t, message="Create m", expected_skill="metric", expected_output_type="metric")
            for t in ("t1", "t2")
        ],
    )

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric,
    ):
        run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
            initial_conversation_id="seed",
        )

    assert sorted(c.args[2] for c in del_metric.call_args_list) == ["m1", "m2", "m_failed"]
    assert "[CLEANUP]" not in capsys.readouterr().out


def test_a_handed_conversation_says_what_it_did_not_delete(capsys: pytest.CaptureFixture[str]) -> None:
    mock_client = MagicMock()
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
    mock_client.list_items.return_value = _METRIC_FROM_A_FAILED_ATTEMPT

    with patch("gooddata_eval.core.agentic.conversation._delete_metric"):
        _run_one_metric_turn(mock_client, initial_conversation_id="seed")

    out = capsys.readouterr().out
    assert "[CLEANUP] not deleting ['m_failed', 'alert_failed'], created by failed attempts in conversation seed" in out


@pytest.mark.parametrize(
    "stored",
    [
        [user_item("Create m", "r1"), *set_skills_items("r1", "metric"), user_item("Create m", "r2")],
        [user_item("Create m", "r1"), *created_metric_items("r1", "m1"), user_item("Create m", "r2")],
    ],
    ids=["created nothing", "created what the answer created again"],
)
def test_a_handed_conversation_names_nothing_it_did_not_delete(
    stored: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    mock_client = MagicMock()
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
    mock_client.list_items.return_value = stored

    with patch("gooddata_eval.core.agentic.conversation._delete_metric"):
        _run_one_metric_turn(mock_client, initial_conversation_id="seed")

    assert "[CLEANUP]" not in capsys.readouterr().out


@pytest.mark.parametrize("is_new", [True, False], ids=["created new", "with history"])
def test_a_handed_conversation_s_chat_error_cleans_up_only_when_created_new(
    is_new: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    mock_client = MagicMock()
    partial = ChatResult(text_response="half", failed_attempts=1)
    mock_client.send_message.side_effect = ChatError("stream broke", partial_result=partial)
    mock_client.list_items.return_value = _METRIC_FROM_A_FAILED_ATTEMPT

    with patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric:
        _run_one_metric_turn(mock_client, initial_conversation_id="seed", initial_conversation_is_new=is_new)

    deleted = [c.args[2] for c in del_metric.call_args_list]
    out = capsys.readouterr().out
    if is_new:
        assert deleted == ["m_failed"]
        assert "[CLEANUP]" not in out
    else:
        assert deleted == []
        assert "[CLEANUP] not deleting ['m_failed', 'alert_failed']" in out


def test_reading_failed_attempts_back_is_not_in_the_conversation_s_latency() -> None:
    def run(read_s: float) -> float:
        mock_client = MagicMock()
        mock_client.create_conversation.return_value = "conv-1"
        mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=1)
        with patch(
            "gooddata_eval.core.agentic.conversation.recover_failed_attempts",
            return_value=FailedAttemptCalls(read_s=read_s),
        ):
            return _run_one_metric_turn(mock_client).run_latency_s

    # The run itself takes well under a second, so a 1000 s read taken out once leaves about -1000 s.
    assert run(1000.0) == pytest.approx(-1000.0, abs=1.0)


def test_cleanup_deletes_a_metric_a_failed_attempt_created_before_a_chat_error() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    partial = ChatResult(text_response="half", failed_attempts=1)
    mock_client.send_message.side_effect = ChatError("stream broke", partial_result=partial)
    mock_client.list_items.return_value = _METRIC_FROM_A_FAILED_ATTEMPT

    with patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric:
        _run_one_metric_turn(mock_client)

    assert [c.args[2] for c in del_metric.call_args_list] == ["m_failed"]


def test_an_unreadable_conversation_names_the_harness_in_the_routing_failure() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _retried_result([_create_metric_tc("m1")], failed_attempts=2)
    mock_client.list_items.side_effect = RuntimeError("boom")

    turn = _run_one_metric_turn(mock_client).turn_results[0]

    assert turn.skill_routing is False
    assert turn.no_error is True
    assert turn.failure_reasons() == [
        "skill 'metric' not active (the skills a failed attempt declared could not be read: RuntimeError: boom)"
    ]
    assert turn.detail()["skills_unreadable"] == "RuntimeError: boom"


def test_writing_a_metric_again_dates_the_workspace_listing() -> None:
    created = _WorkspaceObjects()
    created.record([_create_metric_tc("m1")])
    first = created.state()
    created.record([_create_metric_tc("m1")])
    assert created.state() != first
    assert created.metrics == ["m1"]


def test_run_agentic_conversation_skill_routing_false_after_a_later_call_deactivates_it():
    """set_skills REPLACES the active set, so a skill dropped by a later call is no longer
    active and must lose routing credit.

    Replace-not-append was verified against the gen-ai service's skill registry, and is
    stated in the set_skills tool's own description. Tracking activations as a running
    union instead would credit `metric` on t3 here even though t2 switched it off --
    turning the false FAIL this PR fixes into a false PASS, which is worse: it reports a
    broken conversation as working.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        # t1 activates metric and uses it.
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        # t2 replaces the active set with visualization -- metric is now OFF.
        _metric_turn_result([_skills_tc("visualization"), _create_metric_tc("m2")]),
        # t3 expects metric and declares nothing, so it inherits t2's set: no metric.
        _metric_turn_result([_create_metric_tc("m3")]),
    ]

    fixture = ConversationFixture(
        id="test-deactivated",
        expected_skills=["metric", "visualization"],
        turns=[
            TurnDefinition(turn_id="t1", message="Create a", expected_skill="metric", expected_output_type="metric"),
            TurnDefinition(
                turn_id="t2", message="Chart it", expected_skill="visualization", expected_output_type="metric"
            ),
            TurnDefinition(turn_id="t3", message="Create b", expected_skill="metric", expected_output_type="metric"),
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.turn_results[0].skill_routing is True  # metric active
    assert result.turn_results[1].skill_routing is True  # visualization active, replaced metric
    assert result.turn_results[2].skill_routing is False  # metric was deactivated by t2
    assert result.turn_results[2].active_skills == ["visualization"]


def test_run_agentic_conversation_only_the_last_set_skills_call_in_a_turn_counts():
    """Several set_skills calls can land within one logical turn (its clarification
    sub-turns share one tool-call list). Since each call replaces the active set, only the
    final one describes the result -- merging them would credit `metric` here even though
    the same turn went on to replace it with `visualization`.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _metric_turn_result(
        [_skills_tc("metric"), _skills_tc("visualization"), _create_metric_tc("m1")]
    )

    fixture = ConversationFixture(
        id="test-last-call-wins",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(turn_id="t1", message="Create a", expected_skill="metric", expected_output_type="metric"),
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.turn_results[0].active_skills == ["visualization"]
    assert result.turn_results[0].activated_skills == ["visualization"]
    assert result.turn_results[0].skill_routing is False  # metric was replaced within the turn
    # ...but `metric` WAS exercised, so coverage still holds. The two metrics ask different
    # questions and must not be derived from the same field.
    assert result.full_skill_coverage is True


def test_run_agentic_conversation_coverage_counts_a_skill_replaced_within_its_own_turn():
    """full_skill_coverage asks "was every expected skill ever exercised", which is
    cumulative over ALL declarations -- unlike skill_routing, which asks what is active now.

    Deriving it from TurnResult.activated_skills (each turn's FINAL declaration) drops any
    skill a turn declared and then replaced across its own clarification sub-turns: a false
    FAIL on a skill that genuinely ran. Only bites within a turn, which is why every other
    coverage test -- one declaration per turn -- stays green either way.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    # Sub-turn 1 routes to `metric` but produces no output, triggering a clarification
    # round; sub-turn 2 replaces the active set with `visualization` and completes.
    clarification = MagicMock()
    clarification.text_response = "which measure did you mean?"
    clarification.created_visualizations = None
    clarification.tool_call_events = [_skills_tc("metric")]
    clarification.reasoning_step_events = []
    clarification.turn_wall_clock_sec = None
    clarification.failed_attempts = 0
    clarification.alert_proposals = None
    mock_client.send_message.side_effect = [
        clarification,
        _metric_turn_result([_skills_tc("visualization"), _create_metric_tc("m1")]),
    ]

    fixture = ConversationFixture(
        id="test-coverage-within-turn",
        expected_skills=["metric", "visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1", message="Chart revenue", expected_skill="visualization", expected_output_type="metric"
            ),
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation._get_sim_user_response", return_value="revenue"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.turn_results[0].activated_skills == ["visualization"]
    assert result.turn_results[0].active_skills == ["visualization"]
    assert result.full_skill_coverage is True


def test_run_agentic_conversation_an_empty_set_skills_call_clears_active_skills():
    """`set_skills([])` is a real declaration -- it deactivates everything -- so it must be
    distinguishable from making no call at all, which carries the previous set over.
    Treating both as "nothing declared" would leave t2 credited for t1's skill.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        _metric_turn_result([_skills_tc(), _create_metric_tc("m2")]),  # set_skills([]) -- clears
    ]

    fixture = ConversationFixture(
        id="test-explicit-clear",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(turn_id="t1", message="Create a", expected_skill="metric", expected_output_type="metric"),
            TurnDefinition(turn_id="t2", message="Create b", expected_skill="metric", expected_output_type="metric"),
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.turn_results[0].skill_routing is True
    assert result.turn_results[1].skill_routing is False  # cleared, not carried over
    assert result.turn_results[1].active_skills == []


def test_run_agentic_conversation_skill_routing_false_when_skill_never_activated():
    """Guard against the fix being too lenient: a skill that no turn ever activated
    must still fail routing, not be credited by the cumulative-set change."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _metric_turn_result([_create_metric_tc("m1")])

    fixture = ConversationFixture(
        id="test-never-activated",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(turn_id="t1", message="Create x", expected_skill="metric", expected_output_type="metric"),
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.turn_results[0].skill_routing is False


def test_run_agentic_conversation_deletes_metrics_even_when_a_later_turn_raises():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    # Turn 1 creates "m1"; turn 2 blows up mid-run — the finally must still clean up "m1".
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        RuntimeError("boom"),
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk") as mock_sdk_cls,
        pytest.raises(RuntimeError),
    ):
        mock_sdk = mock_sdk_cls.create.return_value
        run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )

    mock_sdk._client.entities_api.delete_entity_metrics.assert_called_once_with("ws1", "m1")


def _alert_turn_fixture():
    return ConversationFixture(
        id="conv-alert",
        expected_skills=["alert"],
        turns=[
            TurnDefinition(
                turn_id="create_alert",
                message="Now alert me when the metric drops below 100.",
                expected_skill="alert",
                expected_output_type="tool_call",
                expected_tool_name="create_metric_alert",
            )
        ],
    )


def test_run_agentic_conversation_treats_alert_proposal_as_a_clarification():
    """GDAI-2032 regression: a proposal-only turn has no text, so the old text-only check
    stopped the turn instead of replying, and create_metric_alert never happened."""
    proposal_turn = ChatResult.model_validate(
        {
            "text_response": None,
            "alertProposals": [{"cta": "Should I create this alert?", "recipients": [{"email": "a@b.com"}]}],
            "toolCallEvents": [
                {"functionName": "set_skills", "functionArguments": '{"skills": ["alert"]}', "result": None},
                {"functionName": "prepare_metric_alert_proposal", "functionArguments": "{}", "result": None},
            ],
        }
    )
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "toolCallEvents": [
                {"functionName": "create_metric_alert", "functionArguments": "{}", "result": '{"id": "alert-1"}'}
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [proposal_turn, created_turn]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch(
            "gooddata_eval.core.agentic.conversation._get_sim_user_response",
            return_value="Yes, please create it.",
        ) as mock_sim,
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_alert_turn_fixture(),
        )

    assert "Should I create this alert?" in mock_sim.call_args.args[0]
    assert result.turn_results[0].clarification_turns_used == 1
    assert result.turn_results[0].skill_success is True


def _viz_turn_result(text=None, viz=None, tool_calls=()):
    r = MagicMock()
    r.text_response = text
    r.created_visualizations = SimpleNamespace(objects=viz) if viz is not None else None
    r.tool_call_events = list(tool_calls)
    r.reasoning_step_events = []
    r.turn_wall_clock_sec = None
    r.failed_attempts = 0
    r.alert_proposals = []
    return r


def test_run_agentic_conversation_replies_to_a_statement_without_a_question_mark():
    """QA-28982 regression: gpt-5.2 answered "I need to confirm ... Next I'll:" -- no question
    mark, so the old substring heuristic ended the turn and no metric was ever created."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    stalling_turn = _viz_turn_result(
        text="I can create that, but first I need to confirm which Net Sales calculation to use. Next I'll: ...",
        tool_calls=[_skills_tc("metric")],
    )
    mock_client.send_message.side_effect = [
        stalling_turn,
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch(
            "gooddata_eval.core.agentic.conversation._get_sim_user_response",
            return_value="Go ahead with Net Sales.",
        ) as mock_sim,
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture().model_copy(update={"turns": _two_metric_turn_fixture().turns[:1]}),
        )

    mock_sim.assert_called_once()
    assert result.turn_results[0].clarification_turns_used == 1
    assert result.turn_results[0].skill_success is True


def test_run_agentic_conversation_stops_when_the_agent_says_nothing():
    """An agent that returns neither text nor tool calls is stuck -- no point replying to it."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _viz_turn_result(text=None)

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation._get_sim_user_response") as mock_sim,
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture().model_copy(update={"turns": _two_metric_turn_fixture().turns[:1]}),
        )

    mock_sim.assert_not_called()
    assert mock_client.send_message.call_count == 1
    assert result.turn_results[0].skill_success is False


def test_run_agentic_conversation_records_a_failed_turn_when_a_ref_cannot_be_resolved():
    """QA-28982 regression: turn 1 producing no metric used to raise ValueError out of the whole
    run, hiding which turn broke and skipping every later turn."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _viz_turn_result(text="Which Net Sales metric?", tool_calls=[_skills_tc("metric")]),
        _viz_turn_result(text="Working on it.", tool_calls=[_skills_tc("metric")]),
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m2")]),
    ]
    fixture = ConversationFixture(
        id="test-ref",
        expected_skills=["metric"],
        turns=[
            TurnDefinition(
                turn_id="t1", message="Create shared", expected_skill="metric", expected_output_type="metric"
            ),
            TurnDefinition(
                turn_id="t2",
                message="Chart it",
                expected_skill="visualization",
                expected_output={"metrics": ["metric/$ref:t1.metric_id"]},
            ),
            TurnDefinition(
                turn_id="t3", message="Create another", expected_skill="metric", expected_output_type="metric"
            ),
        ],
    )

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation._get_sim_user_response", return_value="Go ahead."),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
            max_clarification_turns=1,
        )

    assert [t.turn_id for t in result.turn_results] == ["t1", "t2", "t3"]
    assert result.turn_results[0].skill_success is False
    assert result.turn_results[1].no_error is False
    assert result.turn_results[2].skill_success is True
    assert result.conversation_success is False


def test_run_agentic_conversation_sends_the_next_turn_after_a_self_corrected_retry():
    """QA-29053 regression: turn 1 self-corrects create_metric after a failed first attempt;
    turn 2's message must still be sent, resolving its $ref against the successful retry."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc_error("invalid MAQL"), _create_metric_tc("m1")]),
        _viz_turn_result(text="Here is your chart", viz=[MagicMock()], tool_calls=[_skills_tc("visualization")]),
    ]
    fixture = ConversationFixture(
        id="test-retry",
        expected_skills=["metric", "visualization"],
        turns=[
            TurnDefinition(turn_id="t1", message="Create it", expected_skill="metric", expected_output_type="metric"),
            TurnDefinition(
                turn_id="t2",
                message="Chart it",
                expected_skill="visualization",
                expected_output={"metrics": ["metric/$ref:t1.metric_id"]},
            ),
        ],
    )

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert mock_client.send_message.call_count == 2
    mock_client.send_message.assert_any_call("conv-1", "Chart it", user_context=None)
    assert result.turn_results[0].skill_success is True
    assert result.turn_results[1].no_error is True
    assert result.conversation_success is True


def test_run_agentic_conversation_accumulates_reasoning_steps_across_turns():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    tc.parsed_arguments = lambda: {"skills": ["visualization"]}

    turn1_result = MagicMock()
    turn1_result.text_response = "Here is your visualization"
    turn1_result.created_visualizations = SimpleNamespace(objects=[MagicMock()])
    turn1_result.tool_call_events = [tc]
    turn1_result.reasoning_step_events = []
    turn1_result.turn_wall_clock_sec = None
    turn1_result.failed_attempts = 0
    turn1_result.reasoning_steps = ["turn one reasoning"]

    turn2_result = MagicMock()
    turn2_result.text_response = "Here is another visualization"
    turn2_result.created_visualizations = SimpleNamespace(objects=[MagicMock()])
    turn2_result.tool_call_events = [tc]
    turn2_result.reasoning_step_events = []
    turn2_result.turn_wall_clock_sec = None
    turn2_result.failed_attempts = 0
    turn2_result.reasoning_steps = ["turn two reasoning"]

    mock_client.send_message.side_effect = [turn1_result, turn2_result]

    fixture = ConversationFixture(
        id="test-reasoning",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            ),
            TurnDefinition(
                turn_id="t2",
                message="Make another chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            ),
        ],
    )
    with patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )

    assert result.reasoning_steps == ["turn one reasoning", "turn two reasoning"]


def test_evaluate_agentic_conversation_returns_reasoning_steps_on_pass():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    tc.parsed_arguments = lambda: {"skills": ["visualization"]}
    chat_result = MagicMock()
    chat_result.text_response = "Here is your visualization"
    chat_result.created_visualizations = SimpleNamespace(objects=[MagicMock()])
    chat_result.tool_call_events = [tc]
    chat_result.reasoning_step_events = []
    chat_result.turn_wall_clock_sec = None
    chat_result.failed_attempts = 0
    chat_result.reasoning_steps = ["thinking about it"]
    chat_result.response_id = "resp-1"
    mock_client.send_message.return_value = chat_result

    fixture = ConversationFixture(
        id="test-1",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            )
        ],
    )
    with patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client):
        outcome = evaluate_agentic_conversation(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
        )
    assert outcome.reasoning_steps == ["thinking about it"]
    assert outcome.conversation_id == "conv-1"
    assert outcome.response_id == "resp-1"
    assert len(outcome.run_latencies_s) == outcome.runs_effective == 1
    assert all(latency >= 0 for latency in outcome.run_latencies_s)
    assert outcome.detail == {
        "mode": "legacy",
        "full_skill_coverage": True,
        "conversation_success": True,
        "context_success": True,
        "context_kept_rate": None,
        "turns_before_first_break": 1,
        "lost_context_clarifications": 0,
        "stalled_turns": 0,
        "total_clarification_turns": 0,
        "max_clarification_turns": 7,
        "judge_model": None,
        "turns": [
            {
                "turn_id": "t1",
                "expected_skill": "visualization",
                "skill_routing": True,
                "output_present": True,
                "output_correct": None,
                "activated_skills": ["visualization"],
                "active_skills": ["visualization"],
                "exit_reason": "success",
                "clarification_turns_used": 0,
                "mismatches": [],
                "clarifications": [],
                "depends_on": [],
                "context_success": True,
                "failure_reasons": [],
            }
        ],
        "latency_breakdown": [],
        "tool_calls": [],
    }


def test_evaluate_agentic_conversation_attaches_reasoning_steps_to_exception_on_fail():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = "set_skills"
    tc.parsed_arguments = lambda: {"skills": ["other_skill"]}
    chat_result = MagicMock()
    chat_result.text_response = "Here is something else"
    chat_result.created_visualizations = None
    chat_result.tool_call_events = [tc]
    chat_result.reasoning_step_events = []
    chat_result.turn_wall_clock_sec = None
    chat_result.failed_attempts = 0
    chat_result.alert_proposals = []
    chat_result.reasoning_steps = ["confused thinking"]
    chat_result.response_id = "resp-2"
    mock_client.send_message.return_value = chat_result

    fixture = ConversationFixture(
        id="test-1",
        expected_skills=["visualization"],
        turns=[
            TurnDefinition(
                turn_id="t1",
                message="Make a chart",
                expected_skill="visualization",
                expected_output_type="visualization",
            )
        ],
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        pytest.raises(ConversationAssertionError) as exc_info,
    ):
        evaluate_agentic_conversation(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            fixture=fixture,
            max_clarification_turns=0,
        )
    assert exc_info.value.reasoning_steps == ["confused thinking"]
    assert exc_info.value.conversation_id == "conv-1"
    assert exc_info.value.response_id == "resp-2"
    assert len(exc_info.value.run_latencies_s) == exc_info.value.runs_effective == 1
    assert exc_info.value.detail == {
        "mode": "legacy",
        "full_skill_coverage": False,
        "conversation_success": False,
        "context_success": False,
        "context_kept_rate": None,
        "turns_before_first_break": 0,
        "lost_context_clarifications": 0,
        "stalled_turns": 1,
        "total_clarification_turns": 0,
        "max_clarification_turns": 0,
        "judge_model": None,
        "turns": [
            {
                "turn_id": "t1",
                "expected_skill": "visualization",
                "skill_routing": False,
                "output_present": False,
                "output_correct": None,
                "activated_skills": ["other_skill"],
                "active_skills": ["other_skill"],
                # Output never appeared and the clarification budget ran out -- the turn is
                # not a refusal, which skill_routing/output_present alone cannot show.
                "exit_reason": "budget_exhausted",
                "clarification_turns_used": 0,
                "mismatches": [],
                "clarifications": [
                    {
                        "kind": "no_action",
                        "agent_message": "Here is something else",
                        "lost_context": None,
                        "reasoning": "",
                        "judge_error": None,
                        "judge_input": "",
                        "reply": "",
                    }
                ],
                "depends_on": [],
                "context_success": False,
                "failure_reasons": [
                    "no output of the expected type",
                    "ended a reply without the expected output and without asking anything",
                ],
            }
        ],
        "latency_breakdown": [],
        "tool_calls": [],
    }


def test_a_chat_error_ends_only_its_own_turn_and_is_recorded():
    """A chat fault used to escape the whole conversation, discarding the turns already done.

    t1 completes; t2's chat call fails. t1's result must survive, and t2 must be reported as
    an infrastructure fault -- both exit_reason and no_error say so, so it is not counted as
    the agent failing to produce output.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        ChatError("stream died"),
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )

    assert len(result.turn_results) == 2
    assert result.turn_results[0].exit_reason is LoopExit.SUCCESS
    assert result.turn_results[0].output_present is True

    assert result.turn_results[1].exit_reason is LoopExit.CHAT_ERROR
    assert result.turn_results[1].output_present is False
    # no_error used to be hardcoded True on the reasoning that a chat fault would have
    # escaped before reaching here. Now that it is caught, it has to read the exit back.
    assert result.turn_results[1].no_error is False
    assert result.turn_results[1].skill_success is False


def test_a_partial_result_joins_the_shared_timeline_like_any_other_turn():
    """What the stream delivered before it died is still the turn's work.

    Each turn's SSE stream times from ~0 and indexes from 0, so a late turn's events have to
    be rebased before they can be merged. The success path does that; the ChatError branch
    used to extend the conversation lists with the raw partial, which put a second-turn tool
    call at call_ts 0.5 alongside the first turn's -- `timeline_detail` then reported two
    turns overlapping, with duplicate indexes. Its reasoning steps were dropped from
    total_steps for the same reason.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"

    first = _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")])
    first.turn_wall_clock_sec = 12.0
    first.reasoning_step_count = 2

    partial = ChatResult.model_validate(
        {
            "textResponse": "",
            "toolCallEvents": [
                {"functionName": "create_metric", "functionArguments": "{}", "call_ts": 0.5, "index": 0}
            ],
            "reasoningStepCount": 3,
            "streamEnded": False,
        }
    )
    mock_client.send_message.side_effect = [first, ChatError("stream died", partial_result=partial)]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )

    assert result.turn_results[1].exit_reason is LoopExit.CHAT_ERROR
    # Shifted by the first turn's wall clock, and indexed past the first turn's two calls.
    shifted = [tc for tc in result.tool_call_events if tc.call_ts is not None]
    assert [tc.call_ts for tc in shifted] == [12.5]
    assert [tc.index for tc in shifted] == [2]
    # The steps were taken, so they count.
    assert result.total_steps == 5


def test_an_agent_timeout_ends_its_turn_with_its_own_exit_and_still_reads_as_an_error():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        TurnTimeoutError("agent exceeded the 60s turn budget"),
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )

    assert result.turn_results[0].exit_reason is LoopExit.SUCCESS
    assert result.turn_results[1].exit_reason is LoopExit.AGENT_TIMEOUT
    # The turn's no_error reads exactly as it did when a timeout was recorded as CHAT_ERROR.
    assert result.turn_results[1].no_error is False
    assert result.turn_results[1].output_present is False


def test_a_non_chat_exception_still_propagates():
    """Only chat faults are absorbed. A programming error must not be relabelled CHAT_ERROR."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [
        _metric_turn_result([_skills_tc("metric"), _create_metric_tc("m1")]),
        TypeError("a real bug"),
    ]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        pytest.raises(TypeError),
    ):
        run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_two_metric_turn_fixture(),
        )


def test_run_agentic_conversation_sums_the_reasoning_steps_of_every_turn():
    """QA-29110: the effort comparison reads `steps`. A clarification round is part of the
    work the effort setting changes, so its steps count with the rest."""
    proposal_turn = ChatResult.model_validate(
        {
            "text_response": None,
            "alertProposals": [{"cta": "Should I create this alert?", "recipients": [{"email": "a@b.com"}]}],
            "reasoningStepCount": 2,
            "toolCallEvents": [
                {"functionName": "set_skills", "functionArguments": '{"skills": ["alert"]}', "result": None},
                {"functionName": "prepare_metric_alert_proposal", "functionArguments": "{}", "result": None},
            ],
        }
    )
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "reasoningStepCount": 3,
            "toolCallEvents": [
                {"functionName": "create_metric_alert", "functionArguments": "{}", "result": '{"id": "alert-1"}'}
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [proposal_turn, created_turn]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch(
            "gooddata_eval.core.agentic.conversation._get_sim_user_response",
            return_value="Yes, please create it.",
        ),
    ):
        result = run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_alert_turn_fixture(),
        )

    assert result.total_steps == 5
    assert result.total_clarification_turns == 1


def test_conversation_writes_the_turn_step_and_clarification_counts_to_langfuse():
    """`turns` is not the clarification count: it is one per fixture turn plus every
    simulated-user round, so a test has to pin the sum rather than either half."""
    proposal_turn = ChatResult.model_validate(
        {
            "text_response": None,
            "alertProposals": [{"cta": "Should I create this alert?", "recipients": [{"email": "a@b.com"}]}],
            "reasoningStepCount": 2,
            "toolCallEvents": [
                {"functionName": "set_skills", "functionArguments": '{"skills": ["alert"]}', "result": None},
                {"functionName": "prepare_metric_alert_proposal", "functionArguments": "{}", "result": None},
            ],
        }
    )
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "reasoningStepCount": 3,
            "toolCallEvents": [
                {"functionName": "create_metric_alert", "functionArguments": "{}", "result": '{"id": "alert-1"}'}
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [proposal_turn, created_turn]
    captured = {}

    def _capture(_submit, _identity, **kwargs):
        captured["write_scores"] = kwargs["write_scores"]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation.submit_trace_scoring", _capture),
        patch(
            "gooddata_eval.core.agentic.conversation._get_sim_user_response",
            return_value="Yes, please create it.",
        ),
    ):
        evaluate_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=_alert_turn_fixture(),
            langfuse=MagicMock(),
            dataset_item_id="item-1",
        )

    ctx = MagicMock()
    captured["write_scores"](ctx)
    scores = {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}

    assert scores["clarification_turns"] == 1
    assert scores["turns"] == 2  # 1 fixture turn + 1 clarification round
    assert scores["steps"] == 5


def _viz(
    metric: str = "metric/gross_margin_percent",
    dim: str = "label/dim_store.store_format",
    filters: dict | None = None,
    sort: list[dict] | None = None,
) -> dict:
    query: dict = {"fields": {"m": {"using": metric}, "d": {"using": dim}}, "filter_by": filters or {}}
    if sort:
        query["sort_by"] = sort
    return {"type": "bar_chart", "query": query, "metrics": ["m"], "view_by": ["d"]}


_EXPRESS = {
    "f": {"type": "attribute_filter", "using": "label/dim_store.store_format", "state": {"include": ["Express"]}}
}


def _tool(name: str, args: dict | None = None, result: object = None) -> dict:
    return {
        "functionName": name,
        "functionArguments": _json.dumps(args or {}),
        "result": _json.dumps(result) if result is not None else None,
    }


def _result(
    text: str | None = "Done", viz: dict | None = None, tools: list[dict] | None = None, **extra: object
) -> ChatResult:
    payload: dict = {"textResponse": text, "toolCallEvents": tools or []}
    if viz is not None:
        payload["createdVisualizations"] = {"objects": [viz]}
    payload.update(extra)
    return ChatResult.model_validate(payload)


def _viz_turn(turn_id: str = "t1", expected: dict | None = None, **kw: object) -> TurnDefinition:
    return TurnDefinition(
        turn_id=turn_id,
        message=kw.pop("message", "chart it"),
        expected_skill="visualization",
        expected_output={"visualization": expected} if expected is not None else None,
        **kw,
    )


def test_output_correct_reads_the_wrapped_visualization_and_passes_an_identical_chart() -> None:
    ok, diff = _check_output_correct(_viz_turn(expected=_viz(filters=_EXPRESS)), _result(viz=_viz(filters=_EXPRESS)))
    assert (ok, diff) == (True, [])


def test_output_correct_fails_a_chart_that_dropped_an_established_filter() -> None:
    ok, diff = _check_output_correct(_viz_turn(expected=_viz(filters=_EXPRESS)), _result(viz=_viz()))
    assert ok is False
    assert any(d.startswith("attribute filters") for d in diff)


def test_output_correct_fails_a_filter_nobody_asked_for() -> None:
    ok, diff = _check_output_correct(_viz_turn(expected=_viz()), _result(viz=_viz(filters=_EXPRESS)))
    assert ok is False
    assert any(d.startswith("attribute filters") for d in diff)


def test_output_correct_fails_a_different_metric() -> None:
    ok, diff = _check_output_correct(_viz_turn(expected=_viz()), _result(viz=_viz(metric="metric/units_sold")))
    assert ok is False
    assert diff[0].startswith("metrics")


def test_output_correct_accepts_any_listed_alternative() -> None:
    turn = _viz_turn(expected=_viz(filters=_EXPRESS), expected_output_alternatives=[{"visualization": _viz()}])
    assert _check_output_correct(turn, _result(viz=_viz()))[0] is True


def test_output_correct_checks_sort_only_when_expected_states_it() -> None:
    sort = [{"type": "metric_sort", "direction": "DESC", "metrics": ["m"]}]
    assert _check_output_correct(_viz_turn(expected=_viz()), _result(viz=_viz(sort=sort)))[0] is True
    ok, diff = _check_output_correct(_viz_turn(expected=_viz(sort=sort)), _result(viz=_viz()))
    assert ok is False
    assert diff[0].startswith("sort")


def test_output_correct_sort_without_a_direction_matches_either_direction() -> None:
    by_units = [{"type": "metric_sort", "metrics": ["m"]}]
    asc = [{"type": "metric_sort", "direction": "ASC", "metrics": ["m"]}]
    assert _check_output_correct(_viz_turn(expected=_viz(sort=by_units)), _result(viz=_viz(sort=asc)))[0] is True
    desc = [{"type": "metric_sort", "direction": "DESC", "metrics": ["m"]}]
    assert _check_output_correct(_viz_turn(expected=_viz(sort=desc)), _result(viz=_viz(sort=asc)))[0] is False


def test_output_correct_is_unknown_when_nothing_is_expected() -> None:
    assert _check_output_correct(_viz_turn(), _result(viz=_viz())) == (None, [])


def test_output_correct_compares_tool_arguments_across_the_turn() -> None:
    turn = TurnDefinition(
        turn_id="a",
        message="alert me",
        expected_skill="alert",
        expected_output_type="tool_call",
        expected_tool_name="create_metric_alert",
        expected_tool_args={"metric_id": "units_sold", "threshold": 25},
    )
    call = ToolCallEvent.model_validate(_tool("create_metric_alert", {"metric_id": "units_sold", "threshold": 25}))
    wrong = ToolCallEvent.model_validate(_tool("create_metric_alert", {"metric_id": "units_sold", "threshold": 250}))
    assert _check_output_correct(turn, _result(), [call])[0] is True
    assert _check_output_correct(turn, _result(), [wrong])[0] is False


def test_output_correct_compares_maql_for_a_metric_turn() -> None:
    turn = TurnDefinition(
        turn_id="m",
        message="make it",
        expected_skill="metric",
        expected_output_type="metric",
        expected_output={"maql": "SELECT {metric/a} / {metric/b}"},
    )
    good = ToolCallEvent.model_validate(
        _tool("create_metric", result={"data": {"metric_id": "x", "maql": "SELECT {metric/a}/{metric/b}"}})
    )
    bad = ToolCallEvent.model_validate(
        _tool("create_metric", result={"data": {"metric_id": "x", "maql": "SELECT {metric/a}"}})
    )
    assert _check_output_correct(turn, _result(), [good])[0] is True
    assert _check_output_correct(turn, _result(), [bad])[0] is False


@pytest.mark.parametrize(
    ("result", "kind"),
    [
        (_result(text="Formula: SELECT 1. Should I create this metric?"), "confirmation"),
        (_result(text=None, alertProposals=[{"cta": "Create?"}]), "confirmation"),
        (_result(text="Should I retry with this corrected formula?"), "confirmation"),
        (_result(text="Do you want me to try again with the corrected formula?"), "confirmation"),
        (_result(text="Would you like me to try it again?"), "confirmation"),
        (_result(text="Shall I resubmit it?"), "confirmation"),
        (_result(text="Shall I try this again?"), "confirmation"),
        (_result(text="Should I address revenue or margin first?"), "question"),
        (_result(text="Should I retry with the corrected formula or keep the original?"), "question"),
        (
            _result(text='Should I retry with `SELECT SUM({fact/x}) WHERE {label/a} = "A" OR {label/b} = "B"`?'),
            "confirmation",
        ),
        (_result(text="Should I retry with {label/customer.region} or {label/region}?"), "question"),
        (_result(text="Should I retry with a 2.5 threshold or a 3.0 one?"), "question"),
        (_result(text="The create failed. Should I retry? Or adjust the formula first?"), "question"),
        (_result(text="Should I retry? Alternatively, should I adjust the formula first?"), "question"),
        (_result(text="Should I retry with select sum(units) where status = 'Processed or Shipped'?"), "confirmation"),
        (_result(text="Should I retry with today's data or last week's?"), "question"),
        (_result(text="The create failed. Should I retry? The formula is fixed."), "confirmation"),
        (_result(text="Should I retry with this corrected formula, or would you like to adjust it?"), "confirmation"),
        (_result(text="Should I retry, or not?"), "confirmation"),
        (_result(text="Should I retry? Or is there anything else to change first?"), "confirmation"),
        (_result(text="Should I try once more?"), "confirmation"),
        (
            _result(text='Should I retry with SELECT SUM({fact/x}) WHERE {label/a} = "A" OR {label/b} = "B"?'),
            "confirmation",
        ),
        (_result(text='Should I retry with {label/status} = "Processed or Shipped"?'), "confirmation"),
        (_result(text="Should I retry, or would you like me to adjust the formula first?"), "question"),
        (_result(text="Would you like me to add a region filter?"), "question"),
        (_result(text="Which one should I use?"), "question"),
        (_result(text="Should I use gross or net revenue?"), "question"),
        (_result(text="Which revenue metric do you mean?"), "question"),
        (_result(text="Please select one of the five options by number, name, or ID."), "question"),
        (_result(text="Reply with the number of the dashboard to use."), "question"),
        (_result(text="Let me check what that maps to."), "no_action"),
        (_result(text=None), "no_action"),
        (_result(text="Pick one", unhandledParts=[{"type": "clarifyingQuestions"}]), "question"),
    ],
)
def test_classify_reply(result: ChatResult, kind: str) -> None:
    assert classify_reply(result, result.text_response or render_answer_text(result)) == kind


def test_resolve_conversation_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GD_EVAL_CONVERSATION_MODE", raising=False)
    assert resolve_conversation_mode() == "legacy"
    monkeypatch.setenv("GD_EVAL_CONVERSATION_MODE", "context")
    assert resolve_conversation_mode() == "context"
    assert resolve_conversation_mode("legacy") == "legacy"
    with pytest.raises(ValueError, match="legacy"):
        resolve_conversation_mode("strict")


class _FakeJudge:
    """Grades every question with a fixed verdict and records what it was shown."""

    model_name = "fake-judge"

    def __init__(self, lost_context: bool | None) -> None:
        self.lost_context = lost_context
        self.calls: list[tuple[str, str, str]] = []

    def judge(self, history: str, latest: str, question: str) -> ClarificationVerdict:
        self.calls.append((history, latest, question))
        return ClarificationVerdict(lost_context=self.lost_context, reasoning="because")


_SKILLS = _tool("set_skills", {"skill_names": ["visualization"]})


def _run(
    replies: list, turns: list[TurnDefinition], mode: str = "context", judge: _FakeJudge | None = None, **kw: object
) -> tuple[ConversationResult, MagicMock]:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    # Text messages and clarifying answers take their replies from the one queue, in call order.
    queue = iter(replies)

    def _next_reply(*_args: object, **_kwargs: object) -> ChatResult:
        reply = next(queue)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    client.send_message.side_effect = _next_reply
    client.send_clarifying_answers.side_effect = _next_reply
    fixture = ConversationFixture(id="c", expected_skills=["visualization"], turns=turns)
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client) as client_cls,
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        result = run_agentic_conversation(
            host="h", token="t", workspace_id="ws", fixture=fixture, mode=mode, clarification_judge=judge, **kw
        )
    client.constructor_call = client_cls.call_args
    return result, client


def test_context_mode_fails_a_turn_that_asks_for_what_the_conversation_established() -> None:
    turns = [
        _viz_turn("t1", expected=_viz()),
        _viz_turn("t2", expected=_viz(filters=_EXPRESS), message="its margin?", depends_on=["t1"]),
    ]
    judge = _FakeJudge(lost_context=True)
    with patch(
        "gooddata_eval.core.agentic.conversation.reply_restating", return_value="As I said earlier, Express."
    ) as restate:
        result, client = _run(
            [
                _result(viz=_viz(), tools=[_SKILLS]),
                _result(text="Which store format do you mean?"),
                _result(viz=_viz(filters=_EXPRESS)),
            ],
            turns,
            judge=judge,
        )
    t2 = result.turn_results[1]
    assert t2.skill_success is True  # the legacy verdict still passes it
    assert t2.lost_context is True
    assert t2.context_success is False
    assert "asked for information the conversation already established" in t2.failure_reasons()
    assert result.conversation_success is True
    assert result.context_success is False
    assert result.context_kept_rate == 0.0
    assert result.turns_before_first_break == 1
    assert result.lost_context_clarifications == 1
    restate.assert_called_once()
    assert client.send_message.call_args_list[2].args[1] == "As I said earlier, Express."
    history, latest, question = judge.calls[0]
    assert "chart it" in history
    assert latest == "its margin?"
    assert "its margin?" in t2.clarifications[0].judge_input
    assert question == "Which store format do you mean?"


def test_context_mode_sends_the_set_answer_to_a_legitimate_question() -> None:
    turns = [_viz_turn("t1", expected=_viz(), message="revenue by format", set_answers=["Gross Margin Percent."])]
    result, client = _run(
        [_result(text="Which metric do you mean?"), _result(viz=_viz(), tools=[_SKILLS])],
        turns,
        judge=_FakeJudge(lost_context=False),
    )
    assert client.send_message.call_args_list[1].args[1] == "Gross Margin Percent."
    assert result.turn_results[0].context_success is True
    assert result.turn_results[0].clarifications[0].reply == "Gross Margin Percent."


def test_context_mode_answers_a_confirmation_with_yes_and_does_not_count_it_against_the_turn() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    judge = _FakeJudge(lost_context=True)
    result, client = _run(
        [_result(text="Should I create this chart?"), _result(viz=_viz(), tools=[_SKILLS])], turns, judge=judge
    )
    assert client.send_message.call_args_list[1].args[1] == CONFIRMATION_REPLY
    assert judge.calls == []
    assert result.turn_results[0].context_success is True


def test_context_mode_approves_a_retry_after_a_rejected_metric_without_restating_its_formula() -> None:
    maql = (
        'SELECT (SELECT SUM({fact/order_unit_quantity}) WHERE {label/order_status} = "Processed") / {metric/net_orders}'
    )
    rejected = 'SELECT SUM({fact/order_unit_quantity}) WHERE {label/order_status} = "Processed" / {metric/net_orders}'
    turns = [
        TurnDefinition(
            turn_id="create_metric",
            message="Create a metric named Units Per Transaction",
            expected_skill="metric",
            expected_output_type="metric",
            expected_output={"maql": maql},
        )
    ]
    skills = _tool("set_skills", {"skill_names": ["metric"]})
    failed = _tool("create_metric", {"maql": rejected}, {"data": {"isError": True, "error": {"text": "MAQL error"}}})
    created = _tool("create_metric", {"maql": maql}, {"data": {"metric_id": "units_per_transaction", "maql": maql}})
    judge = _FakeJudge(lost_context=True)
    with patch("gooddata_eval.core.agentic.conversation.reply_restating", return_value=rejected) as restate:
        result, client = _run(
            [
                _result(text=f"Formula: `{rejected}`\n\nShould I create this metric?", tools=[skills]),
                _result(
                    text=f"The first attempt was rejected. Formula: `{maql}`\n\n"
                    "Should I retry with this corrected formula?",
                    tools=[failed],
                ),
                _result(text="Created.", tools=[created]),
            ],
            turns,
            judge=judge,
        )
    sent = [c.args[1] for c in client.send_message.call_args_list]
    assert sent[1:] == [CONFIRMATION_REPLY, CONFIRMATION_REPLY]
    assert not any("SELECT" in m or "{fact/" in m for m in sent)
    restate.assert_not_called()
    assert judge.calls == []
    turn = result.turn_results[0]
    assert turn.lost_context is False
    assert turn.stalled is False
    assert turn.output_correct is True


def test_context_mode_records_an_iteration_limit_as_a_stall_and_nudges() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    incomplete = TurnIncompleteError("SSE error 502", status_code=502, reason="max_iterations")
    result, client = _run([incomplete, _result(viz=_viz(), tools=[_SKILLS])], turns, judge=_FakeJudge(False))
    turn = result.turn_results[0]
    assert client.send_message.call_args_list[1].args[1] == NUDGE_MESSAGE
    assert turn.output_present is True
    assert turn.stalled is True
    assert turn.context_success is False
    assert result.stalled_turns == 1


def test_context_mode_never_primes_the_simulated_user_with_the_expected_output() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    with patch("gooddata_eval.core.agentic.conversation._get_sim_user_response") as legacy_sim:
        _run([_result(text="Which metric?"), _result(viz=_viz(), tools=[_SKILLS])], turns, judge=_FakeJudge(False))
    legacy_sim.assert_not_called()


def test_legacy_mode_keeps_the_primed_simulated_user_and_the_legacy_verdict() -> None:
    turns = [_viz_turn("t1", expected=_viz(filters=_EXPRESS))]
    with patch("gooddata_eval.core.agentic.conversation._get_sim_user_response", return_value="Express") as sim:
        result, _ = _run(
            [_result(text="Which format?"), _result(viz=_viz(), tools=[_SKILLS])],
            turns,
            mode="legacy",
            judge=_FakeJudge(False),
        )
    sim.assert_called_once()
    assert result.conversation_success is True  # legacy ignores the dropped filter
    assert result.context_success is False  # ...which context mode reports
    assert result.turn_results[0].output_correct is False


def test_context_kept_rate_is_over_labelled_turns_only() -> None:
    turns = [
        _viz_turn("t1", expected=_viz()),
        _viz_turn("t2", expected=_viz(), depends_on=["t1"]),
        _viz_turn("t3", expected=_viz(filters=_EXPRESS)),
    ]
    good = _result(viz=_viz(), tools=[_SKILLS])
    result, _ = _run([good, good, good], turns, judge=_FakeJudge(False))
    # t3 fails but is not labelled context-dependent, so the rate is t2 alone.
    assert result.context_kept_rate == 1.0
    assert result.turns_before_first_break == 2
    assert result.context_success is False


def test_fresh_conversation_per_turn_gives_every_turn_an_empty_history() -> None:
    turns = [_viz_turn("t1", expected=_viz()), _viz_turn("t2", expected=_viz())]
    good = _result(viz=_viz(), tools=[_SKILLS])
    _, client = _run([good, good], turns, judge=_FakeJudge(False), fresh_conversation_per_turn=True)
    assert client.create_conversation.call_count == 2
    assert client.delete_conversation.call_count == 2


def test_cleanup_deletes_created_metrics_and_alerts_but_keeps_a_metric_updated_in_place() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    tools = [
        _SKILLS,
        _tool("create_metric", result={"data": {"metric_id": "new_one", "maql": "SELECT 1", "created_new": True}}),
        _tool("create_metric", result={"data": {"metric_id": "old_one", "maql": "SELECT 2", "created_new": False}}),
        _tool("create_metric_alert", result={"id": "alert-1"}),
    ]
    with (
        patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric,
        patch("gooddata_eval.core.agentic.conversation._delete_alert") as del_alert,
    ):
        _run([_result(viz=_viz(), tools=tools)], turns, judge=_FakeJudge(False))
    assert [c.args[2] for c in del_metric.call_args_list] == ["new_one"]
    assert [c.args[2] for c in del_alert.call_args_list] == ["alert-1"]


def test_cleanup_still_runs_for_a_metric_created_before_the_stream_died() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    partial = _result(tools=[_tool("create_metric", result={"data": {"metric_id": "orphan", "maql": "SELECT 1"}})])
    # No pytest.raises: a chat fault now ends its own turn and is recorded as
    # LoopExit.CHAT_ERROR rather than discarding the turns that already completed. What this
    # test is actually about -- the metric created before the stream died still gets deleted
    # -- is unchanged, and is what the assertion below pins.
    with patch("gooddata_eval.core.agentic.conversation._delete_metric") as del_metric:
        _run([ChatError_("stream died", partial_result=partial)], turns, judge=_FakeJudge(False))
    assert [c.args[2] for c in del_metric.call_args_list] == ["orphan"]


def test_context_mode_pushes_a_stalled_turn_once_then_ends_it() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    stall = _result(text="Let me look into that.")
    result, client = _run([stall, stall, stall], turns, judge=_FakeJudge(False))
    assert client.send_message.call_count == 2
    assert [c.kind for c in result.turn_results[0].clarifications] == ["no_action", "no_action"]
    assert result.turn_results[0].context_success is False


@pytest.mark.parametrize(("mode", "gate"), [("legacy", True), ("context", False)])
def test_scores_carry_both_verdicts_and_gate_on_the_mode(mode: str, gate: bool) -> None:
    """A turn that shows the chart but drops an established filter: legacy passes it, context does not."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_result(viz=_viz(), tools=[_SKILLS])]
    fixture = ConversationFixture(
        id="c", expected_skills=["visualization"], turns=[_viz_turn("t1", expected=_viz(filters=_EXPRESS))]
    )
    captured: dict = {}

    def _capture(_submit: object, _identity: object, **kwargs: object) -> None:
        captured["write_scores"] = kwargs["write_scores"]

    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation.submit_trace_scoring", _capture),
    ):
        try:
            evaluate_agentic_conversation(
                host="h",
                token="t",
                workspace_id="ws",
                fixture=fixture,
                langfuse=MagicMock(),
                dataset_item_id="item-1",
                mode=mode,
                clarification_judge=_FakeJudge(False),
            )
            raised = False
        except ConversationAssertionError:
            raised = True
    assert raised is not gate

    ctx = MagicMock()
    captured["write_scores"](ctx)
    scores = {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}
    assert scores["conversation_success"] == 1.0
    assert scores["context_success"] == 0.0
    assert scores["gate_passed"] is gate
    assert scores["turns_before_first_break"] == 0


def test_output_correct_treats_an_end_date_after_today_as_today() -> None:
    """ "2025 and 2026 so far": the year end and today select the same data."""
    so_far = {
        "f": {"type": "date_filter", "using": "dataset/transaction_date", "from": "2025-01-01", "to": "2026-12-31"}
    }
    today = {
        "f": {"type": "date_filter", "using": "dataset/transaction_date", "from": "2025-01-01", "to": "2026-09-30"}
    }
    earlier = {
        "f": {"type": "date_filter", "using": "dataset/transaction_date", "from": "2025-01-01", "to": "2026-06-30"}
    }
    with patch("gooddata_eval.core.agentic.conversation.date") as fake_date:
        fake_date.today.return_value = date(2026, 9, 30)
        assert _check_output_correct(_viz_turn(expected=_viz(filters=so_far)), _result(viz=_viz(filters=today)))[0]
        assert not _check_output_correct(_viz_turn(expected=_viz(filters=so_far)), _result(viz=_viz(filters=earlier)))[
            0
        ]


def _llm_returning(body: str) -> _ClarificationLLM:
    llm = _ClarificationLLM.__new__(_ClarificationLLM)
    llm.model = "fake"
    llm._system_prompt = ""
    choice = MagicMock()
    choice.message.content = body
    llm._create_completion = lambda messages: MagicMock(choices=[choice])
    return llm


def test_clarification_llm_reads_the_named_boolean() -> None:
    assert _llm_returning('{"already_in_conversation": true, "reasoning": "t2 said so"}').already_in_conversation(
        "p"
    ) == (True, "t2 said so")
    assert (
        _llm_returning('{"already_in_conversation": false, "reasoning": "no"}').already_in_conversation("p")[0] is False
    )


@pytest.mark.parametrize("body", ['{"score": 0}', '{"already_in_conversation": "yes"}', "not json", ""])
def test_clarification_llm_refuses_anything_but_a_boolean_verdict(body: str) -> None:
    with pytest.raises(JudgeResponseError):
        _llm_returning(body).already_in_conversation("p")


def test_judge_prompt_marks_an_empty_history() -> None:
    assert "CONVERSATION BEFORE:\n(empty)" in judge_prompt("", "Sort it", "By what?")


def test_context_mode_restates_at_most_once_per_turn() -> None:
    turns = [_viz_turn("t1", expected=_viz(), set_answers=["Gross Margin Percent."])]
    with patch(
        "gooddata_eval.core.agentic.conversation.reply_restating", return_value="As I said earlier, X."
    ) as restate:
        _, client = _run(
            [_result(text="Which one?"), _result(text="Which one, again?"), _result(viz=_viz(), tools=[_SKILLS])],
            turns,
            judge=_FakeJudge(lost_context=True),
        )
    restate.assert_called_once()
    assert client.send_message.call_args_list[2].args[1] == "Gross Margin Percent."


def test_output_correct_treats_a_single_value_in_as_equals() -> None:
    turn = TurnDefinition(
        turn_id="m",
        message="make it",
        expected_skill="metric",
        expected_output_type="metric",
        expected_output={"maql": 'SELECT {metric/a} WHERE {label/b} = "Digital"'},
    )
    same = ToolCallEvent.model_validate(
        _tool(
            "create_metric",
            result={"data": {"metric_id": "x", "maql": 'SELECT {metric/a} WHERE {label/b} IN ("Digital")'}},
        )
    )
    two = ToolCallEvent.model_validate(
        _tool(
            "create_metric",
            result={"data": {"metric_id": "x", "maql": 'SELECT {metric/a} WHERE {label/b} IN ("Digital", "Online")'}},
        )
    )
    assert _check_output_correct(turn, _result(), [same])[0] is True
    assert _check_output_correct(turn, _result(), [two])[0] is False


def test_an_iteration_limit_after_the_chart_was_made_keeps_the_chart() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    partial = _result(viz=_viz(), tools=[_SKILLS])
    incomplete = TurnIncompleteError("SSE error 502", status_code=502, reason="max_iterations", partial_result=partial)
    result, client = _run([incomplete], turns, judge=_FakeJudge(False))
    turn = result.turn_results[0]
    assert client.send_message.call_count == 1
    assert turn.output_present is True and turn.output_correct is True
    assert turn.stalled is True


def test_a_fresh_conversation_starts_with_no_active_skills() -> None:
    turns = [_viz_turn("t1", expected=_viz()), _viz_turn("t2", expected=_viz())]
    result, _ = _run(
        [_result(viz=_viz(), tools=[_SKILLS]), _result(viz=_viz())],
        turns,
        judge=_FakeJudge(False),
        fresh_conversation_per_turn=True,
    )
    assert result.turn_results[1].skill_routing is False


def test_a_question_on_the_last_allowed_round_is_still_judged() -> None:
    turns = [_viz_turn("t1", expected=_viz())]
    judge = _FakeJudge(lost_context=True)
    result, _ = _run([_result(text="Which chart?")], turns, judge=judge, max_clarification_turns=0)
    assert result.turn_results[0].clarifications[0].lost_context is True
    assert result.lost_context_clarifications == 1


def test_not_in_is_not_rewritten_as_equals() -> None:
    assert "not in" in _canonical_maql('SELECT {metric/a} WHERE {label/b} NOT IN ("x")')
    assert _canonical_maql('SELECT {metric/a} WHERE {label/b} IN ("x")') == _canonical_maql(
        'SELECT {metric/a} WHERE {label/b} = "x"'
    )


def test_the_flat_expected_shape_is_still_checked() -> None:
    turn = TurnDefinition(
        turn_id="t",
        message="m",
        expected_skill="visualization",
        expected_output={"metrics": ["metric/gross_margin_percent"], "dimensions": ["label/dim_store.store_format"]},
    )
    assert _check_output_correct(turn, _result(viz=_viz()))[0] is True
    assert _check_output_correct(turn, _result(viz=_viz(metric="metric/units_sold")))[0] is False


# --- clarification judge -------------------------------------------------------------


def _judge_with(llm: MagicMock) -> ClarificationJudge:
    judge = ClarificationJudge(model="fake")
    judge._llm = llm
    return judge


def test_judge_reads_the_verdict_and_caches_it_per_prompt() -> None:
    llm = MagicMock()
    llm.already_in_conversation.return_value = (True, "t1 named it")
    judge = _judge_with(llm)
    first = judge.judge("USER: chart it", "Add Units Sold", "Which chart?")
    second = judge.judge("USER: chart it", "Add Units Sold", "Which chart?")
    assert first == second == ClarificationVerdict(lost_context=True, reasoning="t1 named it")
    llm.already_in_conversation.assert_called_once()
    judge.judge("", "Add Units Sold", "Which chart?")
    assert llm.already_in_conversation.call_count == 2


def test_an_unreadable_verdict_leaves_the_clarification_unjudged() -> None:
    llm = MagicMock()
    llm.already_in_conversation.side_effect = JudgeResponseError("no boolean")
    verdict = _judge_with(llm).judge("", "x", "y")
    assert verdict.lost_context is None
    assert "no boolean" in verdict.error


def test_a_provider_fault_leaves_clarifications_unjudged_and_is_announced_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    llm = MagicMock()
    llm.already_in_conversation.side_effect = RuntimeError("401 bad key")
    judge = _judge_with(llm)
    assert judge.judge("", "a", "q1").lost_context is None
    assert judge.judge("", "b", "q2").error == "401 bad key"
    assert capsys.readouterr().out.count("left unjudged") == 1


def test_the_judge_needs_no_api_key_until_it_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    judge = ClarificationJudge()
    assert judge.model_name
    assert judge.judge("", "a", "q").error is not None


def test_the_clarification_llm_uses_its_own_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _fake_openai(monkeypatch, MagicMock())
    llm = _ClarificationLLM(model="gpt-4o")
    assert "already_in_conversation" in llm._system_prompt
    assert llm.model == "gpt-4o"


def test_the_clarification_llm_retries_an_empty_body_once() -> None:
    llm = _llm_returning("")
    calls: list[int] = []
    choice = MagicMock()
    choice.message.content = '{"already_in_conversation": false, "reasoning": "r"}'
    bodies = iter([MagicMock(choices=[]), MagicMock(choices=[choice])])
    llm._create_completion = lambda messages: calls.append(1) or next(bodies)
    assert llm.already_in_conversation("p") == (False, "r")
    assert len(calls) == 2


# --- simulated user (context mode) -------------------------------------------------------


def _fake_openai(monkeypatch: pytest.MonkeyPatch, openai_cls: MagicMock) -> MagicMock:
    """Stand in for the optional openai package, whether or not it is installed."""
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=openai_cls))
    return openai_cls


def _openai_returning(content: str | None) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = content
    client = MagicMock()
    client.chat.completions.create.return_value = response
    return MagicMock(return_value=client)


def test_reply_from_facts_without_facts_needs_no_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    openai_cls = _fake_openai(monkeypatch, MagicMock())
    assert reply_from_facts("USER: x", "Which?", []) == NO_ANSWER_REPLY
    openai_cls.assert_not_called()


def test_reply_from_facts_answers_from_the_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    openai_cls = _fake_openai(monkeypatch, _openai_returning("  Sales Order Revenue.  "))
    assert reply_from_facts("USER: revenue by month", "Which revenue?", ["Sales Order Revenue."]) == (
        "Sales Order Revenue."
    )
    prompt = openai_cls.return_value.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    assert "Sales Order Revenue." in prompt and "Which revenue?" in prompt


@pytest.mark.parametrize("failure", ["no_key", "provider_error", "empty_body"])
def test_simulated_user_falls_back_when_the_llm_gives_nothing(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    if failure == "no_key":
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        openai_cls = _openai_returning("unused")
    else:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        openai_cls = _openai_returning(None)
        if failure == "provider_error":
            openai_cls.return_value.chat.completions.create.side_effect = RuntimeError("503")
    _fake_openai(monkeypatch, openai_cls)
    assert reply_from_facts("h", "q", ["fact"]) == NO_ANSWER_REPLY
    assert reply_restating("h", "q").startswith("As I said earlier")


def test_reply_restating_returns_the_llm_restatement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _fake_openai(monkeypatch, _openai_returning("As I said earlier, Express."))
    assert reply_restating("USER: weakest? ASSISTANT: Express", "Which format?") == "As I said earlier, Express."


@pytest.mark.parametrize(
    "llm_reply",
    [
        'As I said earlier, the formula is: `SELECT SUM({fact/units}) WHERE {label/status} = "Processed"`.',
        "Use <metric/net_orders> as the denominator.",
        "As I said earlier, use select sum(units) where status = 'Processed'.",
        "As I said earlier, it is SUM(units) / COUNT(orders).",
        "As I said earlier, it is sum(units) / count(orders).",
        "Use select * from orders.",
        "Run select region, revenue from orders.",
        "As I said earlier: select region from orders where status = 'Processed'.",
    ],
)
def test_simulated_user_never_sends_maql(monkeypatch: pytest.MonkeyPatch, llm_reply: str) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    openai_cls = _fake_openai(monkeypatch, _openai_returning(llm_reply))
    assert reply_restating("h", "Which formula?") == NO_ANSWER_REPLY
    assert reply_from_facts("h", "Which formula?", ["Processed orders only."]) == NO_ANSWER_REPLY
    calls = openai_cls.return_value.chat.completions.create.call_args_list
    assert len(calls) == 2
    for call in calls:
        assert "Never write MAQL" in call.kwargs["messages"][0]["content"]


@pytest.mark.parametrize(
    "llm_reply",
    [
        "Select the first option.",
        "Select the first option from the list.",
        "SELECT the second option.",
        "Count (all) is fine.",
    ],
)
def test_simulated_user_keeps_a_plain_reply_that_mentions_select(
    monkeypatch: pytest.MonkeyPatch, llm_reply: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    _fake_openai(monkeypatch, _openai_returning(llm_reply))
    assert reply_from_facts("h", "Which one?", ["Any is fine."]) == llm_reply


def test_simulated_user_reports_a_missing_openai_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "openai", None)
    assert ctx_mod._chat("s", "u") is None


# --- turn verdict and content-check edges -------------------------------------------------


def test_failure_reasons_name_an_unrun_turn_and_an_inactive_skill() -> None:
    unrun = _turn_result().model_copy(update={"no_error": False})
    assert unrun.failure_reasons()[0] == "turn could not run"
    wrong_skill = _turn_result().model_copy(update={"skill_routing": False})
    assert wrong_skill.failure_reasons() == ["skill 'visualization' not active"]


def test_expected_viz_is_none_for_a_shape_it_cannot_read() -> None:
    assert _expected_viz({"visualization": "not a chart"}) is None
    assert _expected_viz({"visualization": {"query": {"fields": {"m": 1}}}}) is None
    assert _expected_viz({"visualization": {"query": {}}}) is None


def test_mismatches_name_the_dimension_and_the_type() -> None:
    expected = {**_viz(), "type": "line_chart"}
    ok, diff = _check_output_correct(_viz_turn(expected=expected), _result(viz=_viz(dim="label/dim_brand.brand_name")))
    assert ok is False
    assert any(d.startswith("dimensions") for d in diff)
    assert any(d.startswith("type") for d in diff)


_UNBUILDABLE = {"status": "error", "message": "metric/m is not comparable to the dimensionality of label/d"}


def _fallback_result(*, lookup: bool = False, result: object = None) -> ChatResult:
    """A turn answered without a chart part, so the parser fell back to the call's arguments."""
    args: dict = {"visualization": _viz()}
    if lookup:
        args["show_to_user"] = False
    return _result(
        viz={**_viz(), "id": ADHOC_VIZ_ID},
        tools=[_tool("create_adhoc_visualization", args, result if result is not None else {"status": "error"})],
    )


@pytest.mark.parametrize(
    "fallback",
    [_fallback_result(result=_UNBUILDABLE), _fallback_result(lookup=True)],
    ids=["rejected-as-unbuildable", "lookup"],
)
def test_a_rejected_or_lookup_chart_is_no_chart_in_a_conversation_turn(fallback: ChatResult) -> None:
    turn = _viz_turn(expected=_viz())
    assert _check_output_present(turn, fallback) is False
    assert _check_output_correct(turn, fallback) == (False, ["no visualization to compare"])


def test_a_shown_chart_whose_call_failed_otherwise_is_still_scored_in_a_conversation_turn() -> None:
    turn = _viz_turn(expected=_viz())
    fallback = _fallback_result(result={"status": "error", "message": "data source not accessible"})
    assert _check_output_present(turn, fallback) is True
    assert _check_output_correct(turn, fallback) == (True, [])


def test_output_correct_without_anything_to_compare_against() -> None:
    assert _check_output_correct(_viz_turn(expected=_viz()), _result()) == (False, ["no visualization to compare"])
    metric_turn = TurnDefinition(
        turn_id="m",
        message="make it",
        expected_skill="metric",
        expected_output_type="metric",
        expected_output={"maql": "SELECT 1"},
    )
    assert _check_output_correct(metric_turn, _result(), []) == (False, ["no created metric to compare"])
    no_maql = metric_turn.model_copy(update={"expected_output": {"title": "x"}})
    assert _check_output_correct(no_maql, _result(), []) == (None, [])


def test_cleanup_ignores_tool_results_it_cannot_read() -> None:
    unreadable = [
        ToolCallEvent.model_validate(_tool("create_metric", result=["not", "a", "dict"])),
        ToolCallEvent.model_validate(_tool("create_metric", result={"data": {"isError": True}})),
        ToolCallEvent.model_validate(_tool("create_metric_alert", result=["nope"])),
        ToolCallEvent.model_validate(_tool("create_metric_alert", result={"data": {"id": "a-nested"}})),
    ]
    assert _metric_creations(unreadable) == []
    assert _created_alert_ids(unreadable) == ["a-nested"]


def test_fresh_conversation_per_turn_refuses_a_conversation_it_did_not_create() -> None:
    fixture = ConversationFixture(id="c", expected_skills=["visualization"], turns=[_viz_turn("t1")])
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient"),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        pytest.raises(ValueError, match="creates itself"),
    ):
        run_agentic_conversation(
            host="h",
            token="t",
            workspace_id="ws",
            fixture=fixture,
            initial_conversation_id="given",
            fresh_conversation_per_turn=True,
        )


def test_context_kept_rate_is_scored_when_there_are_dependent_turns() -> None:
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.side_effect = [_result(viz=_viz(), tools=[_SKILLS]), _result(viz=_viz())]
    fixture = ConversationFixture(
        id="c",
        expected_skills=["visualization"],
        turns=[_viz_turn("t1", expected=_viz()), _viz_turn("t2", expected=_viz(), depends_on=["t1"])],
    )
    captured: dict = {}
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch(
            "gooddata_eval.core.agentic.conversation.submit_trace_scoring",
            lambda _s, _i, **kw: captured.update(write=kw["write_scores"]),
        ),
    ):
        evaluate_agentic_conversation(
            host="h",
            token="t",
            workspace_id="ws",
            fixture=fixture,
            langfuse=MagicMock(),
            dataset_item_id="i",
            mode="context",
            clarification_judge=_FakeJudge(False),
        )
    ctx = MagicMock()
    captured["write"](ctx)
    scores = {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}
    assert scores["context_kept_rate"] == 1.0
    assert scores["turns_before_first_break"] == 2


_DASHBOARD_A = {"view": {"dashboard": {"id": "dashboard_000", "title": "Sales Performance Overview"}}}
_DASHBOARD_B = {"view": {"dashboard": {"id": "dashboard_025", "title": "Gross Margin Bridge"}}}


def _sent_contexts(client: MagicMock) -> list:
    return [c.kwargs["user_context"] for c in client.send_message.call_args_list]


def test_user_context_sticks_from_the_turn_that_sets_it_until_another_turn_changes_it() -> None:
    turns = [
        _viz_turn("t1", expected=_viz()),
        _viz_turn("t2", expected=_viz(), user_context=_DASHBOARD_B),
        _viz_turn("t3", expected=_viz()),
        _viz_turn("t4", expected=_viz(), user_context=None),
        _viz_turn("t5", expected=_viz()),
    ]
    _, client = _run(
        [_result(viz=_viz(), tools=[_SKILLS]) for _ in turns], turns, mode="legacy", user_context=_DASHBOARD_A
    )
    # t1 inherits the conversation's context, t3 keeps t2's, and an explicit null clears it.
    assert _sent_contexts(client) == [_DASHBOARD_A, _DASHBOARD_B, _DASHBOARD_B, None, None]


def test_user_context_rides_on_the_simulated_users_clarification_replies() -> None:
    """gen-ai treats a message without a context as cleared, so a reply sent bare would answer
    the clarified question with no scope."""
    turns = [_viz_turn("t1", expected=_viz(), user_context=_DASHBOARD_B)]
    with patch("gooddata_eval.core.agentic.conversation._get_sim_user_response", return_value="Go ahead."):
        _, client = _run(
            [_result(text="Which store format do you mean?"), _result(viz=_viz(), tools=[_SKILLS])],
            turns,
            mode="legacy",
            max_clarification_turns=1,
        )
    assert _sent_contexts(client) == [_DASHBOARD_B, _DASHBOARD_B]


def test_a_skipped_turn_still_changes_the_user_context() -> None:
    turns = [
        TurnDefinition(
            turn_id="t1",
            message="chart it",
            expected_skill="visualization",
            expected_output={"metrics": ["metric/$ref:missing.metric_id"]},
            user_context=_DASHBOARD_B,
        ),
        _viz_turn("t2", expected=_viz()),
    ]
    result, client = _run([_result(viz=_viz(), tools=[_SKILLS])], turns, mode="legacy")
    assert result.turn_results[0].mismatches  # t1 never ran
    assert _sent_contexts(client) == [_DASHBOARD_B]


def test_turn_user_context_null_survives_fixture_parsing_as_an_explicit_clear() -> None:
    """An explicit null clears the context while an absent key keeps it, so parsing a
    Langfuse fixture must tell the two apart."""
    fixture = ConversationFixture.model_validate(
        {
            "id": "c",
            "expected_skills": ["visualization"],
            "turns": [
                {"turn_id": "t1", "message": "m", "expected_skill": "visualization", "user_context": None},
                {"turn_id": "t2", "message": "m", "expected_skill": "visualization"},
            ],
        }
    )
    assert "user_context" in fixture.turns[0].model_fields_set
    assert "user_context" not in fixture.turns[1].model_fields_set


def test_the_chat_client_is_built_without_a_user_context() -> None:
    """A per-call None falls back to the client's context, so one bound at construction
    would make a turn's explicit null resend it instead of clearing it."""
    turns = [_viz_turn("t1", expected=_viz(), user_context=None)]
    _, client = _run([_result(viz=_viz(), tools=[_SKILLS])], turns, mode="legacy", user_context=_DASHBOARD_A)
    assert client.constructor_call.kwargs.get("user_context") is None


def test_a_fixture_level_user_context_is_rejected() -> None:
    with pytest.raises(ValueError, match="item metadata or input"):
        ConversationFixture.model_validate(
            {
                "id": "c",
                "expected_skills": ["visualization"],
                "user_context": _DASHBOARD_A,
                "turns": [{"turn_id": "t1", "message": "m", "expected_skill": "visualization"}],
            }
        )


# Clarification expectations: the first reply of a turn, graded against expects_clarification.
# The questionnaire shape is trimmed from a gen-ai reply on the ecommerce_demo eval workspace.


def _questionnaire(*questions: list[str]) -> dict:
    return {
        "type": "clarifyingQuestions",
        "questions": [
            {
                "text": f"Question {i}?",
                "control": {"type": "singleChoice", "options": [{"text": o} for o in options]},
            }
            for i, options in enumerate(questions)
        ],
    }


_RETURNS_CARD = _questionnaire(["{metric/returns}", "{metric/total_returns}"])
_RETURNS_VIZ = _viz(metric="metric/total_returns", dim="label/product_category")


def _card_reply(*questionnaires: dict) -> ChatResult:
    return _result(text="I found two return measures.", tools=[_SKILLS], unhandledParts=list(questionnaires))


def _clarifying_turn(**kw: object) -> TurnDefinition:
    return _viz_turn(
        "t1",
        expected=_RETURNS_VIZ,
        message="Show me returns by product category.",
        set_answers=["Use Total Returns."],
        **kw,
    )


def test_a_turn_without_expects_clarification_is_not_graded_on_its_question() -> None:
    result, _ = _run([_card_reply(_RETURNS_CARD), _result(viz=_RETURNS_VIZ)], [_clarifying_turn()])
    turn = result.turn_results[0]
    assert turn.clarification_correct is None
    assert turn.context_success is True


def test_an_expected_questionnaire_that_is_asked_passes() -> None:
    turn_def = _clarifying_turn(
        expects_clarification=True, expected_clarification_form="questionnaire", max_clarifying_questions=4
    )
    result, client = _run([_card_reply(_RETURNS_CARD), _result(viz=_RETURNS_VIZ)], [turn_def])
    turn = result.turn_results[0]
    assert turn.clarification_correct is True
    assert turn.clarification_mismatches == []
    assert turn.context_success is True
    assert client.send_message.call_args_list[1].args[1] == "Use Total Returns."
    assert turn.detail()["clarification_correct"] is True


def test_an_expected_question_that_is_not_asked_fails_the_turn() -> None:
    result, _ = _run([_result(viz=_RETURNS_VIZ, tools=[_SKILLS])], [_clarifying_turn(expects_clarification=True)])
    turn = result.turn_results[0]
    assert turn.output_correct is True
    assert turn.clarification_correct is False
    assert turn.context_success is False
    assert "expected a clarifying question, but the first reply asked none" in turn.failure_reasons()


def test_a_question_the_request_does_not_need_fails_the_turn() -> None:
    result, _ = _run(
        [_card_reply(_RETURNS_CARD), _result(viz=_RETURNS_VIZ)], [_clarifying_turn(expects_clarification=False)]
    )
    turn = result.turn_results[0]
    assert turn.clarification_correct is False
    assert turn.clarification_mismatches == ["asked a clarifying question (questionnaire) the request does not need"]


def test_a_confirmation_is_not_a_question_the_request_does_not_need() -> None:
    result, _ = _run(
        [_result(text="I will chart Total Returns. Please confirm.", tools=[_SKILLS]), _result(viz=_RETURNS_VIZ)],
        [_clarifying_turn(expects_clarification=False)],
    )
    assert result.turn_results[0].clarification_correct is True


def test_a_prose_question_fails_an_expected_questionnaire() -> None:
    turn_def = _clarifying_turn(expects_clarification=True, expected_clarification_form="questionnaire")
    result, _ = _run(
        [_result(text="Which returns measure do you want?", tools=[_SKILLS]), _result(viz=_RETURNS_VIZ)], [turn_def]
    )
    turn = result.turn_results[0]
    assert turn.clarification_correct is False
    assert turn.clarification_mismatches == ["clarification form: expected questionnaire, got text"]


def test_a_prose_question_passes_an_expected_text_question() -> None:
    turn_def = _clarifying_turn(expects_clarification=True, expected_clarification_form="text")
    result, _ = _run(
        [_result(text="Which time range do you want?", tools=[_SKILLS]), _result(viz=_RETURNS_VIZ)], [turn_def]
    )
    assert result.turn_results[0].clarification_correct is True


def test_more_questions_than_allowed_fail_the_turn() -> None:
    card = _questionnaire(["{metric/returns}", "{metric/total_returns}"], ["Monthly", "Quarterly"])
    turn_def = _clarifying_turn(expects_clarification=True, max_clarifying_questions=1)
    result, _ = _run([_card_reply(card), _result(viz=_RETURNS_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_mismatches == ["asked 2 questions, at most 1 expected"]


def test_an_option_naming_an_object_the_workspace_lacks_fails_grounding() -> None:
    card = _questionnaire(["{metric/total_returns}", "{dashboard/2. Sales}", "Plain text option"])
    known = WorkspaceObjects(refs={"metrics/total_returns", "analyticalDashboards/bf439696"})
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_options_grounded=True)
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=known) as fetch:
        result, _ = _run([_card_reply(card), _result(viz=_RETURNS_VIZ)], [turn_def])
    assert fetch.call_count == 1
    assert fetch.call_args.args[1] == "ws"
    assert result.turn_results[0].clarification_mismatches == [
        "options name objects the workspace does not have: ['dashboard/2. Sales']"
    ]


def _created_metric(metric_id: str) -> dict:
    return _tool("create_metric", result={"metric_id": metric_id, "created_new": True})


def test_grounded_options_pass_and_the_listing_is_read_once_while_the_run_writes_nothing() -> None:
    turns = [
        _clarifying_turn(expects_clarification=True, clarifying_options_grounded=True),
        _viz_turn(
            "t2",
            expected=_RETURNS_VIZ,
            message="Again for returns.",
            set_answers=["Use Total Returns."],
            expects_clarification=True,
            clarifying_options_grounded=True,
        ),
    ]
    known = WorkspaceObjects(refs={"metrics/returns", "metrics/total_returns"})
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=known) as fetch:
        result, _ = _run(
            [
                _card_reply(_RETURNS_CARD),
                _result(viz=_RETURNS_VIZ),
                _card_reply(_RETURNS_CARD),
                _result(viz=_RETURNS_VIZ),
            ],
            turns,
        )
    assert fetch.call_count == 1
    assert [t.clarification_correct for t in result.turn_results] == [True, True]


def test_the_listing_is_read_again_once_the_run_has_created_an_object() -> None:
    turns = [
        _clarifying_turn(expects_clarification=True, clarifying_options_grounded=True),
        _viz_turn(
            "t2",
            expected=_RETURNS_VIZ,
            message="Again for returns.",
            set_answers=["Use Total Returns."],
            expects_clarification=True,
            clarifying_options_grounded=True,
        ),
    ]
    known = WorkspaceObjects(refs={"metrics/returns", "metrics/total_returns"})
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=known) as fetch:
        _run(
            [
                _card_reply(_RETURNS_CARD),
                _result(viz=_RETURNS_VIZ),
                _card_reply(_RETURNS_CARD),
                _result(viz=_RETURNS_VIZ, tools=[_created_metric("return_rate")]),
            ],
            turns,
        )
    assert fetch.call_count == 2


def test_the_listing_is_not_read_for_a_first_reply_without_options() -> None:
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_options_grounded=True)
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects") as fetch:
        result, _ = _run(
            [_result(text="Which returns measure do you want?", tools=[_SKILLS]), _result(viz=_RETURNS_VIZ)],
            [turn_def],
        )
    fetch.assert_not_called()
    assert result.turn_results[0].clarification_mismatches == [
        "the turn checks a questionnaire, but the first reply asked as text"
    ]


@pytest.mark.parametrize(
    "error",
    [ApiException(status=401, reason="Unauthorized"), ProtocolError("connection reset"), ValueError("x")],
    ids=["unauthorized", "connection-reset", "unexpected-body"],
)
def test_an_unreadable_listing_leaves_the_turn_ungraded_rather_than_passed(error: Exception) -> None:
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_options_grounded=True)
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", side_effect=error):
        result, _ = _run([_card_reply(_RETURNS_CARD), _result(viz=_RETURNS_VIZ)], [turn_def])
    turn = result.turn_results[0]
    assert turn.clarification_correct is None
    assert turn.clarification_ungraded is not None
    assert turn.clarification_ungraded.startswith("workspace objects not readable, options left unchecked")
    detail = turn.detail()
    assert detail["clarification_correct"] is None
    assert detail["clarification_ungraded"] == turn.clarification_ungraded


def test_an_unreadable_listing_still_fails_a_check_that_does_not_need_it() -> None:
    turn_def = _clarifying_turn(
        expects_clarification=True, clarifying_options_grounded=True, max_clarifying_questions=1
    )
    card = _questionnaire(["{metric/returns}", "{metric/total_returns}"], ["Monthly", "Quarterly"])
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", side_effect=ValueError("x")):
        result, _ = _run([_card_reply(card), _result(viz=_RETURNS_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_correct is False


@pytest.mark.parametrize(
    ("ref", "known", "grounded"),
    [
        ("metric/total_returns", {"metrics/total_returns"}, True),
        ("attribute/product_category", {"labels/product_category"}, True),
        ("label/date.month", {"attributes/date.month"}, True),
        ("dashboard/bf439696", {"analyticalDashboards/bf439696"}, True),
        ("metric/return_rate", {"metrics/total_returns"}, False),
        ("widget/x", {"metrics/x"}, False),
        # gen-ai's own reference types: a date is a date dataset, a date attribute an attribute.
        ("date/order_date", {"datasets/order_date"}, True),
        ("date_attribute/order_date.month", {"attributes/order_date.month"}, True),
        ("parameter/discount", {"metrics/discount"}, False),
        ("computed_attribute/sales_bucket", set(), True),
    ],
)
def test_ungrounded_refs_accept_each_spelling_of_an_object(ref: str, known: set[str], grounded: bool) -> None:
    assert (ungrounded_refs([ref], known) == []) is grounded


def test_read_first_reply_keeps_the_options_of_each_question_apart() -> None:
    card = _questionnaire(["{metric/returns}", "Returned amount {metric/total_returns}"], ["Monthly", "Weekly"])
    reply = read_first_reply(_result(unhandledParts=[card]), asked_in_text=False)
    assert reply.form == "questionnaire"
    assert reply.question_count == 2
    assert reply.questions == [
        QuestionOptions(refs=["metric/returns", "metric/total_returns"]),
        QuestionOptions(plain=["Monthly", "Weekly"]),
    ]
    assert reply.option_refs == ["metric/returns", "metric/total_returns"]
    assert reply.plain_options == ["Monthly", "Weekly"]


@pytest.mark.parametrize(
    ("text", "asks"),
    [
        ("Did you mean Net Sales or Gross Sales? Please confirm.", True),
        ("Which time range do you want?", True),
        ("I will chart Total Returns. Please confirm.", False),
        ("Should I proceed with Net Sales?", False),
        ("Here is the plan. Shall I create it?", False),
    ],
)
def test_a_question_followed_by_a_confirmation_phrase_still_asks(text: str, asks: bool) -> None:
    assert asks_in_text(_result(text=text), text) is asks


def test_a_prose_choice_with_please_confirm_passes_an_expected_text_question() -> None:
    turn_def = _clarifying_turn(expects_clarification=True, expected_clarification_form="text")
    text = "Did you mean Returns or Total Returns? Please confirm."
    result, _ = _run([_result(text=text, tools=[_SKILLS]), _result(viz=_RETURNS_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_correct is True


def test_read_first_reply_reads_a_reference_type_with_an_underscore() -> None:
    card = _questionnaire(["{date_attribute/order_date.month}", "{date_attribute/ship_date.month}"])
    reply = read_first_reply(_result(unhandledParts=[card]), asked_in_text=False)
    assert reply.option_refs == ["date_attribute/order_date.month", "date_attribute/ship_date.month"]
    assert reply.plain_options == []


def test_clarification_checks_in_legacy_mode_are_refused_before_any_request() -> None:
    with pytest.raises(ValueError, match=r"turns \['t1'\] set expects_clarification, which only context mode grades"):
        _run([], [_clarifying_turn(expects_clarification=True)], mode="legacy")


def test_option_keys_fail_a_question_asked_in_prose() -> None:
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_option_objects=["metric/total_returns"])
    known = WorkspaceObjects(refs={"metrics/total_returns"})
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=known):
        result, _ = _run(
            [_result(text="Do you mean returns or total returns?", tools=[_SKILLS]), _result(viz=_RETURNS_VIZ)],
            [turn_def],
        )
    assert result.turn_results[0].clarification_mismatches == [
        "the turn checks a questionnaire, but the first reply asked as text"
    ]


def test_a_stalled_reply_is_not_the_first_reply_the_question_is_read_from() -> None:
    stall = TurnIncompleteError("SSE error 502", status_code=502, reason="max_iterations")
    turn_def = _clarifying_turn(expects_clarification=True, expected_clarification_form="questionnaire")
    result, _ = _run([stall, _card_reply(_RETURNS_CARD), _result(viz=_RETURNS_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_correct is True


@pytest.mark.parametrize(
    "keys",
    [
        {"expected_clarification_form": "questionnaire"},
        {"max_clarifying_questions": 2},
        {"clarifying_options_grounded": True},
        {"expects_clarification": False, "max_clarifying_questions": 2},
    ],
)
def test_a_clarification_key_without_an_expected_question_is_rejected(keys: dict) -> None:
    with pytest.raises(ValueError, match="need expects_clarification: true"):
        TurnDefinition(turn_id="t1", message="m", expected_skill="visualization", **keys)


def test_a_questionnaire_key_on_a_text_question_is_rejected() -> None:
    with pytest.raises(ValueError, match="read a questionnaire, not text"):
        TurnDefinition(
            turn_id="t1",
            message="m",
            expected_skill="visualization",
            expects_clarification=True,
            expected_clarification_form="text",
            max_clarifying_questions=2,
        )


def test_a_zero_question_cap_is_rejected() -> None:
    with pytest.raises(ValueError):
        TurnDefinition(
            turn_id="t1",
            message="m",
            expected_skill="visualization",
            expects_clarification=True,
            max_clarifying_questions=0,
        )


def test_the_clarification_verdict_is_written_to_langfuse_only_when_stated() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [_card_reply(_RETURNS_CARD), _result(viz=_RETURNS_VIZ)]
    captured: dict = {}

    def _capture(_submit: object, _identity: object, **kwargs: object) -> None:
        captured["write_scores"] = kwargs["write_scores"]

    fixture = ConversationFixture(
        id="c", expected_skills=["visualization"], turns=[_clarifying_turn(expects_clarification=True)]
    )
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch("gooddata_eval.core.agentic.conversation.submit_trace_scoring", _capture),
    ):
        evaluate_agentic_conversation(
            host="h",
            token="t",
            workspace_id="ws",
            fixture=fixture,
            langfuse=MagicMock(),
            dataset_item_id="item-1",
            mode="context",
        )
    ctx = MagicMock()
    captured["write_scores"](ctx)
    scores = {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}
    assert scores["turn_t1_clarification_correct"] == 1.0


def _entities_sdk(pages: dict[tuple[str, int], list | Exception]) -> MagicMock:
    """An sdk whose EntitiesApi serves ``pages``: the objects, or an exception to raise, per (kind, page)."""
    sdk = MagicMock()
    calls: list[tuple[str, int]] = []

    def method(name: str) -> object:
        def list_page(
            workspace_id: str, *, page: int, size: int, _check_return_type: bool, include: list[str] | None = None
        ) -> SimpleNamespace:
            assert (workspace_id, _check_return_type) == ("ws", False)
            assert include == (["attribute"] if name == "labels" else None)
            calls.append((name, page))
            served = pages.get((name, page), [])
            if isinstance(served, Exception):
                raise served
            return SimpleNamespace(data=served, included=[])

        return list_page

    sdk._client.entities_api.configure_mock(
        **{
            f"get_all_entities_{kind}": method(kind)
            for kind in (
                "analytical_dashboards",
                "attributes",
                "datasets",
                "facts",
                "labels",
                "metrics",
                "parameters",
                "visualization_objects",
            )
        }
    )
    sdk.calls = calls
    return sdk


def test_fetch_workspace_objects_pages_each_kind_until_a_short_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gooddata_eval.core.agentic._clarification._PAGE_SIZE", 2)
    metric = lambda i: {"id": i, "attributes": {"title": f"Metric  {i.upper()}"}}  # noqa: E731
    sdk = _entities_sdk(
        {
            ("metrics", 0): [metric("a"), metric("b"), "junk", {"attributes": {"title": "No id"}}],
            ("metrics", 1): [metric("c")],
            ("parameters", 0): NotFoundException(status=404, reason="Not Found"),
            ("visualization_objects", 0): [
                {"id": "v", "attributes": {"title": "V", "content": {"visualizationUrl": "local:donut"}}}
            ],
        }
    )
    objects = fetch_workspace_objects(sdk, "ws")
    assert {r for r in objects.refs if r.startswith("metrics/")} == {"metrics/a", "metrics/b", "metrics/c"}
    assert objects.titles_of("metrics") == {"metric a", "metric b", "metric c"}
    assert objects.chart_types == {"visualizationObjects/v": "donut"}
    assert [p for k, p in sdk.calls if k == "metrics"] == [0, 1]
    assert not any(r.startswith("parameters/") for r in objects.refs)


def test_fetch_workspace_objects_reads_which_attribute_each_label_belongs_to() -> None:
    def label(label_id: str, relationships: object) -> dict[str, object]:
        return {"id": label_id, "attributes": {"title": label_id}, "relationships": relationships}

    sdk = _entities_sdk(
        {
            ("labels", 0): [
                label("customer_name", {"attribute": {"data": {"id": "customer_id", "type": "attribute"}}}),
                label("region", {"attribute": {"data": {"id": "region", "type": "attribute"}}}),
                label("orphan", None),
                label("broken", {"attribute": {"data": None}}),
            ]
        }
    )
    objects = fetch_workspace_objects(sdk, "ws")
    assert objects.label_attributes == {"customer_name": "customer_id", "region": "region"}


def test_fetch_workspace_objects_retries_a_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOODDATA_EVAL_CHAT_INITIAL_BACKOFF_S", "0")
    sdk = _entities_sdk({("metrics", 0): [{"id": "a", "attributes": {"title": "A"}}]})
    list_metrics = sdk._client.entities_api.get_all_entities_metrics
    failures = [ApiException(status=503, reason="Service Unavailable")]

    def flaky(workspace_id: str, **kw: object) -> SimpleNamespace:
        if failures:
            raise failures.pop()
        return list_metrics(workspace_id, **kw)

    sdk._client.entities_api.get_all_entities_metrics = flaky
    assert "metrics/a" in fetch_workspace_objects(sdk, "ws").refs
    assert not failures


def test_fetch_workspace_objects_raises_a_failure_that_is_not_transient() -> None:
    sdk = _entities_sdk({("metrics", 0): ApiException(status=401, reason="Unauthorized")})
    with pytest.raises(ApiException):
        fetch_workspace_objects(sdk, "ws")


# Option checks read only the questions they are about.


def test_an_option_check_ignores_a_question_about_something_else() -> None:
    # Reproduced on ecommerce_demo with gpt-5.6-luna: one questionnaire asking for the measure and the breakdown.
    card = _questionnaire(
        ["{metric/total_sales}", "{metric/net_sales}"],
        ["{attribute/product_category}", "{attribute/product_brand}"],
    )
    known = WorkspaceObjects(
        refs={"metrics/total_sales", "metrics/net_sales", "attributes/product_category", "attributes/product_brand"}
    )
    turn_def = _clarifying_turn(
        expects_clarification=True,
        clarifying_options_grounded=True,
        clarifying_option_objects=["metric/total_sales", "metric/net_sales"],
    )
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=known):
        result, _ = _run([_card_reply(card), _result(viz=_RETURNS_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_correct is True


@pytest.mark.parametrize(
    ("questions", "untitled"),
    [
        ([["Net Sales", "Total Sales"], ["Email", "Slack"], ["2. Sales", "1. Overview"]], []),
        ([["Net Sales", "Gross Margin"], ["Email", "Slack"]], ["Gross Margin"]),
        ([["Email", "Slack"]], ["Email", "Slack"]),
    ],
    ids=["other-questions-left-out", "off-option-in-the-metric-question", "no-question-about-metrics"],
)
def test_a_title_check_reads_the_questions_about_its_kind(questions: list[list[str]], untitled: list[str]) -> None:
    titles = WorkspaceObjects(titles={"metrics/net_sales": "net sales", "metrics/total_sales": "total sales"})
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_option_titles="metric")
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=titles):
        result, _ = _run([_card_reply(_questionnaire(*questions)), _result(viz=_RETURNS_VIZ)], [turn_def])
    expected = [f"options are not the title of a metric of the workspace: {untitled}"] if untitled else []
    assert result.turn_results[0].clarification_mismatches == expected


# Structured answers and what the agent does after a skip.

_SALES_CARD = {
    "type": "clarifyingQuestions",
    "questions": [
        {
            "text": "Which sales measure should the alert monitor?",
            "control": {
                "type": "singleChoice",
                "options": [{"text": "{metric/total_sales}"}, {"text": "{metric/net_sales}"}],
            },
        },
        {
            "text": "Which notification channel should I use?",
            "control": {"type": "singleChoice", "options": [{"text": "HN SMTP"}, {"text": "Default SMTP"}]},
        },
    ],
}
_SALES_VIZ = _viz(metric="metric/net_sales", dim="label/product_category")


def _card(part: dict, item_id: str = "q-item", text: str = "Two sales measures match.") -> ChatResult:
    return _result(text=text, tools=[_SKILLS], unhandledParts=[part], clarifyingQuestionsItemId=item_id)


def _answers_turn(picks: list[dict], **kw: object) -> TurnDefinition:
    return _viz_turn(
        "t1",
        expected=kw.pop("expected", _SALES_VIZ),
        message="Show me sales by product category.",
        expects_clarification=True,
        clarifying_answers=picks,
        **kw,
    )


def test_picks_are_sent_as_clarifying_answers_and_an_unpicked_question_is_skipped() -> None:
    turn_def = _answers_turn([{"option": "metric/net_sales"}])
    result, client = _run([_card(_SALES_CARD), _result(viz=_SALES_VIZ)], [turn_def])
    client.send_clarifying_answers.assert_called_once_with(
        "conv-1",
        "q-item",
        [
            {
                "questionIndex": 0,
                "questionText": "Which sales measure should the alert monitor?",
                "answer": {"type": "singleChoice", "optionIndex": 1, "optionText": "{metric/net_sales}"},
            }
        ],
        user_context=None,
    )
    turn = result.turn_results[0]
    assert turn.clarification_correct is True
    assert turn.context_success is True
    assert turn.clarifications[0].reply == (
        "**Which sales measure should the alert monitor?** {metric/net_sales} "
        "**Which notification channel should I use?** Skipped"
    )


def test_a_pick_can_name_the_option_text_and_its_question() -> None:
    turn_def = _answers_turn([{"option": "default smtp", "question": 1}], expected=_SALES_VIZ)
    _, client = _run([_card(_SALES_CARD), _result(viz=_SALES_VIZ)], [turn_def])
    answers = client.send_clarifying_answers.call_args.args[2]
    assert [(a["questionIndex"], a["answer"]["optionIndex"]) for a in answers] == [(1, 1)]


def test_an_empty_pick_list_skips_every_question() -> None:
    _, client = _run([_card(_SALES_CARD), _result(viz=_SALES_VIZ)], [_answers_turn([])])
    assert client.send_clarifying_answers.call_args.args[2] == []


def test_a_pick_no_questionnaire_offered_fails_the_turn() -> None:
    result, _ = _run(
        [_card(_SALES_CARD), _result(viz=_SALES_VIZ)], [_answers_turn([{"option": "metric/order_amount"}])]
    )
    turn = result.turn_results[0]
    assert turn.clarification_correct is False
    assert "no questionnaire offered the picked option 'metric/order_amount'" in turn.failure_reasons()


def test_a_question_without_a_questionnaire_gets_the_text_answer_and_fails_the_answers_check() -> None:
    turn_def = _answers_turn([{"option": "metric/net_sales"}], set_answers=["Use Net Sales."])
    result, client = _run(
        [_result(text="Which sales measure do you mean?", tools=[_SKILLS]), _result(viz=_SALES_VIZ)], [turn_def]
    )
    client.send_clarifying_answers.assert_not_called()
    assert client.send_message.call_args_list[1].args[1] == "Use Net Sales."
    assert result.turn_results[0].clarification_mismatches == [
        "the turn checks a questionnaire, but the first reply asked as text",
        "clarifying_answers not sent: the first reply asked no questionnaire to answer",
    ]


def test_answers_not_sent_because_the_first_reply_also_delivered_the_output_say_so() -> None:
    reply = _result(
        text="Here is net sales.",
        viz=_SALES_VIZ,
        tools=[_SKILLS],
        unhandledParts=[_SALES_CARD],
        clarifyingQuestionsItemId="q-item",
    )
    result, client = _run([reply], [_answers_turn([{"option": "metric/net_sales"}])])
    client.send_clarifying_answers.assert_not_called()
    assert result.turn_results[0].clarification_mismatches == [
        "clarifying_answers not sent: the first reply delivered the output with its questionnaire, "
        "so nothing waited on the answers"
    ]


def test_answers_not_sent_because_the_budget_ended_the_turn_say_so() -> None:
    result, client = _run(
        [_card(_SALES_CARD)], [_answers_turn([{"option": "metric/net_sales"}])], max_clarification_turns=0
    )
    client.send_clarifying_answers.assert_not_called()
    assert result.turn_results[0].clarification_mismatches == [
        "clarifying_answers not sent: the clarification budget (0) ended the turn before clarifying_answers were sent"
    ]


def test_answers_not_sent_because_the_questionnaire_has_no_item_id_say_so() -> None:
    no_id = _result(text="Two sales measures match.", tools=[_SKILLS], unhandledParts=[_SALES_CARD])
    turn_def = _answers_turn([{"option": "metric/net_sales"}], set_answers=["Use Net Sales."])
    result, client = _run([no_id, _result(viz=_SALES_VIZ)], [turn_def])
    client.send_clarifying_answers.assert_not_called()
    assert result.turn_results[0].clarification_mismatches == [
        "clarifying_answers not sent: the first reply's questionnaire has no itemId to send clarifying_answers to"
    ]


def test_a_lost_context_verdict_on_the_expected_questionnaire_does_not_divert_the_answers() -> None:
    turn_def = _answers_turn([{"option": "metric/net_sales"}])
    result, client = _run(
        [_card(_SALES_CARD), _result(viz=_SALES_VIZ)], [turn_def], judge=_FakeJudge(lost_context=True)
    )
    assert client.send_clarifying_answers.call_args.args[1] == "q-item"
    assert result.turn_results[0].clarification_correct is True


_SALES_TITLES = WorkspaceObjects(
    refs={"metrics/total_sales", "metrics/net_sales"},
    titles={"metrics/total_sales": "total sales", "metrics/net_sales": "net sales"},
)


@pytest.mark.parametrize(
    ("final_text", "named", "fetched"),
    [
        # Named by reference: the titles cannot change the answer, so the workspace is not read.
        ("You skipped the measure, so I used {metric/total_sales}.", True, 0),
        ("I used Default SMTP for the channel and net sales for the rest.", True, 1),
        ("I used Default SMTP for the channel.", False, 1),
        ("Here is the chart.", False, 1),
    ],
)
def test_the_final_reply_must_name_an_option_of_each_skipped_question(
    final_text: str, named: bool, fetched: int
) -> None:
    card = {"type": "clarifyingQuestions", "questions": [_SALES_CARD["questions"][0]]}
    turn_def = _answers_turn(
        [], states_skipped_assumption=True, expected=_viz(metric="metric/total_sales", dim="label/product_category")
    )
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=_SALES_TITLES) as fetch:
        result, _ = _run(
            [
                _card(card),
                _result(text=final_text, viz=_viz(metric="metric/total_sales", dim="label/product_category")),
            ],
            [turn_def],
        )
    assert fetch.call_count == fetched
    turn = result.turn_results[0]
    assert turn.clarification_correct is named
    if not named:
        assert turn.clarification_mismatches == [
            "no reply after the answers names an option of the skipped question "
            "'Which sales measure should the alert monitor?'"
        ]


def test_an_unreadable_workspace_listing_is_named_in_the_skipped_question_failure() -> None:
    card = {"type": "clarifyingQuestions", "questions": [_SALES_CARD["questions"][0]]}
    viz = _viz(metric="metric/total_sales", dim="label/product_category")
    turn_def = _answers_turn([], states_skipped_assumption=True, expected=viz)
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", side_effect=ValueError("down")):
        result, _ = _run([_card(card), _result(text="I used Total Sales.", viz=viz)], [turn_def])
    turn = result.turn_results[0]
    assert turn.clarification_correct is False
    assert turn.clarification_ungraded is None
    assert turn.clarification_mismatches == [
        "no reply after the answers names an option of the skipped question "
        "'Which sales measure should the alert monitor?' (workspace titles not readable: ValueError: down)"
    ]


def test_skipped_options_without_a_reference_do_not_read_the_workspace() -> None:
    card = {"type": "clarifyingQuestions", "questions": [_SALES_CARD["questions"][1]]}
    viz = _viz(metric="metric/total_sales", dim="label/product_category")
    turn_def = _answers_turn([], states_skipped_assumption=True, expected=viz)
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects") as fetch:
        result, _ = _run([_card(card), _result(text="I used Default SMTP.", viz=viz)], [turn_def])
    fetch.assert_not_called()
    assert result.turn_results[0].clarification_correct is True


def test_an_assumption_stated_in_the_reply_that_asks_for_confirmation_counts() -> None:
    card = {"type": "clarifyingQuestions", "questions": [_SALES_CARD["questions"][0]]}
    total_sales = _viz(metric="metric/total_sales", dim="label/product_category")
    turn_def = _answers_turn(
        [],
        set_answers=["Yes, go ahead."],
        states_skipped_assumption=True,
        expects_confirmation_after_answers=True,
        expected=total_sales,
    )
    result, _ = _run(
        [
            _card(card),
            _result(text="I'll assume {metric/total_sales}, OK?", tools=[_SKILLS]),
            _result(text="", viz=total_sales),
        ],
        [turn_def],
    )
    assert result.turn_results[0].clarification_correct is True


def test_asking_a_skipped_question_again_fails_the_turn() -> None:
    reworded = {
        "type": "clarifyingQuestions",
        "questions": [{"text": "Which measure did you mean?", "control": _SALES_CARD["questions"][0]["control"]}],
    }
    turn_def = _answers_turn([], skipped_questions_not_reasked=True)
    result, client = _run([_card(_SALES_CARD), _card(reworded, item_id="q-2"), _result(viz=_SALES_VIZ)], [turn_def])
    assert client.send_clarifying_answers.call_count == 1
    assert result.turn_results[0].clarification_mismatches == [
        "asked the skipped question 'Which sales measure should the alert monitor?' again"
    ]


def test_a_new_question_after_a_skip_is_not_a_reasked_one() -> None:
    other = {
        "type": "clarifyingQuestions",
        "questions": [
            {"text": "Which dashboard?", "control": {"options": [{"text": "1. Overview"}, {"text": "2. Sales"}]}}
        ],
    }
    turn_def = _answers_turn([], skipped_questions_not_reasked=True)
    result, _ = _run([_card(_SALES_CARD), _card(other, item_id="q-2"), _result(viz=_SALES_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_correct is True


@pytest.mark.parametrize(
    ("later_text", "reasked"),
    [("Should I build the chart?", False), ("Include returns?", True)],
)
def test_yes_no_options_count_as_a_reask_only_with_the_same_text(later_text: str, reasked: bool) -> None:
    later = {
        "type": "clarifyingQuestions",
        "questions": [{"text": later_text, "control": {"options": [{"text": "Yes"}, {"text": "No"}]}}],
    }
    mismatches = after_answers_mismatches(
        unmatched_picks=[],
        skipped=[{"index": 0, "text": "Include returns?", "options": ["No", "Yes"]}],
        replies_after=[("question", _result(unhandledParts=[later]), True)],
        states_skipped_assumption=False,
        skipped_questions_not_reasked=True,
        expects_confirmation_after_answers=False,
    )
    assert mismatches == (["asked the skipped question 'Include returns?' again"] if reasked else [])


@pytest.mark.parametrize(
    ("options", "final_text", "named"),
    [
        (["All", "Top 10"], "Overall revenue grew.", False),
        (["All", "Top 10"], "I kept all products.", True),
        (["{metric/net_sales}", "{metric/total_sales}"], "I used {metric/net_sales_ytd}.", False),
        (["{attribute/product_category}", "{attribute/region}"], "Split by {label/product_category}.", True),
    ],
)
def test_a_skipped_option_is_named_only_as_whole_words_or_a_whole_reference(
    options: list[str], final_text: str, named: bool
) -> None:
    mismatches = after_answers_mismatches(
        unmatched_picks=[],
        skipped=[{"index": 0, "text": "Which one?", "options": options}],
        replies_after=[("output", _result(text=final_text), True)],
        states_skipped_assumption=True,
        skipped_questions_not_reasked=False,
        expects_confirmation_after_answers=False,
    )
    assert (mismatches == []) is named


_TITLED = WorkspaceObjects(
    refs={
        "attributes/product_category",
        "attributes/region",
        "attributes/customer_country",
        "metrics/net_sales",
        "metrics/net_sales_goal",
        "datasets/date",
        "visualizationObjects/v1",
        "analyticalDashboards/d1",
        "attributes/net_sales_channel",
        "labels/country_group",
    },
    titles={
        "attributes/product_category": "product category",
        "attributes/region": "region",
        "attributes/customer_country": "customer country",
        "metrics/net_sales": "net sales",
        "metrics/net_sales_goal": "net sales goal",
        "datasets/date": "date",
        "visualizationObjects/v1": "net sales by product category",
        "analyticalDashboards/d1": "net sales overview",
        "attributes/net_sales_channel": "net sales channel",
        "labels/country_group": "country group name",
    },
)
_BREAKDOWN = ["{attribute/product_category}", "{attribute/customer_country}"]
_MEASURE = ["{metric/net_sales}", "{metric/total_sales}"]


@pytest.mark.parametrize(
    ("final_text", "options", "objects", "named"),
    [
        ("Net Sales split by **Product Category**.", _BREAKDOWN, _TITLED, True),
        ("Since you skipped it, I grouped by customer country.", _BREAKDOWN, _TITLED, True),
        ("Net Sales split by {label/product_category}.", _BREAKDOWN, None, True),
        ("Net Sales split by **Product Category**.", _BREAKDOWN, None, False),
        ("Net Sales split by product categories.", _BREAKDOWN, _TITLED, False),
        ("Net Sales split by productcategory.", _BREAKDOWN, _TITLED, False),
        ("Net Sales by customer country-level groups.", _BREAKDOWN, _TITLED, True),
        ("Net Sales split by subcategory and Region.", _BREAKDOWN, _TITLED, False),
        (
            "Here is Net Sales for the EMEA region.",
            ["{attribute/region}", "{attribute/product_category}"],
            _TITLED,
            False,
        ),
        ("Sales for the selected date range.", ["{date/date}", "{attribute/product_category}"], _TITLED, False),
        ("Progress against the Net Sales Goal.", _MEASURE, _TITLED, False),
        ("Net Sales against the Net Sales Goal.", _MEASURE, _TITLED, True),
        ("I created Net Sales by Product Category.", _MEASURE, _TITLED, True),
        ("I placed the chart on the Net Sales Overview dashboard.", _MEASURE, _TITLED, False),
        ("Grouped by Net Sales Channel.", _MEASURE, _TITLED, False),
        ("Net Sales goals were met.", _MEASURE, _TITLED, True),
        ("I went with __Net Sales__.", _MEASURE, _TITLED, True),
        ("I kept the Net Salesforce feed.", _MEASURE, _TITLED, False),
        ("Compared with {attribute/product_category_old}.", _BREAKDOWN, _TITLED, False),
        ("Grouped by Country Group Name.", ["{attribute/country_group}", "{attribute/region}"], _TITLED, True),
    ],
    ids=[
        "title",
        "title lower case",
        "reference",
        "title without the listing",
        "plural is another word",
        "title inside a word",
        "title before a hyphen",
        "title of an object no option names",
        "one-word title",
        "one-word date title",
        "title only inside a longer title of its kind",
        "title also on its own",
        "title inside a chart title still counts",
        "title inside a dashboard title",
        "title inside an attribute title",
        "longer title only as part of a word",
        "underscore emphasis",
        "title followed by more letters",
        "reference left out of the title text",
        "title of the label spelling",
    ],
)
def test_a_skipped_reference_option_is_named_by_its_object_title(
    final_text: str, options: list[str], objects: WorkspaceObjects | None, named: bool
) -> None:
    mismatches = after_answers_mismatches(
        unmatched_picks=[],
        skipped=[{"index": 0, "text": "Break down by?", "options": options}],
        replies_after=[("output", _result(text=final_text), True)],
        states_skipped_assumption=True,
        skipped_questions_not_reasked=False,
        expects_confirmation_after_answers=False,
        objects=objects,
    )
    assert (mismatches == []) is named


def test_a_title_is_matched_case_folded_like_the_listing() -> None:
    objects = WorkspaceObjects(refs={"attributes/street"}, titles={"attributes/street": "strasse name"})
    mismatches = after_answers_mismatches(
        unmatched_picks=[],
        skipped=[{"index": 0, "text": "By?", "options": ["{attribute/street}", "{attribute/x}"]}],
        replies_after=[("output", _result(text="Split by Straße Name."), True)],
        states_skipped_assumption=True,
        skipped_questions_not_reasked=False,
        expects_confirmation_after_answers=False,
        objects=objects,
    )
    assert mismatches == []


def test_a_skipped_question_left_unnamed_says_when_the_titles_could_not_be_read() -> None:
    mismatches = after_answers_mismatches(
        unmatched_picks=[],
        skipped=[
            {"index": 0, "text": "Break down by?", "options": _BREAKDOWN},
            {"index": 1, "text": "Which channel?", "options": ["HN SMTP", "Default SMTP"]},
        ],
        replies_after=[("output", _result(text="Net Sales by Product Category."), True)],
        states_skipped_assumption=True,
        skipped_questions_not_reasked=False,
        expects_confirmation_after_answers=False,
        titles_unreadable="ApiException: 503",
    )
    assert mismatches == [
        "no reply after the answers names an option of the skipped question 'Break down by?' "
        "(workspace titles not readable: ApiException: 503)",
        "no reply after the answers names an option of the skipped question 'Which channel?'",
    ]


@pytest.mark.parametrize(
    ("options", "text", "needed"),
    [
        (["All", "{metric/net_sales}"], "Here is the chart.", True),
        (["All", "Top 10"], "Here is the chart.", False),
        # Types no listing holds have no title to name them by.
        (["{computed_attribute/bucket}", "{filter_context/f1}"], "Here is the chart.", False),
        (["{metric/net_sales}", "{metric/total_sales}"], "I used {metric/net_sales}.", False),
        (["{metric/net_sales}", "Last quarter"], "I used last quarter.", False),
    ],
    ids=[
        "unnamed reference",
        "no reference",
        "reference without a title",
        "named by reference",
        "named by a plain option",
    ],
)
def test_skipped_needing_titles(options: list[str], text: str, needed: bool) -> None:
    skipped = [{"index": 0, "text": "Which?", "options": options}]
    assert skipped_needing_titles(skipped, [("output", _result(text=text), True)]) is needed
    assert skipped_needing_titles([], [("output", _result(text=text), True)]) is False


def test_a_reply_that_asks_again_does_not_name_a_skipped_option_by_its_title() -> None:
    def mismatches(kind: str, text: str) -> list[str]:
        return after_answers_mismatches(
            unmatched_picks=[],
            skipped=[{"index": 0, "text": "Which measure?", "options": _MEASURE}],
            replies_after=[(kind, _result(text=text), True)],
            states_skipped_assumption=True,
            skipped_questions_not_reasked=False,
            expects_confirmation_after_answers=False,
            objects=_TITLED,
        )

    assert mismatches("question", "Should I use Net Sales or Total Sales?") != []
    # A reference still counts, as it did before titles were read, and so does a confirmation.
    assert mismatches("question", "Should I use {metric/net_sales}?") == []
    assert mismatches("confirmation", "I'll use Net Sales, OK?") == []


_LABELLED = WorkspaceObjects(
    refs={
        "attributes/customer_account",
        "labels/customer_account",
        "labels/customer_account_name",
        "attributes/customer_account_type",
        "labels/customer_account_type_name",
    },
    titles={
        "attributes/customer_account": "customer account",
        "labels/customer_account": "customer account",
        "labels/customer_account_name": "customer account name",
        "attributes/customer_account_type": "customer account type",
        "labels/customer_account_type_name": "customer account type name",
    },
    label_attributes={
        "customer_account": "customer_account",
        "customer_account_name": "customer_account",
        "customer_account_type_name": "customer_account_type",
    },
)


@pytest.mark.parametrize(
    ("text", "option", "named"),
    [
        ("I grouped by Customer Account Name.", "{attribute/customer_account}", True),
        ("I grouped by Customer Account.", "{label/customer_account_name}", True),
        # A label of another attribute still hides the shorter title inside it.
        ("I grouped by Customer Account Type Name.", "{attribute/customer_account}", False),
        ("I grouped by Customer Account Type.", "{attribute/customer_account}", False),
    ],
    ids=["own label's title", "attribute title for a label option", "another attribute's label", "another attribute"],
)
def test_an_attribute_is_named_by_the_title_of_its_own_label(text: str, option: str, named: bool) -> None:
    mismatches = after_answers_mismatches(
        unmatched_picks=[],
        skipped=[{"index": 0, "text": "Group by?", "options": [option, "{attribute/region}"]}],
        replies_after=[("output", _result(text=text), True)],
        states_skipped_assumption=True,
        skipped_questions_not_reasked=False,
        expects_confirmation_after_answers=False,
        objects=_LABELLED,
    )
    assert (mismatches == []) is named


def test_a_pick_by_attribute_matches_an_option_written_as_its_label() -> None:
    card = _questionnaire(["{label/product_category}", "{label/region}"])
    built = build_clarifying_answers(_card(card), [ClarifyingPick(option="attribute/product_category")])
    assert [(a["questionIndex"], a["answer"]["optionIndex"]) for a in built.answers] == [(0, 0)]
    assert built.matched_picks == ["attribute/product_category"]


def test_answers_number_the_questions_of_the_item_they_answer_only() -> None:
    first = {**_questionnaire(["{metric/returns}", "{metric/total_returns}"]), "itemId": "i-1"}
    second = {**_questionnaire(["{metric/net_sales}", "{metric/total_sales}"]), "itemId": "i-2"}
    reply = _result(unhandledParts=[first, second], clarifyingQuestionsItemId="i-2")
    built = build_clarifying_answers(reply, [ClarifyingPick(option="metric/total_sales")])
    assert [(a["questionIndex"], a["answer"]["optionIndex"]) for a in built.answers] == [(0, 1)]
    assert built.skipped == []


def test_acting_on_the_answers_without_a_confirmation_fails_when_one_is_expected() -> None:
    turn_def = _answers_turn([], expects_confirmation_after_answers=True)
    result, _ = _run([_card(_SALES_CARD), _result(viz=_SALES_VIZ)], [turn_def])
    assert result.turn_results[0].clarification_mismatches == [
        "acted on the answers in the same reply, without waiting for confirmation"
    ]


def test_a_confirmation_before_the_output_passes_when_one_is_expected() -> None:
    turn_def = _answers_turn([], expects_confirmation_after_answers=True)
    result, client = _run(
        [_card(_SALES_CARD), _result(text="I will chart Net Sales. Please confirm."), _result(viz=_SALES_VIZ)],
        [turn_def],
    )
    assert result.turn_results[0].clarification_correct is True
    assert client.send_message.call_args_list[-1].args[1] == CONFIRMATION_REPLY


@pytest.mark.parametrize(
    "keys",
    [
        {"states_skipped_assumption": True},
        {"skipped_questions_not_reasked": True},
        {"expects_confirmation_after_answers": True},
    ],
)
def test_an_after_answers_key_without_clarifying_answers_is_rejected(keys: dict) -> None:
    with pytest.raises(ValueError, match="set clarifying_answers"):
        TurnDefinition(turn_id="t1", message="m", expected_skill="visualization", expects_clarification=True, **keys)


def test_clarifying_answers_need_an_expected_questionnaire() -> None:
    with pytest.raises(ValueError, match="need expects_clarification: true"):
        TurnDefinition(turn_id="t1", message="m", expected_skill="visualization", clarifying_answers=[])
    with pytest.raises(ValueError, match="not text"):
        TurnDefinition(
            turn_id="t1",
            message="m",
            expected_skill="visualization",
            expects_clarification=True,
            expected_clarification_form="text",
            clarifying_answers=[],
        )


def test_rendered_answers_follow_the_text_gen_ai_builds_for_the_model() -> None:
    built = build_clarifying_answers(_card(_SALES_CARD), [ClarifyingPick(option="HN SMTP")])
    assert [s["index"] for s in built.skipped] == [0]
    assert built.render() == (
        "**Which sales measure should the alert monitor?**\n\nSkipped\n\n"
        "**Which notification channel should I use?**\n\nHN SMTP"
    )


def test_a_plan_the_agent_waits_on_after_the_answers_counts_as_stopping_for_confirmation() -> None:
    turn_def = _answers_turn([], expects_confirmation_after_answers=True)
    result, _ = _run(
        [
            _card(_SALES_CARD),
            _result(text="I'll use Net Sales. The plan: one bar chart by category."),
            _result(viz=_SALES_VIZ),
        ],
        [turn_def],
    )
    assert result.turn_results[0].clarification_mismatches == []


def test_a_pick_names_the_spellings_of_one_option() -> None:
    plain = {
        "type": "clarifyingQuestions",
        "questions": [
            {"text": "Which sales measure?", "control": {"options": [{"text": "Total Sales"}, {"text": "Net Sales"}]}}
        ],
    }
    turn_def = _answers_turn([{"option": ["metric/net_sales", "Net Sales"]}])
    result, client = _run([_card(plain), _result(viz=_SALES_VIZ)], [turn_def])
    assert client.send_clarifying_answers.call_args.args[2][0]["answer"]["optionText"] == "Net Sales"
    assert result.turn_results[0].clarification_correct is True


def test_only_the_first_questionnaire_gets_the_structured_answers() -> None:
    confirm = {
        "type": "clarifyingQuestions",
        "questions": [{"text": "Should I build it?", "control": {"options": [{"text": "Yes"}, {"text": "No"}]}}],
    }
    turn_def = _answers_turn([], set_answers=["Yes, build it."], expects_confirmation_after_answers=True)
    result, client = _run([_card(_SALES_CARD), _card(confirm, item_id="q-2"), _result(viz=_SALES_VIZ)], [turn_def])
    assert client.send_clarifying_answers.call_count == 1
    assert client.send_message.call_args_list[-1].args[1] == "Yes, build it."
    assert result.turn_results[0].clarification_correct is True


def test_an_empty_option_spelling_is_rejected() -> None:
    with pytest.raises(ValueError, match="non-empty spelling"):
        ClarifyingPick(option=[])


# Plain-text options checked against the titles of one object kind (search: B15).

# Two charts share one title, and the second one's description is another chart's title (ecommerce_demo).
_NSB_1, _NSB_2, _SALES_GOAL = (
    "visualizationObjects/643699f3",
    "visualizationObjects/68ddf963",
    "visualizationObjects/8a07a527",
)
_CHART_TITLES = WorkspaceObjects(
    refs={_NSB_1, _NSB_2, _SALES_GOAL, "visualizationObjects/700d", "visualizationObjects/8619", "metrics/net_sales"},
    titles={
        _NSB_1: "net sales breakdown",
        _NSB_2: "net sales breakdown",
        _SALES_GOAL: "sales goal",
        "visualizationObjects/700d": "net sales",
        "visualizationObjects/8619": "total sales",
        "metrics/net_sales": "net sales",
    },
    chart_types={_NSB_1: "donut", _NSB_2: "waterfall", _SALES_GOAL: "bullet", "visualizationObjects/700d": "donut"},
)


@pytest.mark.parametrize(
    ("options", "untitled"),
    [
        (["Net Sales Breakdown (1. Overview)", "Net Sales Breakdown (2. Sales)"], []),
        (["Net Sales Breakdown - by tab", "net  sales"], []),
        (["Net sales split", "Net Sales by Region chart"], ["Net sales split", "Net Sales by Region chart"]),
    ],
)
def test_plain_options_must_be_titles_of_the_named_kind(options: list[str], untitled: list[str]) -> None:
    card = {
        "type": "clarifyingQuestions",
        "questions": [{"text": "Which chart?", "control": {"options": [{"text": o} for o in options]}}],
    }
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_option_titles="visualization")
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=_CHART_TITLES):
        result, _ = _run([_card_reply(card), _result(viz=_RETURNS_VIZ)], [turn_def])
    expected = [f"options are not the title of a visualization of the workspace: {untitled}"] if untitled else []
    assert result.turn_results[0].clarification_mismatches == expected


def test_title_check_reads_only_options_without_a_reference_and_only_the_named_kind() -> None:
    reply = read_first_reply(
        _result(unhandledParts=[_questionnaire(["{visualization/abc}", "Total Sales", "Gross Profit Trend"])]),
        asked_in_text=False,
    )
    assert reply.plain_options == ["Total Sales", "Gross Profit Trend"]
    assert untitled_options(reply.plain_options, _CHART_TITLES, "visualization") == ["Gross Profit Trend"]
    assert untitled_options(["Total Sales"], _CHART_TITLES, "metric") == ["Total Sales"]


def test_a_title_kind_needs_an_expected_questionnaire() -> None:
    with pytest.raises(ValueError, match="need expects_clarification: true"):
        TurnDefinition(turn_id="t1", message="m", expected_skill="search", clarifying_option_titles="visualization")
    with pytest.raises(ValueError):
        TurnDefinition(
            turn_id="t1",
            message="m",
            expected_skill="search",
            expects_clarification=True,
            clarifying_option_titles="chart",
        )


_NSB_CANDIDATES = ["visualization/643699f3", "visualization/68ddf963"]


@pytest.mark.parametrize(
    ("options", "off"),
    [
        # gen-ai replies to "Describe the Net Sales Breakdown chart." on ecommerce_demo (gpt-5.6-luna).
        (["{visualization/643699f3}", "{visualization/68ddf963}"], []),
        (["Net Sales Breakdown", "Sales Goal"], ["Sales Goal"]),
        (["Net Sales", "Sales Goal"], ["Net Sales", "Sales Goal"]),
        (["Net Sales Breakdown (1. Overview)", "Net Sales Breakdown (2. Sales)"], []),
        (["{visualization/8a07a527}", "{visualization/643699f3}"], ["visualization/8a07a527"]),
        (["Donut chart", "Waterfall chart"], []),
        (["The donut one", "Bullet chart"], ["Bullet chart"]),
        (["Net Sales (donut)", "Waterfall chart"], ["Net Sales (donut)"]),
    ],
)
def test_every_option_must_name_one_of_the_candidate_objects(options: list[str], off: list[str]) -> None:
    card = {
        "type": "clarifyingQuestions",
        "questions": [{"text": "Which chart?", "control": {"options": [{"text": o} for o in options]}}],
    }
    turn_def = _clarifying_turn(expects_clarification=True, clarifying_option_objects=_NSB_CANDIDATES)
    with patch("gooddata_eval.core.agentic.conversation.fetch_workspace_objects", return_value=_CHART_TITLES):
        result, _ = _run([_card_reply(card), _result(viz=_RETURNS_VIZ)], [turn_def])
    expected = [f"options name none of {_NSB_CANDIDATES}: {off}"] if off else []
    assert result.turn_results[0].clarification_mismatches == expected


def test_a_chart_type_names_a_candidate_only_when_no_other_candidate_has_it() -> None:
    reply = read_first_reply(
        _result(unhandledParts=[_questionnaire(["Donut chart", "Waterfall chart"])]), asked_in_text=False
    )
    same_type = _CHART_TITLES.model_copy(update={"chart_types": {_NSB_1: "donut", _NSB_2: "donut"}})
    assert off_candidate_options(reply, same_type, _NSB_CANDIDATES) == ["Donut chart", "Waterfall chart"]


def test_candidate_objects_accept_date_references() -> None:
    turn = TurnDefinition(
        turn_id="t1",
        message="m",
        expected_skill="visualization",
        expects_clarification=True,
        clarifying_option_objects=["date/order_date", "date_attribute/ship_date.month"],
    )
    assert turn.clarifying_option_objects == ["date/order_date", "date_attribute/ship_date.month"]


@pytest.mark.parametrize("objects", [[], ["643699f3"], ["chart/643699f3"]])
def test_candidate_objects_need_type_id_references(objects: list[str]) -> None:
    with pytest.raises(ValueError, match="clarifying_option_objects needs type/id references"):
        TurnDefinition(
            turn_id="t1",
            message="m",
            expected_skill="search",
            expects_clarification=True,
            clarifying_option_objects=objects,
        )


# ── what a turn must not use ─────────────────────────────────────────────────


def _named_tc(name: str):
    tc = MagicMock(spec=ToolCallEvent)
    tc.call_ts = None
    tc.result_ts = None
    tc.index = None
    tc.function_name = name
    tc.result = "{}"
    tc.parsed_result = lambda: {"data": {}}
    return tc


def _run_turns(turns: list[TurnDefinition], replies: list[Any]) -> ConversationResult:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = replies
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        return run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=ConversationFixture(id="forbidden", expected_skills=[], turns=turns),
            max_clarification_turns=0,
        )


def test_a_turn_with_neither_an_expected_skill_nor_a_forbidden_one_is_rejected() -> None:
    with pytest.raises(ValueError, match="needs expected_skill, or forbidden_skills / forbidden_tools"):
        TurnDefinition(turn_id="t1", message="Hi", expected_output_type="text")


def test_a_turn_that_declares_a_forbidden_skill_fails() -> None:
    turn = TurnDefinition(
        turn_id="t1",
        message="Create a dashboard",
        expected_skill="dashboard_builder",
        expected_output_type="text",
        forbidden_skills=["document_builder"],
        forbidden_tools=["draft_document"],
    )
    used = _run_turns(
        [turn],
        [_metric_turn_result([_skills_tc("dashboard_builder", "document_builder"), _named_tc("draft_document")])],
    )
    result = used.turn_results[0]
    assert result.forbidden_used == ["document_builder", "draft_document"]
    assert not result.skill_success
    assert "used what the turn must not: document_builder, draft_document" in result.failure_reasons()
    # Legacy runs report only the skill check, which a forbidden use fails as well.
    assert result.skill_failure_reasons() == ["used what the turn must not: document_builder, draft_document"]
    assert result.detail()["forbidden_used"] == ["document_builder", "draft_document"]

    clean = _run_turns([turn], [_metric_turn_result([_skills_tc("dashboard_builder")])]).turn_results[0]
    assert clean.forbidden_used == []
    assert clean.skill_success
    assert "forbidden_used" not in clean.detail()


def test_a_skill_carried_over_from_an_earlier_turn_is_not_counted_as_used() -> None:
    first = TurnDefinition(
        turn_id="t1", message="Create a document", expected_skill="document_builder", expected_output_type="text"
    )
    second = TurnDefinition(
        turn_id="t2",
        message="What were net sales?",
        expected_output_type="text",
        forbidden_tools=["draft_document"],
        forbidden_skills=["document_builder"],
    )
    result = _run_turns(
        [first, second],
        [_metric_turn_result([_skills_tc("document_builder"), _named_tc("draft_document")]), _metric_turn_result([])],
    )
    assert result.turn_results[1].active_skills == ["document_builder"]
    assert result.turn_results[1].forbidden_used == []
    assert result.turn_results[1].skill_success


def _run_retried_turn(turn: TurnDefinition, retried: Any, stored: list[dict[str, Any]]) -> ConversationResult:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = retried
    mock_client.list_items.return_value = stored
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        return run_agentic_conversation(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            fixture=ConversationFixture(id="forbidden", expected_skills=[], turns=[turn]),
            max_clarification_turns=0,
        )


def test_a_forbidden_skill_a_failed_attempt_declared_counts_when_the_retry_declares_others() -> None:
    turn = TurnDefinition(turn_id="t1", message="Create m", expected_output_type="text", forbidden_skills=["metric"])
    retried = _retried_result([_skills_tc("visualization")], failed_attempts=1)
    result = _run_retried_turn(turn, retried, _FAILED_ATTEMPT_ITEMS)
    assert result.turn_results[0].forbidden_used == ["metric"]


def test_a_forbidden_tool_a_failed_attempt_called_counts() -> None:
    turn = TurnDefinition(
        turn_id="t1", message="Create m", expected_output_type="text", forbidden_tools=["draft_document"]
    )
    stored = [
        user_item("Create m", "r1"),
        tool_call_item("draft_document", "r1", "c-d"),
        tool_result_item("r1", "c-d", status="success"),
        user_item("Create m", "r2"),
    ]
    result = _run_retried_turn(turn, _retried_result([], failed_attempts=1), stored)
    assert result.turn_results[0].forbidden_used == ["draft_document"]


def test_a_text_turn_needs_a_written_reply() -> None:
    turn = TurnDefinition(
        turn_id="t1", message="Write a cover letter", expected_output_type="text", forbidden_tools=["draft_document"]
    )
    silent = _metric_turn_result([])
    silent.text_response = "  "
    assert not _run_turns([turn], [silent]).turn_results[0].output_present
    assert _run_turns([turn], [_metric_turn_result([])]).turn_results[0].output_present


# --------------------------------------------------------------------------- #
# K runs: each run is the whole fixture in a conversation of its own
# --------------------------------------------------------------------------- #
def _k_fixture(turns: int = 1) -> ConversationFixture:
    return ConversationFixture(
        id="c",
        expected_skills=["visualization"],
        turns=[_viz_turn(f"t{i + 1}", expected=_viz()) for i in range(turns)],
    )


def _passing_reply() -> ChatResult:
    return _result(viz=_viz(), tools=[_SKILLS])


def _failing_reply() -> ChatResult:
    return _result(viz=_viz(metric="metric/units_sold"), tools=[_SKILLS])


def _evaluate_k(
    replies: list[ChatResult],
    *,
    k: int,
    fixture: ConversationFixture | None = None,
    mode: str = "context",
    creates: list[Any] | None = None,
    **kw: Any,
) -> tuple[Any, MagicMock, MagicMock]:
    """(outcome or raised ConversationAssertionError, the chat client, the ChatClient class mock).

    ``creates`` is what each create_conversation call returns or raises, in order.
    """
    client = MagicMock()
    client.create_conversation.side_effect = creates if creates is not None else [f"conv-{i}" for i in range(k)]
    client.send_message.side_effect = replies
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client) as client_cls,
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        try:
            result: Any = evaluate_agentic_conversation(
                host="h",
                token="t",
                workspace_id="ws",
                fixture=fixture or _k_fixture(),
                mode=mode,
                clarification_judge=_FakeJudge(False),
                k=k,
                **kw,
            )
        except ConversationAssertionError as exc:
            result = exc
    return result, client, client_cls


def test_each_of_k_runs_drives_the_whole_fixture_in_a_conversation_of_its_own() -> None:
    outcome, client, client_cls = _evaluate_k([_passing_reply() for _ in range(3)], k=3)

    assert (outcome.runs_passed, outcome.runs_effective, outcome.failed_runs) == (3, 3, [])
    assert len(outcome.run_latencies_s) == 3
    assert [c.args[0] for c in client.send_message.call_args_list] == ["conv-0", "conv-1", "conv-2"]
    assert [c.args[0] for c in client.delete_conversation.call_args_list] == ["conv-0", "conv-1", "conv-2"]
    # One client for every run, so it numbers the runs 0..K-1 for their experiment names.
    assert client_cls.call_count == 1
    client.close.assert_called_once()


def test_each_run_finishes_and_cleans_up_before_the_next_starts() -> None:
    _, client, _ = _evaluate_k([_passing_reply() for _ in range(4)], k=2, fixture=_k_fixture(turns=2))

    calls = [
        (c[0], c.args[0] if c.args else None)
        for c in client.mock_calls
        if c[0] in ("create_conversation", "send_message", "delete_conversation")
    ]
    assert calls == [
        ("create_conversation", None),
        ("send_message", "conv-0"),
        ("send_message", "conv-0"),
        ("delete_conversation", "conv-0"),
        ("create_conversation", None),
        ("send_message", "conv-1"),
        ("send_message", "conv-1"),
        ("delete_conversation", "conv-1"),
    ]


def test_a_run_after_a_lost_one_is_joined_under_its_own_index() -> None:
    _, client, _ = _evaluate_k([_passing_reply(), _passing_reply()], k=3, creates=["conv-0", _create_503(), "conv-2"])

    client.name_run.assert_called_once_with("conv-2", 2)


def test_the_any_gate_passes_on_one_passing_run_and_records_the_others() -> None:
    outcome, _, _ = _evaluate_k([_failing_reply(), _passing_reply(), _failing_reply()], k=3)

    assert not isinstance(outcome, ConversationAssertionError)
    assert outcome.runs_passed == 1
    assert outcome.conversation_id == "conv-1", "the detail describes the passing run"
    assert outcome.detail["context_success"] is True
    assert [r["run_index"] for r in outcome.failed_runs] == [1, 3]
    assert [r["conversation_id"] for r in outcome.failed_runs] == ["conv-0", "conv-2"]
    check = outcome.failed_runs[0]["failed_checks"][0]
    assert check["name"] == "turn_t1"
    assert any(reason.startswith("metrics") for reason in check["actual"])


def test_the_power_gate_fails_an_item_with_one_failing_run() -> None:
    exc, _, _ = _evaluate_k([_passing_reply(), _passing_reply(), _failing_reply()], k=3, gate="power")

    assert isinstance(exc, ConversationAssertionError)
    assert "pass^3 failed: 2/3 runs passed" in str(exc)
    assert (exc.runs_passed, exc.runs_effective) == (2, 3)
    assert exc.conversation_id == "conv-0"
    assert [r["run_index"] for r in exc.failed_runs] == [3]


def test_a_failed_item_reports_the_run_with_the_most_turns_passing() -> None:
    replies = [
        _failing_reply(),
        _failing_reply(),
        _passing_reply(),
        _failing_reply(),
        _failing_reply(),
        _failing_reply(),
    ]
    exc, _, _ = _evaluate_k(replies, k=3, fixture=_k_fixture(turns=2))

    assert isinstance(exc, ConversationAssertionError)
    assert "pass@3 failed: 0/3 runs passed" in str(exc)
    assert exc.conversation_id == "conv-1"
    # Each failing run is named once, with its own failing turns: run 2 failed only t2.
    assert "run 2/3 FAIL (loop exit: success): turn_t2" in str(exc)
    assert str(exc).count("turn_t2") == 3


def test_a_failed_power_item_names_only_its_failing_run() -> None:
    exc, _, _ = _evaluate_k([_passing_reply(), _failing_reply()], k=2, gate="power")

    assert isinstance(exc, ConversationAssertionError)
    assert "Failing runs: run 2/2" in str(exc)
    assert "run 1/2" not in str(exc)
    assert "Failed turns" not in str(exc)


def _create_503() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://h/api/v1/actions/workspaces/ws/ai/chat/conversations")
    return httpx.HTTPStatusError("503 after retries", request=request, response=httpx.Response(503, request=request))


def test_a_later_run_that_cannot_start_keeps_the_runs_before_it() -> None:
    outcome, client, _ = _evaluate_k([_passing_reply()], k=2, creates=["conv-0", _create_503()])

    assert not isinstance(outcome, ConversationAssertionError), "run 1 passed, so pass@2 holds"
    assert (outcome.runs_passed, outcome.runs_effective) == (1, 2)
    assert outcome.conversation_id == "conv-0"
    [record] = outcome.failed_runs
    assert (record["run_index"], record["exit_reason"]) == (2, "chat_error")
    # Only the status: the exception's URL names the host and workspace, which a redacted report keeps out.
    assert record["failed_checks"] == [{"name": "conversation", "actual": "HTTPStatusError: HTTP 503"}]
    assert len(outcome.run_latencies_s) == 1, "a run that never started has no latency sample"
    client.close.assert_called_once()


def test_a_lost_run_fails_the_power_gate_and_is_not_scored() -> None:
    captured: dict = {}
    with patch(
        "gooddata_eval.core.agentic.conversation.submit_trace_scoring", lambda _s, _i, **kw: captured.update(kw)
    ):
        exc, _, _ = _evaluate_k(
            [_passing_reply()],
            k=2,
            creates=["conv-0", ValueError("response has no usable 'conversationId': {'secret': 'body'}")],
            gate="power",
            langfuse=MagicMock(),
            dataset_item_id="item-1",
        )

    assert isinstance(exc, ConversationAssertionError)
    assert "pass^2 failed: 1/2 runs passed" in str(exc)
    # The response body the error quotes stays on the console, out of the reported checks.
    assert exc.failed_runs[0]["failed_checks"] == [
        {"name": "conversation", "actual": "ValueError: the create response had no usable conversation id"}
    ]
    assert captured["conversation_ids"] == ["conv-0"]
    ctx = MagicMock()
    ctx.run_metadata = {}
    captured["write_scores"](ctx)
    assert [c.args[1] for c in ctx.observe.call_args_list] == [0]


def test_a_later_create_that_fails_for_another_reason_is_not_hidden() -> None:
    """Only what a failed create raises is a lost run: any other fault there propagates."""
    with pytest.raises(RuntimeError, match="bug"):
        _evaluate_k([_passing_reply()], k=2, creates=["conv-0", RuntimeError("bug")])


def test_a_later_run_that_raises_inside_its_turns_is_not_hidden() -> None:
    """Only a failed start is a lost run: a fault inside a run must not pass as chat_error."""
    with pytest.raises(RuntimeError, match="bug"):
        _evaluate_k([_passing_reply(), RuntimeError("bug")], k=2)


def test_the_first_run_failing_to_start_still_raises() -> None:
    with pytest.raises(ChatError_, match="down"):
        _evaluate_k([], k=2, creates=[ChatError_("down")])


def test_legacy_k_runs_report_the_skill_check_each_failing_run_missed() -> None:
    unrouted = _result(viz=_viz())
    outcome, _, _ = _evaluate_k([unrouted, _failing_reply()], k=2, mode="legacy")

    # Legacy grades skills only: a wrong metric with the skill active still passes.
    assert not isinstance(outcome, ConversationAssertionError)
    assert outcome.conversation_id == "conv-1"
    [record] = outcome.failed_runs
    assert record["run_index"] == 1
    assert record["failed_checks"] == [
        {"name": "turn_t1", "part": "reasons", "actual": ["skill 'visualization' not active"]}
    ]


def test_turns_that_share_an_id_are_each_reported() -> None:
    fixture = ConversationFixture(
        id="c",
        expected_skills=["visualization"],
        turns=[_viz_turn("t1", expected=_viz()), _viz_turn("t1", expected=_viz())],
    )
    captured: dict = {}
    with patch(
        "gooddata_eval.core.agentic.conversation.submit_trace_scoring", lambda _s, _i, **kw: captured.update(kw)
    ):
        exc, _, _ = _evaluate_k(
            [_failing_reply(), _failing_reply()],
            k=1,
            fixture=fixture,
            langfuse=MagicMock(),
            dataset_item_id="item-1",
        )

    assert isinstance(exc, ConversationAssertionError)
    assert [c["name"] for c in exc.failed_runs[0]["failed_checks"]] == ["turn_t1", "turn_t1"]
    ctx = MagicMock()
    ctx.run_metadata = {}
    captured["write_scores"](ctx)
    trace_output = ctx.observe.call_args.kwargs["output"]
    assert [t["turn_id"] for t in trace_output["failed_turns"]] == ["t1", "t1"]


def test_only_the_first_run_uses_the_conversation_it_was_handed() -> None:
    client = MagicMock()
    client.create_conversation.side_effect = ["conv-1"]
    client.send_message.side_effect = [_passing_reply(), _passing_reply()]
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
    ):
        outcome = evaluate_agentic_conversation(
            host="h",
            token="t",
            workspace_id="ws",
            fixture=_k_fixture(),
            mode="context",
            initial_conversation_id="given",
            k=2,
        )

    assert outcome.runs_passed == 2
    assert [c.args[0] for c in client.send_message.call_args_list] == ["given", "conv-1"]
    # The handed conversation is the caller's; only the one the second run created is deleted.
    assert [c.args[0] for c in client.delete_conversation.call_args_list] == ["conv-1"]


@pytest.mark.parametrize("k", [0, -1])
def test_k_below_one_is_rejected(k: int) -> None:
    with pytest.raises(ValueError, match="k must be >= 1"):
        evaluate_agentic_conversation(host="h", token="t", workspace_id="ws", fixture=_k_fixture(), k=k)


@pytest.mark.parametrize(
    ("k", "suffixed", "gate", "gate_passed"),
    [(1, False, "any", True), (2, True, "any", True), (2, True, "power", False)],
)
def test_every_run_is_scored_on_its_own_trace(k: int, suffixed: bool, gate: str, gate_passed: bool) -> None:
    client = MagicMock()
    client.create_conversation.side_effect = [f"conv-{i}" for i in range(k)]
    client.send_message.side_effect = [_passing_reply(), _failing_reply()][:k]
    captured: dict = {}
    with (
        patch("gooddata_eval.core.agentic.conversation.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.conversation.GoodDataSdk"),
        patch(
            "gooddata_eval.core.agentic.conversation.submit_trace_scoring",
            lambda _s, _i, **kw: captured.update(kw),
        ),
    ):
        try:
            evaluate_agentic_conversation(
                host="h",
                token="t",
                workspace_id="ws",
                fixture=_k_fixture(),
                langfuse=MagicMock(),
                dataset_item_id="item-1",
                mode="context",
                k=k,
                gate=gate,
            )
        except ConversationAssertionError:
            assert not gate_passed

    assert captured["conversation_ids"] == [f"conv-{i}" for i in range(k)]
    assert captured["suffix_runs"] is suffixed
    ctx = MagicMock()
    ctx.run_metadata = {}
    # A trace per conversation, and a score target per trace, so scoring run 0 twice would show.
    traces = {f"conv-{i}": SimpleNamespace(latency=1.0, total_cost=0.0) for i in range(k)}
    ctx.trace.side_effect = traces.__getitem__
    ctx.observe.return_value.__enter__.side_effect = [f"target-{i}" for i in range(k)]
    captured["write_scores"](ctx)
    observed = ctx.observe.call_args_list
    assert len(observed) == k
    for i, call in enumerate(observed):
        # Identity: the traces compare equal, so == would not catch run 0's trace reused.
        assert (call.args[0] is traces[f"conv-{i}"], call.args[1]) == (True, i)
    assert (ctx.run_metadata["eval_k"], ctx.run_metadata["eval_gate"]) == (k, gate)

    def scores(name: str) -> dict:
        return {c.args[0]: c.kwargs["value"] for c in ctx.score.call_args_list if c.kwargs["name"] == name}

    assert scores("context_success") == {f"target-{i}": v for i, v in enumerate([1.0, 0.0][:k])}
    # The gate scores are the item's verdict on every run, under the gate it was judged by.
    assert scores("gate_passed") == {f"target-{i}": gate_passed for i in range(k)}
    pass_at_k = [c.kwargs["value"] for c in ctx.score.call_args_list if c.kwargs["name"] == "pass_at_k"]
    assert pass_at_k == [True] * k


def test_a_client_with_a_default_context_is_refused() -> None:
    """A turn with user_context: null must send none, and such a client would send its default."""
    client = MagicMock()
    client.user_context = {"dashboard": "d1"}
    with pytest.raises(ValueError, match="no default user_context"):
        run_agentic_conversation(host="h", token="t", workspace_id="ws", fixture=_k_fixture(), client=client)
    client.create_conversation.assert_not_called()


def test_k_and_gate_come_after_every_existing_parameter() -> None:
    """Inserted earlier, a positional caller would bind max_clarification_turns or a later argument to k."""
    names = list(inspect.signature(evaluate_agentic_conversation).parameters)
    assert names[-2:] == ["k", "gate"]
    assert names[4:6] == ["max_clarification_turns", "initial_conversation_id"]
