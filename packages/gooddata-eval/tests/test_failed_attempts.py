# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.chat.failed_attempts import (
    confirmed_calls,
    failed_attempt_items,
    recover_failed_attempts,
)
from gooddata_eval.core.models import ChatResult, ToolCallEvent

from tests._stored_items import (
    created_metric_items,
    reply_item,
    set_skills_call_item,
    set_skills_items,
    stored_item,
    tool_call_item,
    tool_result_item,
    user_item,
)


def _recovered_skills(items: list[dict[str, Any]], failed_attempts: int = 1) -> list[list[str]]:
    calls, _ = confirmed_calls(failed_attempt_items(items, failed_attempts))
    return [c.parsed_arguments()["skill_names"] for c in calls if c.function_name == "set_skills"]


_WHAT_IF = "What if sales grow 10%?"


def test_a_failed_attempt_is_read_as_gen_ai_stores_it() -> None:
    # The stored shape of a nightly run whose first attempt died before replying: its tool result
    # and the synthetic skillsActivated item sit in the same response as the set_skills call.
    items = [
        user_item(_WHAT_IF, "r1"),
        set_skills_call_item("r1", "what_if_analysis", call_id="call_a7"),
        tool_result_item("r1", "call_a7", skills_to_activate=["visualization", "what_if_analysis"]),
        stored_item("assistant", {"type": "skillsActivated"}, "r1"),
        tool_call_item("search_objects", "r1"),
        user_item(_WHAT_IF, "r2"),
        tool_call_item("create_what_if_scenario", "r2"),
    ]
    assert _recovered_skills(items) == [["what_if_analysis"]]


_THREE_ATTEMPTS = [
    user_item("Show sales", "r0"),
    *set_skills_items("r0", "visualization"),
    reply_item("r0"),
    user_item(_WHAT_IF, "r1"),
    *set_skills_items("r1", "metric"),
    user_item(_WHAT_IF, "r2"),
    *set_skills_items("r2", "what_if_analysis"),
    user_item(_WHAT_IF, "r3"),
    *set_skills_items("r3", "visualization"),
]


@pytest.mark.parametrize(
    ("failed_attempts", "expected"),
    [
        (2, [["metric"], ["what_if_analysis"]]),
        (1, [["what_if_analysis"]]),
        (5, [["metric"], ["what_if_analysis"]]),
        (0, []),
    ],
)
def test_as_many_failed_attempts_are_read_as_failed_in_stored_order(
    failed_attempts: int, expected: list[list[str]]
) -> None:
    assert _recovered_skills(_THREE_ATTEMPTS, failed_attempts) == expected


def test_an_earlier_message_with_the_same_text_is_not_taken() -> None:
    items = [
        user_item("Yes, go ahead.", "r0"),
        *set_skills_items("r0", "dashboard"),
        reply_item("r0"),
        user_item("Yes, go ahead.", "r1"),
        *set_skills_items("r1", "metric"),
        user_item("Yes, go ahead.", "r2"),
    ]
    assert _recovered_skills(items, failed_attempts=1) == [["metric"]]


def test_only_the_agent_s_calls_are_read() -> None:
    echoed = stored_item(
        "tool", {"type": "toolCall", "name": "set_skills", "arguments": {"skill_names": ["alert"]}}, "r1"
    )
    items = [user_item(_WHAT_IF, "r1"), echoed, *set_skills_items("r1", "metric"), user_item(_WHAT_IF, "r2")]
    assert _recovered_skills(items) == [["metric"]]


def test_a_failed_attempt_that_showed_a_chart_before_it_died_is_kept() -> None:
    items = [
        user_item(_WHAT_IF, "r1"),
        *set_skills_items("r1", "what_if_analysis"),
        reply_item("r1"),
        user_item(_WHAT_IF, "r2"),
    ]
    assert _recovered_skills(items) == [["what_if_analysis"]]


def test_the_walk_stops_at_an_earlier_message_even_one_left_without_a_reply() -> None:
    items = [
        user_item("Alert me on sales", "r0"),
        *set_skills_items("r0", "alert"),
        user_item(_WHAT_IF, "r1"),
        tool_call_item("search_objects", "r1"),
        user_item(_WHAT_IF, "r2"),
    ]
    assert failed_attempt_items(items, 3) == items[3:5]
    assert _recovered_skills(items, failed_attempts=3) == []


@pytest.mark.parametrize(
    "items",
    [
        [],
        [user_item("q", "r1")],
        [user_item("q", None), *set_skills_items(None, "metric"), user_item("q", "r2")],
        [user_item("q", "r1"), *set_skills_items("r1", "metric"), user_item("q", None)],
        # An item without a response id between the attempt and the message ends the walk where it
        # sits, even when an earlier item without one came first.
        [
            user_item("x", None),
            user_item("q", "r1"),
            *set_skills_items("r1", "metric"),
            reply_item(None),
            user_item("q", "r2"),
        ],
    ],
    ids=[
        "empty",
        "first message",
        "attempt without response id",
        "last message without response id",
        "item without response id in between",
    ],
)
def test_nothing_is_read_that_cannot_be_attributed(items: list[dict[str, Any]]) -> None:
    assert failed_attempt_items(items, 1) == []


def test_arguments_stored_as_a_string_are_kept() -> None:
    stored = stored_item(
        "assistant",
        {"type": "toolCall", "callId": "c", "name": "set_skills", "arguments": '{"skill_names": ["metric"]}'},
        "r1",
    )
    items = [user_item("q", "r1"), stored, tool_result_item("r1", skills_to_activate=["metric"]), user_item("q", "r2")]
    assert _recovered_skills(items) == [["metric"]]


def test_the_legacy_skills_key_is_read_as_the_skill_names() -> None:
    items = [
        user_item("q", "r1"),
        tool_call_item("set_skills", "r1", skills=["metric"]),
        tool_result_item("r1", skills_to_activate=["metric"]),
        user_item("q", "r2"),
    ]
    assert _recovered_skills(items) == [["metric"]]


def test_arguments_that_are_not_json_are_read_as_none() -> None:
    stored = stored_item(
        "assistant", {"type": "toolCall", "callId": "c", "name": "set_skills", "arguments": "{not json"}, "r1"
    )
    items = [user_item("q", "r1"), stored, tool_result_item("r1", skills_to_activate=[]), user_item("q", "r2")]
    # The call ran, so it still replaces the active set: with no names it declares none.
    assert _recovered_skills(items) == [[]]


def test_the_walk_stops_at_the_caller_s_last_answer() -> None:
    # Two attempts failed, one refused before gen-ai stored it: without the bound, the walk would take
    # the caller's own earlier answer to the same text for the missing attempt.
    items = [
        user_item("Yes", "r0"),
        *created_metric_items("r0", "m_answered"),
        reply_item("r0"),
        user_item("Yes", "r1"),
        *created_metric_items("r1", "m_failed"),
        user_item("Yes", "r2"),
    ]
    assert [item["responseId"] for item in failed_attempt_items(items, 2, after_response_id="r0")] == ["r1", "r1", "r1"]


def test_a_set_skills_call_whose_result_is_an_error_is_unconfirmed() -> None:
    items = [
        user_item("q", "r1"),
        set_skills_call_item("r1", "visualization"),
        tool_result_item("r1", error="no such skill"),
        user_item("q", "r2"),
    ]
    calls, unconfirmed = confirmed_calls(failed_attempt_items(items, 1))
    assert calls == []
    assert unconfirmed == ["visualization"]


def test_nothing_is_taken_when_no_attempt_since_the_caller_s_last_answer_was_stored() -> None:
    # Every attempt of the message sent after r1 was refused before gen-ai stored it, so the last user
    # message stored is the caller's own answer: the walk must not go on to the earlier same-text r0.
    items = [
        user_item("Yes", "r0"),
        *created_metric_items("r0", "m_earlier"),
        reply_item("r0"),
        user_item("Yes", "r1"),
        reply_item("r1"),
    ]
    assert failed_attempt_items(items, 2, after_response_id="r1") == []
    # Without a bound the same items are read as before.
    assert [item["responseId"] for item in failed_attempt_items(items, 2)][:1] == ["r0"]


def test_a_set_skills_result_under_data_is_read() -> None:
    items = [
        user_item("q", "r1"),
        set_skills_call_item("r1", "metric", "alert"),
        tool_result_item("r1", data={"skills_to_activate": ["metric"], "unavailable_skills": ["alert"]}),
        user_item("q", "r2"),
    ]
    assert _recovered_skills(items) == [["metric"]]


def test_a_set_skills_call_without_a_result_is_unconfirmed() -> None:
    # The attempt died before the tool ran: the skill was never activated.
    items = [user_item(_WHAT_IF, "r1"), set_skills_call_item("r1", "metric"), user_item(_WHAT_IF, "r2")]
    assert confirmed_calls(failed_attempt_items(items, 1)) == ([], ["metric"])


def test_the_skills_the_result_names_unavailable_are_dropped() -> None:
    items = [
        user_item(_WHAT_IF, "r1"),
        set_skills_call_item("r1", "metric", "forecast"),
        tool_result_item("r1", skills_to_activate=["metric"], unavailable_skills=["forecast"]),
        user_item(_WHAT_IF, "r2"),
    ]
    assert _recovered_skills(items) == [["metric"]]


def test_a_malformed_unavailable_list_drops_only_its_skills_that_are_not_names() -> None:
    items = [
        user_item("Create m", "r1"),
        set_skills_call_item("r1", "metric"),
        tool_result_item("r1", skills_to_activate=["metric"], unavailable_skills=[{"name": "forecast"}]),
        *created_metric_items("r1", "m_failed"),
        user_item("Create m", "r2"),
    ]
    calls, _ = confirmed_calls(failed_attempt_items(items, 1))
    # Read as a whole: the cleanup still sees the metric.
    assert [c.function_name for c in calls] == ["set_skills", "create_metric"]
    assert calls[0].parsed_arguments() == {"skill_names": ["metric"]}


def test_every_call_that_ran_is_read_with_its_result() -> None:
    items = [
        user_item("Create m", "r1"),
        *set_skills_items("r1", "metric"),
        *created_metric_items("r1", "m_failed"),
        tool_call_item("create_metric", "r1", call_id="never-ran", title="m_never"),
        user_item("Create m", "r2"),
    ]
    calls, unconfirmed = confirmed_calls(failed_attempt_items(items, 1))

    assert [c.function_name for c in calls] == ["set_skills", "create_metric"]
    assert calls[1].parsed_arguments() == {"title": "m_failed"}
    assert calls[1].parsed_result() == {"data": {"metric_id": "m_failed", "created_new": True}}
    assert unconfirmed == []


def test_a_result_stored_as_an_object_is_carried_as_json_text() -> None:
    items = [
        user_item("q", "r1"),
        tool_call_item("create_metric", "r1"),
        stored_item("tool", {"type": "toolResult", "callId": "c", "result": {"data": {"metric_id": "m"}}}, "r1"),
        user_item("q", "r2"),
    ]
    calls, _ = confirmed_calls(failed_attempt_items(items, 1))
    assert calls[0].parsed_result() == {"data": {"metric_id": "m"}}


_FAILED_ATTEMPT_ITEMS = [
    user_item("Create m", "r1"),
    *set_skills_items("r1", "metric"),
    *created_metric_items("r1", "m1"),
    user_item("Create m", "r2"),
]


@pytest.mark.parametrize(
    ("answer_calls", "expected"),
    [
        ([], [{"skill_names": ["metric"]}]),
        ([ToolCallEvent(functionName="create_metric", functionArguments="{}")], [{"skill_names": ["metric"]}]),
        # set_skills replaces the active set: the answer's own declaration overrides the failed attempt's.
        (
            [
                ToolCallEvent(
                    functionName="set_skills",
                    functionArguments='{"skill_names": ["alert"]}',
                    result='{"skills_to_activate": ["alert"]}',
                )
            ],
            [],
        ),
        # Without a result the answer's call never ran, so the failed attempt's skills stay active.
        (
            [ToolCallEvent(functionName="set_skills", functionArguments='{"skill_names": ["alert"]}')],
            [{"skill_names": ["metric"]}],
        ),
        # An error result activated nothing either.
        (
            [
                ToolCallEvent(
                    functionName="set_skills", functionArguments='{"skill_names": ["alert"]}', result='{"error": "x"}'
                )
            ],
            [{"skill_names": ["metric"]}],
        ),
    ],
    ids=["no calls", "no set_skills", "own set_skills", "own set_skills that never ran", "own set_skills that failed"],
)
def test_routing_takes_the_failed_attempts_skills_only_when_the_answer_declared_none(
    answer_calls: list[ToolCallEvent], expected: list[dict[str, Any]]
) -> None:
    reader = MagicMock()
    reader.list_items.return_value = _FAILED_ATTEMPT_ITEMS
    result = ChatResult(text_response="done", failed_attempts=1, tool_call_events=answer_calls)

    recovered = recover_failed_attempts(reader, "conv-1", result)

    assert [c.parsed_arguments() for c in recovered.routing_calls(result)] == expected
    # Cleanup still sees every call that ran.
    assert [c.function_name for c in recovered.calls] == ["set_skills", "create_metric"]


def test_recovering_reads_nothing_when_no_attempt_failed() -> None:
    reader = MagicMock()

    recovered = recover_failed_attempts(reader, "conv-1", ChatResult(text_response="done"))

    reader.list_items.assert_not_called()
    assert (recovered.calls, recovered.unconfirmed_skills, recovered.unreadable, recovered.read_s) == (
        [],
        [],
        None,
        0.0,
    )


def test_recovering_reads_the_failed_attempts_and_times_the_read() -> None:
    reader = MagicMock()
    reader.list_items.return_value = _FAILED_ATTEMPT_ITEMS

    with patch("gooddata_eval.core.chat.failed_attempts.time.monotonic", side_effect=[10.0, 12.5]):
        recovered = recover_failed_attempts(reader, "conv-1", ChatResult(text_response="done", failed_attempts=1))

    reader.list_items.assert_called_once_with("conv-1")
    assert [c.function_name for c in recovered.calls] == ["set_skills", "create_metric"]
    assert [c.parsed_arguments() for c in recovered.set_skills_calls] == [{"skill_names": ["metric"]}]
    assert recovered.read_s == 2.5
    assert recovered.unreadable is None


def test_recovering_never_raises_and_says_why_it_could_not_read() -> None:
    reader = MagicMock()
    reader.list_items.side_effect = RuntimeError("boom")

    with patch("gooddata_eval.core.chat.failed_attempts.time.monotonic", side_effect=[1.0, 1.5]):
        recovered = recover_failed_attempts(reader, "conv-1", ChatResult(text_response="done", failed_attempts=1))

    assert recovered.calls == []
    assert recovered.unreadable == "RuntimeError: boom"
    assert recovered.read_s == 0.5
