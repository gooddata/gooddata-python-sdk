# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""Per-turn ``document`` checks of an ``agentic_agent_switcher`` item: drafted, not drafted, last pages removed."""

import copy
import json
from typing import Any
from unittest.mock import patch

import pytest
from gooddata_eval.core.agentic.agent_switcher import AgentSwitcherAssertionError
from gooddata_eval.core.chat.failed_attempts import FailedAttemptCalls
from gooddata_eval.core.models import AgentSwitcherInput, ChatResult, ToolCallEvent
from pydantic import ValidationError

from tests._fixtures import fixture_object
from tests.test_agentic_agent_switcher import _MODULE, _client, _evaluate, _failed_check_names, _item

# Real conversations of one item on ecommerce_demo: a draft on the default agent, three turns on an agent
# without the document skill, then "Drop the last page." back on the default agent. Per turn: the message,
# the reply, the set_skills / draft_document calls with their results, and the types of the parts shown. The
# stored items keep no part body: a document part carries the ref its turn's draft_document call returned, as
# gen-ai sends it.
_FIXTURE = fixture_object("agent_switcher_document_turns.json")
_NO_DOCUMENT_AGENT = "qa30320_s6_nodoc"


def _result(turn: dict[str, Any]) -> ChatResult:
    return ChatResult.model_validate(
        {
            "textResponse": turn["reply"],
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


def _spec(turns: list[dict[str, Any]], documents: list[dict[str, Any] | None]) -> dict[str, Any]:
    spec_turns: list[dict[str, Any]] = []
    previous = turns[0]["agent"]
    for turn, document in zip(turns, documents, strict=True):
        entry: dict[str, Any] = {"message": turn["sent"]}
        if turn["agent"] != previous:
            entry["switch_to"] = turn["agent"]
            previous = turn["agent"]
        if document is not None:
            entry["checks"] = {"document": document}
        spec_turns.append(entry)
    return {"agent_id": turns[0]["agent"], "turns": spec_turns}


_EXPECTED = [
    {"drafted": True},
    {"drafted": False},
    {"drafted": False},
    {"drafted": False},
    {"drafted": True, "removes_last_pages": 1},
]


def _run(turns: list[dict[str, Any]]) -> Any:
    client = _client([_result(turn) for turn in turns], [])
    return _evaluate(client, _item(_spec(turns, _EXPECTED)))


def _failed(turns: list[dict[str, Any]]) -> list[str]:
    with pytest.raises(AgentSwitcherAssertionError) as exc:
        _run(turns)
    return _failed_check_names(exc.value)


def _turns(name: str | None = None) -> list[dict[str, Any]]:
    return copy.deepcopy(_FIXTURE[name or next(iter(_FIXTURE))]["turns"])


def test_the_fixture_switches_away_and_back() -> None:
    for conversation in _FIXTURE.values():
        agents = [turn["agent"] for turn in conversation["turns"]]
        assert agents[1:4] == [_NO_DOCUMENT_AGENT] * 3 and agents[0] == agents[4] != _NO_DOCUMENT_AGENT, agents


@pytest.mark.parametrize("name", sorted(_FIXTURE))
def test_a_real_conversation_passes_every_turn_s_document_check(name: str) -> None:
    outcome = _run(_turns(name))
    assert outcome.runs_passed == 1


def _draft_call(turn: dict[str, Any]) -> dict[str, Any]:
    return next(call for call in turn["tool_calls"] if call["name"] == "draft_document")


def test_a_turn_whose_draft_was_rejected_fails_drafted() -> None:
    turns = _turns()
    _draft_call(turns[4])["result"] = {"status": "error", "message": "The draft could not be applied."}
    assert _failed(turns) == ["turn5_document_drafted", "turn5_document_last_pages_removed"]


def test_a_draft_without_its_document_part_fails_drafted() -> None:
    turns = _turns()
    turns[0]["parts"] = [part for part in turns[0]["parts"] if part["type"] != "document"]
    assert _failed(turns) == ["turn1_document_drafted"]


def test_a_draft_call_on_a_turn_that_must_not_draft_fails_even_when_rejected() -> None:
    turns = _turns()
    turns[1]["tool_calls"] = [{"name": "draft_document", "arguments": {}, "result": {"status": "error"}}]
    assert _failed(turns) == ["turn2_document_not_drafted"]


@pytest.mark.parametrize("part_type", ["document", "report"])
def test_a_document_part_on_a_turn_that_must_not_draft_fails(part_type: str) -> None:
    turns = _turns()
    turns[2]["parts"] = [*turns[2]["parts"], {"type": part_type}]
    assert _failed(turns) == ["turn3_document_not_drafted"]


def test_a_document_part_showing_an_earlier_draft_fails_drafted() -> None:
    turns = _turns()
    earlier = _draft_call(turns[0])["result"]["ref"]
    for part in turns[4]["parts"]:
        if part["type"] == "document":
            part["document_ref"] = earlier
    assert earlier != _draft_call(turns[4])["result"]["ref"]
    assert _failed(turns) == ["turn5_document_drafted"]


def test_a_draft_that_kept_every_page_fails_last_pages_removed() -> None:
    turns = _turns()
    _draft_call(turns[4])["result"]["page_ids"] = list(_draft_call(turns[0])["result"]["page_ids"])
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_a_draft_that_removed_another_page_fails_last_pages_removed() -> None:
    turns = _turns()
    first, last = _draft_call(turns[0])["result"]["page_ids"]
    _draft_call(turns[4])["result"]["page_ids"] = [last]
    assert first != last
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_removing_as_many_pages_as_the_previous_draft_showed_names_the_counts() -> None:
    turns = _turns()
    expected = [*_EXPECTED[:4], {"drafted": True, "removes_last_pages": 2}]
    client = _client([_result(turn) for turn in turns], [])
    with pytest.raises(AgentSwitcherAssertionError) as exc:
        _evaluate(client, _item(_spec(turns, expected)))
    assert _failed_check_names(exc.value) == ["turn5_document_last_pages_removed"]
    assert "the previous draft showed only 2 page(s): removing its last 2 leaves none" in str(exc.value)


def test_the_latest_earlier_draft_is_the_one_pages_are_removed_from() -> None:
    turns = _turns()
    between = copy.deepcopy(_draft_call(turns[0]))
    between["result"] = {**between["result"], "ref": "report_between", "page_ids": ["p_a", "p_b", "p_c"]}
    turns[2]["tool_calls"] = [*turns[2]["tool_calls"], between]
    expected: list[dict[str, Any] | None] = [
        {"drafted": True},
        None,
        None,
        None,
        {"drafted": True, "removes_last_pages": 1},
    ]
    _draft_call(turns[4])["result"]["page_ids"] = ["p_a", "p_b"]
    client = _client([_result(turn) for turn in turns], [])
    assert _evaluate(client, _item(_spec(turns, expected))).runs_passed == 1
    # The same draft read against the first draft (two pages) instead fails.
    _draft_call(turns[4])["result"]["page_ids"] = list(_draft_call(turns[0])["result"]["page_ids"][:1])
    client = _client([_result(turn) for turn in turns], [])
    with pytest.raises(AgentSwitcherAssertionError) as exc:
        _evaluate(client, _item(_spec(turns, expected)))
    assert _failed_check_names(exc.value) == ["turn5_document_last_pages_removed"]


def test_turns_without_a_document_check_keep_the_latest_draft_for_a_later_one() -> None:
    turns = _turns()
    expected: list[dict[str, Any] | None] = [
        {"drafted": True},
        None,
        None,
        None,
        {"drafted": True, "removes_last_pages": 1},
    ]
    client = _client([_result(turn) for turn in turns], [])
    assert _evaluate(client, _item(_spec(turns, expected))).runs_passed == 1


def test_a_draft_without_page_ids_fails_last_pages_removed() -> None:
    turns = _turns()
    del _draft_call(turns[4])["result"]["page_ids"]
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_an_earlier_draft_without_page_ids_fails_last_pages_removed() -> None:
    turns = _turns()
    del _draft_call(turns[0])["result"]["page_ids"]
    del _draft_call(turns[4])["result"]["page_ids"]
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_an_empty_draft_after_removing_every_page_fails() -> None:
    turns = _turns()
    _draft_call(turns[4])["result"]["page_ids"] = []
    expected = [*_EXPECTED[:4], {"drafted": True, "removes_last_pages": 2}]
    client = _client([_result(turn) for turn in turns], [])
    with pytest.raises(AgentSwitcherAssertionError) as exc:
        _evaluate(client, _item(_spec(turns, expected)))
    assert _failed_check_names(exc.value) == ["turn5_document_last_pages_removed"]


def test_a_last_page_hidden_instead_of_removed_fails() -> None:
    turns = _turns()
    first = list(_draft_call(turns[0])["result"]["page_ids"])
    # gen-ai lists a hidden page in page_ids too.
    _draft_call(turns[4])["result"]["page_ids"] = first
    _draft_call(turns[4])["result"]["hidden_page_ids"] = [first[-1]]
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_a_last_page_hidden_and_listed_only_as_hidden_fails() -> None:
    turns = _turns()
    first = list(_draft_call(turns[0])["result"]["page_ids"])
    _draft_call(turns[4])["result"]["page_ids"] = first[:-1]
    _draft_call(turns[4])["result"]["hidden_page_ids"] = [first[-1]]
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_an_unreadable_hidden_page_list_fails_last_pages_removed() -> None:
    turns = _turns()
    _draft_call(turns[4])["result"]["hidden_page_ids"] = "page_x"
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_the_walk_back_to_retried_attempts_stops_at_the_previous_answer() -> None:
    with patch(f"{_MODULE}.recover_failed_attempts", return_value=FailedAttemptCalls()) as recover:
        _run(_turns())
    bounds = [call.kwargs["after_response_id"] for call in recover.call_args_list]
    assert bounds == [None, "r1", "r2", "r3", "r4"], bounds


def test_the_last_page_is_the_last_one_shown_when_the_previous_draft_hid_one() -> None:
    turns = _turns()
    _draft_call(turns[0])["result"]["page_ids"] = ["p_cover", "p_a", "p_b", "p_hidden"]
    _draft_call(turns[0])["result"]["hidden_page_ids"] = ["p_hidden"]
    _draft_call(turns[4])["result"]["page_ids"] = ["p_cover", "p_a", "p_hidden"]
    _draft_call(turns[4])["result"]["hidden_page_ids"] = ["p_hidden"]
    assert _run(turns).runs_passed == 1


def test_a_draft_by_a_retried_attempt_fails_a_turn_that_must_not_draft() -> None:
    retried = FailedAttemptCalls(
        calls=[
            ToolCallEvent.model_validate({"functionName": "draft_document", "functionArguments": "{}", "result": "{}"})
        ]
    )
    # Turn 2's failed attempt drafted server-side; the other turns were sent once.
    reads = [FailedAttemptCalls(), retried, FailedAttemptCalls(), FailedAttemptCalls(), FailedAttemptCalls()]
    with patch(f"{_MODULE}.recover_failed_attempts", side_effect=reads):
        assert _failed(_turns()) == ["turn2_document_not_drafted"]


def test_a_retried_attempt_that_cannot_be_read_back_ends_the_run() -> None:
    unreadable = FailedAttemptCalls(unreadable="HTTPStatusError: 503")
    with patch(f"{_MODULE}.recover_failed_attempts", return_value=unreadable):
        assert _failed(_turns()) == ["turn2_items_read"]


def test_kept_pages_in_another_order_fail() -> None:
    turns = _turns()
    _draft_call(turns[0])["result"]["page_ids"] = ["p_cover", "p_a", "p_b", "p_last"]
    _draft_call(turns[4])["result"]["page_ids"] = ["p_cover", "p_b", "p_a"]
    assert _failed(turns) == ["turn5_document_last_pages_removed"]
    _draft_call(turns[4])["result"]["page_ids"] = ["p_cover", "p_a", "p_b"]
    assert _run(turns).runs_passed == 1


def test_the_last_successful_draft_of_a_turn_is_the_one_read() -> None:
    turns = _turns()
    wrong = copy.deepcopy(_draft_call(turns[4]))
    wrong["result"]["page_ids"] = list(_draft_call(turns[0])["result"]["page_ids"])
    turns[4]["tool_calls"].insert(turns[4]["tool_calls"].index(_draft_call(turns[4])), wrong)
    assert _run(turns).runs_passed == 1
    turns[4]["tool_calls"].reverse()
    assert _failed(turns) == ["turn5_document_last_pages_removed"]


def test_a_legacy_draft_on_a_turn_that_must_not_draft_fails() -> None:
    turns = _turns()
    turns[1]["tool_calls"] = [{"name": "draft_report", "arguments": {}, "result": {"status": "success"}}]
    assert _failed(turns) == ["turn2_document_not_drafted"]


def test_the_document_check_sits_beside_the_skills_check() -> None:
    turns = _turns()
    spec = _spec(turns, _EXPECTED)
    spec["turns"][4]["checks"]["skills_used"] = ["document_builder"]
    items = [
        {"role": "user", "agentId": t["agent"], "responseId": f"r{n}", "skillsInUse": None}
        for n, t in enumerate(turns, start=1)
    ]
    items.append(
        {
            "role": "assistant",
            "agentId": turns[4]["agent"],
            "responseId": "r5",
            "content": {"type": "toolCall", "name": "draft_document"},
            "skillsInUse": [{"name": "document_builder"}],
        }
    )
    _draft_call(turns[4])["result"]["status"] = "error"
    client = _client([_result(turn) for turn in turns], items)
    with pytest.raises(AgentSwitcherAssertionError) as exc:
        _evaluate(client, _item(spec))
    names = _failed_check_names(exc.value)
    # The skill was routed, the draft failed: only the document checks say so.
    assert "turn5_skills_used" not in names and "turn5_document_drafted" in names, names
    assert exc.value.detail["turn5_skills_used"] is True, exc.value.detail


@pytest.mark.parametrize(
    ("turns", "message"),
    [
        (
            [{"message": "m", "checks": {"document": {"drafted": False, "removes_last_pages": 1}}}],
            "needs drafted: true",
        ),
        (
            [{"message": "m", "checks": {"document": {"drafted": True, "removes_last_pages": 1}}}],
            "needs an earlier turn",
        ),
        (
            [
                {"message": "a", "checks": {"document": {"drafted": False}}},
                {"message": "b", "checks": {"document": {"drafted": True, "removes_last_pages": 1}}},
            ],
            "needs an earlier turn",
        ),
        (
            [{"message": "m", "checks": {"document": {"drafted": True, "removes_last_pages": 0}}}],
            "greater than or equal",
        ),
        ([{"message": "m", "checks": {"document": {"drafted": True, "pages": 2}}}], "Extra inputs"),
        ([{"message": "m", "checks": {"document": {}}}], "drafted"),
        ([{"message": "m", "checks": {"document": {"drafted": "no"}}}], "drafted"),
        ([{"message": "m", "checks": {"document": {"drafted": 0}}}], "drafted"),
        (
            [
                {"message": "a", "checks": {"document": {"drafted": True}}},
                {"message": "b", "checks": {"document": {"drafted": True, "removes_last_pages": "1"}}},
            ],
            "removes_last_pages",
        ),
    ],
)
def test_an_unusable_document_check_is_rejected_when_the_item_loads(turns: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        AgentSwitcherInput.model_validate({"agent_id": "a", "turns": turns})
