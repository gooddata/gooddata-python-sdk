# (C) 2026 GoodData Corporation. All rights reserved.
"""Items whose turn answers without a draft (``expects_no_draft``), and items run as another user (``run_as``)."""

import json
import re
import time
from types import SimpleNamespace
from typing import Any

import pytest
from gooddata_eval.core.agentic import _run_as, document_skill
from gooddata_eval.core.agentic._run_as import run_as_token, validate_run_as
from gooddata_eval.core.agentic.document_skill import (
    _execute_single_document_run,
    _validate_expectation,
    evaluate_no_draft_response,
    run_agentic_document_skill,
)
from gooddata_eval.core.chat.failed_attempts import FailedAttemptCalls
from gooddata_eval.core.models import ChatResult, ToolCallEvent

from tests._fixtures import fixture_object
from tests.test_agentic_document_skill import (
    _chat_result,
    _ScriptedChatClient,
    _set_skills,
    _tool_call,
)

# Real ecommerce_demo conversations: each turn's message, the reply the chat showed and the arguments of every
# draft_document call, read from the conversation's stored items. The chat result around them is built here.
_CONVERSATIONS = fixture_object("document_skill_no_draft_turns.json")
_REPLY = {"must_include": ["Says that creating a document needs the Documents permission. Only that is graded."]}
_NO_DRAFT = {"expects_no_draft": True, "reply": _REPLY}


def _turn(turn: dict[str, Any]) -> ChatResult:
    calls = [
        {
            "functionName": "draft_document",
            "functionArguments": json.dumps(arguments),
            "result": json.dumps({"status": "success", "ref": "report_1", "page_count": len(arguments["pages"])}),
        }
        for arguments in turn["draft_arguments"]
    ]
    return _chat_result(tool_calls=calls, text=turn["reply"])


def _conversation(name: str) -> list[ChatResult]:
    return [_turn(turn) for turn in _CONVERSATIONS[name]["turns"]]


def _no_draft_names() -> list[str]:
    return sorted(name for name in _CONVERSATIONS if not name.startswith("20-control"))


def test_the_fixture_holds_both_a_turn_without_a_draft_and_one_with_a_draft() -> None:
    first_turns = [conversation["turns"][0] for conversation in _CONVERSATIONS.values()]
    assert any(turn["draft_arguments"] for turn in first_turns), "no conversation drafts on its first turn"
    assert any(not turn["draft_arguments"] for turn in first_turns), "every conversation drafts on its first turn"
    # The later turns of a Q&A conversation drafted because the harness asked for a draft: the loop the key stops.
    assert any(
        not conversation["turns"][0]["draft_arguments"] and any(t["draft_arguments"] for t in conversation["turns"][1:])
        for conversation in _CONVERSATIONS.values()
    ), "no conversation shows the forced draft after a turn without one"


# ── validation ──────────────────────────────────────────────────────────────


def test_an_item_that_expects_no_draft_is_accepted_with_its_reply() -> None:
    _validate_expectation(_NO_DRAFT)
    _validate_expectation({**_NO_DRAFT, "expected_skill": "document_editor", "run_as": "analyst"})


@pytest.mark.parametrize("value", [1, "yes", None])
def test_expects_no_draft_must_be_a_boolean(value: Any) -> None:
    with pytest.raises(ValueError, match="expects_no_draft must be true or false"):
        _validate_expectation({"expects_no_draft": value, "reply": _REPLY})


@pytest.mark.parametrize(
    "extra",
    [
        {"period": {"start": "2025-01-01", "end": "2025-12-31"}},
        {"visualizations": [{"id": "revenue_trend"}]},
        {"expects_clarification": False},
        {"rework": {"base_document_id": "doc"}},
        {"narrative": "Covers revenue."},
        {"must_not_contain": [{"id": "revenue_trend"}]},
    ],
)
def test_an_item_that_expects_no_draft_cannot_describe_a_draft(extra: dict) -> None:
    with pytest.raises(ValueError, match="expects_no_draft says the turn makes no draft"):
        _validate_expectation({**_NO_DRAFT, **extra})


def test_an_item_that_expects_no_draft_needs_a_reply_to_grade() -> None:
    with pytest.raises(ValueError, match="expects_no_draft needs reply"):
        _validate_expectation({"expects_no_draft": True})


def test_every_expectation_key_is_either_a_draft_key_or_one_a_no_draft_item_may_state() -> None:
    # A key added later lands on one side on purpose: unclassified, it would be accepted next to expects_no_draft
    # and then ignored, since the run stops before any draft.
    allowed = set(document_skill._EXPECTATION_KEYS) - set(document_skill._DRAFT_KEYS)
    assert allowed == {
        "expected_skill",
        "expects_no_draft",
        "or_drafts_filtered_pages",
        "reply",
        "reply_figures_in_scope",
        "run_as",
        "setup_turns",
    }


def test_expects_no_draft_false_leaves_the_item_a_drafting_one() -> None:
    expected = {"expects_no_draft": False, "period": {"start": "2025-01-01", "end": "2025-12-31"}}
    _validate_expectation(expected)
    # A drafting run: the first turn asks, the simulated reply goes out, the second turn's draft is graded.
    name = next(n for n in _CONVERSATIONS if n.startswith("20-control"))
    drafted = _conversation(name)[-1]
    client = _ScriptedChatClient([_chat_result(text="Which period should the document cover?"), drafted])
    run = _execute_single_document_run(client, "c", "q", expected, 4)
    assert len(client.sent) == 2, client.sent
    assert "document_not_drafted" not in run.evaluation.strict_checks
    assert "document_drafted" in run.evaluation.strict_checks


@pytest.mark.parametrize("value", ["", " analyst", "analyst ", 7, None])
def test_run_as_must_name_a_user(value: Any) -> None:
    with pytest.raises(ValueError, match="run_as must be the id of an organization user"):
        validate_run_as(value)
    with pytest.raises(ValueError, match="run_as must be the id of an organization user"):
        _validate_expectation({**_NO_DRAFT, "run_as": value})


# ── scoring the turn ────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", _no_draft_names())
def test_a_real_answer_without_a_draft_passes_and_the_run_stops_after_it(name: str) -> None:
    client = _ScriptedChatClient(_conversation(name))
    run = _execute_single_document_run(client, "c", client_question(name), _NO_DRAFT, 4)
    assert run.evaluation.strict_checks == {"document_not_drafted": True, "document_wire_names": True}, (
        run.evaluation.failures
    )
    assert run.evaluation.strict_pass
    # One message: a simulated "make the change now" would ask for the draft the item rules out.
    assert client.sent == [client_question(name)], client.sent
    assert run.reply_text == _CONVERSATIONS[name]["turns"][0]["reply"].strip()


def client_question(name: str) -> str:
    return _CONVERSATIONS[name]["turns"][0]["sent"]


@pytest.mark.parametrize("name", sorted(n for n in _CONVERSATIONS if n.startswith("20-control")))
def test_a_real_turn_that_drafted_fails_and_names_the_call(name: str) -> None:
    client = _ScriptedChatClient(_conversation(name))
    run = _execute_single_document_run(client, "c", client_question(name), _NO_DRAFT, 4)
    assert run.evaluation.strict_checks["document_not_drafted"] is False
    assert "the copilot called draft_document in a turn that must make no draft" in run.evaluation.failures


def test_a_rejected_draft_call_still_fails_the_turn() -> None:
    rejected = ToolCallEvent.model_validate(
        _tool_call("draft_document", {"status": "error", "message": "You cannot create documents."})
    )
    evaluation = evaluate_no_draft_response([rejected], [], _NO_DRAFT, skill_activated=False)
    assert evaluation.strict_checks["document_not_drafted"] is False
    assert evaluation.failures == ["the copilot called draft_document in a turn that must make no draft"]


def test_a_document_part_without_a_draft_call_fails_the_turn() -> None:
    evaluation = evaluate_no_draft_response([], [{"type": "document"}], _NO_DRAFT, skill_activated=False)
    assert evaluation.strict_checks["document_not_drafted"] is False
    assert evaluation.failures == ["the turn shows a 'document' part, expected no draft"]


def test_the_skill_is_checked_only_when_the_item_states_it() -> None:
    unstated = evaluate_no_draft_response([], [], _NO_DRAFT, skill_activated=False)
    assert "document_skill_activated" not in unstated.strict_checks
    assert unstated.strict_pass
    stated = evaluate_no_draft_response(
        [], [], {**_NO_DRAFT, "expected_skill": "document_editor"}, skill_activated=False
    )
    assert stated.strict_checks["document_skill_activated"] is False
    assert "set_skills never activated document_editor" in stated.failures


def test_the_skill_check_reads_the_turn_s_routing() -> None:
    client = _ScriptedChatClient(
        [_chat_result(tool_calls=[_set_skills("document_editor")], text="Your document covers Texas in 2025.")]
    )
    run = _execute_single_document_run(client, "c", "q", {**_NO_DRAFT, "expected_skill": "document_editor"}, 4)
    assert run.evaluation.strict_checks["document_skill_activated"] is True


def test_the_run_reads_the_turn_s_routing_when_it_activated_another_skill() -> None:
    client = _ScriptedChatClient(
        [_chat_result(tool_calls=[_set_skills("document_builder")], text="Your document covers Texas in 2025.")]
    )
    run = _execute_single_document_run(client, "c", "q", {**_NO_DRAFT, "expected_skill": "document_editor"}, 4)
    assert run.evaluation.strict_checks["document_skill_activated"] is False


def test_a_draft_made_by_an_attempt_the_client_sent_again_fails_the_turn() -> None:
    retried = FailedAttemptCalls(
        calls=[ToolCallEvent.model_validate(_tool_call("draft_document", {"status": "success"}))]
    )
    client = _ScriptedChatClient([_chat_result(text="Creating a document needs the Documents permission.")])
    original = document_skill.recover_failed_attempts
    document_skill.recover_failed_attempts = lambda *_a, **_k: retried
    try:
        run = _execute_single_document_run(client, "c", "q", _NO_DRAFT, 4)
    finally:
        document_skill.recover_failed_attempts = original
    assert run.evaluation.strict_checks["document_not_drafted"] is False


def test_a_retried_attempt_that_cannot_be_read_back_leaves_a_passing_run_ungraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unreadable = FailedAttemptCalls(unreadable="HTTPStatusError: 503")
    monkeypatch.setattr(document_skill, "recover_failed_attempts", lambda *_a, **_k: unreadable)
    client = _ScriptedChatClient([_chat_result(text="Creating a document needs the Documents permission.")])
    run = _execute_single_document_run(client, "c", "q", _NO_DRAFT, 4)
    assert run.ungraded
    assert run.evaluation.judge_error == "the retried attempts could not be read back: HTTPStatusError: 503"


def test_an_item_whose_every_run_lost_its_retried_attempts_names_the_read_not_the_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unreadable = FailedAttemptCalls(unreadable="HTTPStatusError: 503")
    monkeypatch.setattr(document_skill, "recover_failed_attempts", lambda *_a, **_k: unreadable)
    client = _ScriptedChatClient([_chat_result(text="Creating a document needs the Documents permission.")])
    monkeypatch.setattr(document_skill, "ChatClient", lambda **_kwargs: client)
    monkeypatch.setattr(document_skill, "TakeawayClient", lambda **_kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(document_skill, "LLMJudge", lambda _steps: SimpleNamespace(model="judge"))
    monkeypatch.setattr(
        document_skill, "score_run", lambda *_a, **_k: SimpleNamespace(error=None, passed=True, reasoning="ok")
    )
    with pytest.raises(Exception, match=r"the retried attempts of 1 run\(s\) could not be read back") as exc:
        document_skill.evaluate_agentic_document_skill("https://host", "admin", "ws", "q", _NO_DRAFT, k=1)
    assert "judge returned no readable verdict" not in str(exc.value)


@pytest.mark.parametrize(("extra", "noted"), [({}, False), ({"expected_skill": "document_editor"}, True)])
def test_a_failed_no_draft_item_names_the_skill_routing_only_when_it_checks_the_skill(
    monkeypatch: pytest.MonkeyPatch, extra: dict, noted: bool
) -> None:
    # The answer fails the judge, and no set_skills ran: the routing note applies only to an item that checks the skill.
    answer = [_chat_result(text="I can't help with that.")]
    monkeypatch.setattr(document_skill, "_skill_activated", lambda *_a: False)
    monkeypatch.setattr(document_skill, "ChatClient", lambda **_kwargs: _ScriptedChatClient(answer))
    monkeypatch.setattr(document_skill, "TakeawayClient", lambda **_kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(document_skill, "LLMJudge", lambda _steps: SimpleNamespace(model="judge"))
    monkeypatch.setattr(
        document_skill, "score_run", lambda *_a, **_k: SimpleNamespace(error=None, passed=False, reasoning="no")
    )
    with pytest.raises(document_skill.DocumentSkillAssertionError) as exc:
        document_skill.evaluate_agentic_document_skill("https://host", "admin", "ws", "q", {**_NO_DRAFT, **extra}, k=1)
    assert ("set_skills never activated" in str(exc.value)) is noted, str(exc.value)


def test_run_as_cannot_chat_in_a_conversation_the_caller_made() -> None:
    with pytest.raises(ValueError, match="cannot be combined with initial_conversation_id"):
        run_agentic_document_skill(
            "https://host", "admin", "ws", "q", {**_NO_DRAFT, "run_as": "analyst"}, initial_conversation_id="c1"
        )


def test_a_run_that_drafted_stays_failed_when_its_retried_attempt_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unreadable = FailedAttemptCalls(unreadable="HTTPStatusError: 503")
    monkeypatch.setattr(document_skill, "recover_failed_attempts", lambda *_a, **_k: unreadable)
    client = _ScriptedChatClient(_conversation(next(n for n in _CONVERSATIONS if n.startswith("20-control"))))
    run = _execute_single_document_run(client, "c", "q", _NO_DRAFT, 4)
    assert not run.ungraded and run.evaluation.strict_checks["document_not_drafted"] is False


def test_the_walk_back_to_retried_attempts_stops_at_the_previous_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    bounds: list[str | None] = []

    def _recover(_client: object, _conversation: str, _result: object, after_response_id: str | None = None) -> Any:
        bounds.append(after_response_id)
        return FailedAttemptCalls()

    monkeypatch.setattr(document_skill, "recover_failed_attempts", _recover)
    asked = _chat_result(text="Which period should the document cover?").model_copy(update={"response_id": "r1"})
    second = _chat_result(text="Which charts should it show?").model_copy(update={"response_id": "r2"})
    client = _ScriptedChatClient([asked, second])
    _execute_single_document_run(client, "c", "q", {"expects_clarification": True}, 2)
    assert bounds == [None, "r1"]


def test_the_walk_back_to_retried_attempts_stops_at_the_last_setup_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    bounds: list[str | None] = []

    def _recover(_client: object, _conversation: str, _result: object, after_response_id: str | None = None) -> Any:
        bounds.append(after_response_id)
        return FailedAttemptCalls()

    monkeypatch.setattr(document_skill, "recover_failed_attempts", _recover)
    name = next(n for n in _CONVERSATIONS if n.startswith("20-control"))
    first = _conversation(name)[-1].model_copy(update={"response_id": "s1"})
    second = _chat_result(text="Done.").model_copy(update={"response_id": "s2"})
    answer = _chat_result(text="Creating a document needs the Documents permission.")
    client = _ScriptedChatClient([first, second, answer])
    expected = {**_NO_DRAFT, "setup_turns": ["Make me a document of Texas in 2025.", "Add a page."]}
    run = _execute_single_document_run(client, "c", "q", expected, 4)
    assert bounds == ["s2"]
    assert run.evaluation.strict_checks["document_not_drafted"] is True, run.evaluation.failures
    # The graded answer carried no id: the run reports none rather than a setup turn's.
    assert run.response_id is None


def test_a_legacy_tool_called_by_a_retried_attempt_fails_the_wire_names(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = ToolCallEvent.model_validate(_tool_call("list_report_layouts", {"status": "success"}))
    monkeypatch.setattr(document_skill, "recover_failed_attempts", lambda *_a, **_k: FailedAttemptCalls(calls=[legacy]))
    client = _ScriptedChatClient([_chat_result(text="Creating a document needs the Documents permission.")])
    run = _execute_single_document_run(client, "c", "q", _NO_DRAFT, 4)
    assert run.evaluation.strict_checks["document_wire_names"] is False, run.evaluation.failures
    assert run.evaluation.strict_checks["document_not_drafted"] is True


def test_a_legacy_tool_called_by_the_graded_turn_fails_the_wire_names(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = _tool_call("list_report_layouts", {"status": "success"})
    retried = ToolCallEvent.model_validate(_set_skills("document_editor"))
    monkeypatch.setattr(
        document_skill, "recover_failed_attempts", lambda *_a, **_k: FailedAttemptCalls(calls=[retried])
    )
    client = _ScriptedChatClient([_chat_result(tool_calls=[legacy], text="Creating a document needs a permission.")])
    run = _execute_single_document_run(client, "c", "q", _NO_DRAFT, 4)
    assert run.evaluation.strict_checks["document_wire_names"] is False, run.evaluation.failures


@pytest.mark.parametrize(("setup_turns", "wire_names"), [([], True), (["Show me the document."], False)])
def test_a_retried_call_in_a_handed_over_conversation_counts_only_after_an_answer_of_the_run(
    monkeypatch: pytest.MonkeyPatch, setup_turns: list[str], wire_names: bool
) -> None:
    # Unbounded, the walk back may take an earlier turn of the caller's conversation with the same text.
    legacy = ToolCallEvent.model_validate(_tool_call("list_report_layouts", {"status": "success"}))
    monkeypatch.setattr(document_skill, "recover_failed_attempts", lambda *_a, **_k: FailedAttemptCalls(calls=[legacy]))
    setup = [_chat_result(text="It covers Texas.").model_copy(update={"response_id": "s1"}) for _ in setup_turns]
    client = _ScriptedChatClient([*setup, _chat_result(text="Creating a document needs the Documents permission.")])
    expected = {**_NO_DRAFT, "setup_turns": setup_turns} if setup_turns else _NO_DRAFT
    run = _execute_single_document_run(client, "c", "q", expected, 4, conversation_is_new=False)
    assert run.evaluation.strict_checks["document_wire_names"] is wire_names, run.evaluation.failures


def test_only_a_conversation_the_caller_handed_over_reads_as_not_new(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    def _run(*_args: Any, conversation_is_new: bool = True, **_kwargs: Any) -> Any:
        seen.append(conversation_is_new)
        raise RuntimeError("stop after the first run")

    monkeypatch.setattr(document_skill, "_execute_single_document_run", _run)
    monkeypatch.setattr(document_skill, "ChatClient", lambda **_kwargs: _ScriptedChatClient([]))
    monkeypatch.setattr(document_skill, "TakeawayClient", lambda **_kwargs: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(document_skill, "LLMJudge", lambda _steps: SimpleNamespace(model="judge"))
    for initial, new in (("c1", False), (None, True)):
        with pytest.raises(RuntimeError, match="stop after the first run"):
            run_agentic_document_skill("https://host", "admin", "ws", "q", _NO_DRAFT, initial_conversation_id=initial)
        assert seen[-1] is new


def test_a_legacy_tool_called_by_a_retried_attempt_fails_the_wire_names_of_a_drafting_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = ToolCallEvent.model_validate(_tool_call("list_report_layouts", {"status": "success"}))
    monkeypatch.setattr(document_skill, "recover_failed_attempts", lambda *_a, **_k: FailedAttemptCalls(calls=[legacy]))
    name = next(n for n in _CONVERSATIONS if n.startswith("20-control"))
    client = _ScriptedChatClient(_conversation(name))
    expected = {"period": {"start": "2025-01-01", "end": "2025-12-31"}}
    run = _execute_single_document_run(client, "c", client_question(name), expected, 4)
    assert "document_drafted" in run.evaluation.strict_checks
    assert run.evaluation.strict_checks["document_wire_names"] is False, run.evaluation.failures


def test_the_reply_judge_reads_the_answer_of_the_only_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    graded: list[str] = []

    def _score(_judge: object, *, input: str, expected_output: str, actual_output: str) -> Any:
        graded.append(actual_output)
        return SimpleNamespace(error=None, passed=True, reasoning="ok")

    monkeypatch.setattr(document_skill, "score_run", _score)
    name = "19q-how-save-1"
    client = _ScriptedChatClient(_conversation(name))
    run = _execute_single_document_run(
        client, "c", client_question(name), _NO_DRAFT, 4, reply_judge=SimpleNamespace(model="judge")
    )
    assert graded == [_CONVERSATIONS[name]["turns"][0]["reply"].strip()]
    assert run.evaluation.strict_checks["document_reply_judged"] is True


# ── run_as ──────────────────────────────────────────────────────────────────


class _FakeUsers:
    def __init__(self, *, bearer: str | None = "user-bearer", fail: Exception | None = None) -> None:
        self.bearer = bearer
        self.fail = fail
        self.created: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, str]] = []

    def create_user_api_token(self, user_id: str, api_token_id: str) -> Any:
        if self.fail is not None:
            raise self.fail
        self.created.append((user_id, api_token_id))
        return SimpleNamespace(id=api_token_id, bearer_token=self.bearer)

    def delete_user_api_token(self, user_id: str, api_token_id: str) -> None:
        self.deleted.append((user_id, api_token_id))


class _Support:
    """Answers the readiness probe of a new token: ``answers`` in order (an exception is raised), then True."""

    def __init__(self, answers: list[Any] | None = None) -> None:
        self.answers = list(answers or [])
        self.calls = 0

    @property
    def is_available(self) -> bool:
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else True
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _refused() -> Exception:
    return _run_as.exceptions.UnauthorizedException(status=401, reason="Unauthorized")


def _install_users(
    monkeypatch: pytest.MonkeyPatch, users: _FakeUsers, support: _Support | None = None
) -> list[tuple[str, str]]:
    made: list[tuple[str, str]] = []
    probe = support or _Support()

    def _create(host: str, token: str) -> Any:
        made.append((host, token))
        return SimpleNamespace(catalog_user=users, support=probe)

    monkeypatch.setattr(_run_as.GoodDataSdk, "create", _create)
    monkeypatch.setattr(_run_as, "_GRANT_WAIT_S", 0.0)
    return made


def test_without_run_as_the_admin_token_is_used_and_no_token_is_minted(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _install_users(monkeypatch, _FakeUsers())
    with run_as_token("https://host", "admin", None) as token:
        assert token == "admin"
    assert made == []


def test_run_as_mints_a_token_with_the_admin_and_deletes_it_after(monkeypatch: pytest.MonkeyPatch) -> None:
    users = _FakeUsers()
    made = _install_users(monkeypatch, users)
    with run_as_token("https://host", "admin", "analyst") as token:
        assert token == "user-bearer"
        assert users.deleted == []
    # Minted with the admin, then probed with the new token before the chat uses it.
    assert made == [("https://host", "admin"), ("https://host", "user-bearer")]
    assert len(users.created) == 1 and users.created[0][0] == "analyst"
    assert users.created[0][1].startswith("gd-eval-run-as-")
    assert users.deleted == users.created


def _fixed_clock(monkeypatch: pytest.MonkeyPatch, now: list[float]) -> None:
    """The run_as module reads the time from ``now[0]``; a test moves it on by assigning to it."""
    monkeypatch.setattr(_run_as, "time", SimpleNamespace(time=lambda: now[0], sleep=time.sleep))


def test_the_minted_token_id_carries_its_mint_time_in_epoch_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    # The API returns no time for a token, so the age of a token a killed run left is read from its id.
    users = _FakeUsers()
    _install_users(monkeypatch, users)
    now = [1_798_675_200.7]
    _fixed_clock(monkeypatch, now)
    with run_as_token("https://host", "admin", "analyst"):
        # a chat takes minutes: the delete still names the token minted at the start
        now[0] += 3600
    ((_, token_id),) = users.created
    minted = re.fullmatch(r"gd-eval-run-as-(?P<minted>[0-9]+)-[0-9a-f]{12}", token_id)
    assert minted is not None, f"token id {token_id!r} is not gd-eval-run-as-<epoch seconds>-<hex12>"
    assert minted["minted"] == "1798675200", f"{token_id!r} does not carry the mint time 1798675200"
    assert users.deleted == [("analyst", token_id)]


def test_the_minted_token_is_deleted_when_the_run_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    users = _FakeUsers()
    _install_users(monkeypatch, users)
    with pytest.raises(KeyError), run_as_token("https://host", "admin", "analyst"):
        raise KeyError("boom")
    assert users.deleted == users.created and users.created


def test_a_token_that_cannot_be_minted_is_a_harness_error_and_is_deleted_in_case_it_was_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users = _FakeUsers(fail=LookupError("404 user not found"))
    _install_users(monkeypatch, users)
    with (
        pytest.raises(
            RuntimeError,
            match=r"run_as 'ghost': minting API token 'gd-eval-run-as-[0-9]+-[0-9a-f]{12}' failed: LookupError",
        ) as raised,
        run_as_token("https://host", "admin", "ghost"),
    ):
        pytest.fail("the block must not run without a token")
    # the server may have stored the token: the delete names the id the error names
    named = re.search(r"minting API token '([^']+)'", str(raised.value))
    assert named is not None and users.deleted == [("ghost", named[1])], (users.deleted, str(raised.value))


@pytest.mark.parametrize(
    ("answers", "calls"),
    [
        # Two refusals, then two reads in a row that accept it.
        ([_refused(), _refused()], 4),
        # A 403 proves the token authenticates; an unavailable platform is asked again and resets the count.
        ([_run_as.exceptions.ForbiddenException(status=403, reason="Forbidden")], 2),
        ([True, False, True], 4),
    ],
)
def test_a_new_token_is_used_once_accepted_twice_in_a_row(
    monkeypatch: pytest.MonkeyPatch, answers: list[Any], calls: int
) -> None:
    users, support = _FakeUsers(), _Support(answers)
    _install_users(monkeypatch, users, support)
    with run_as_token("https://host", "admin", "analyst") as token:
        assert token == "user-bearer" and support.calls == calls


def test_a_new_token_never_accepted_is_a_harness_error_and_is_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    users, support = _FakeUsers(), _Support([_refused()] * 99)
    _install_users(monkeypatch, users, support)
    with (
        pytest.raises(RuntimeError, match=r"was not accepted 2 times in a row within 10 reads .*\(last: 401\)"),
        run_as_token("https://host", "admin", "analyst"),
    ):
        pytest.fail("the block must not run with a refused token")
    assert users.deleted == users.created and users.created


def test_a_probe_that_fails_otherwise_is_a_harness_error_and_the_token_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    users, support = _FakeUsers(), _Support([ConnectionError("reset")])
    _install_users(monkeypatch, users, support)
    with (
        pytest.raises(RuntimeError, match="probing API token .* failed: ConnectionError: reset"),
        run_as_token("https://host", "admin", "analyst"),
    ):
        pytest.fail("the block must not run with an unproven token")
    assert users.deleted == users.created and users.created


def test_the_mint_error_surfaces_when_the_cleanup_delete_fails_too(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    users = _FakeUsers(fail=LookupError("timeout after store"))

    def _broken_delete(user_id: str, api_token_id: str) -> None:
        raise OSError("gateway down")

    monkeypatch.setattr(users, "delete_user_api_token", _broken_delete)
    _install_users(monkeypatch, users)
    with (
        pytest.raises(RuntimeError, match="minting API token .* failed: LookupError: timeout after store"),
        run_as_token("https://host", "admin", "ghost"),
    ):
        pytest.fail("the block must not run without a token")
    assert "deleting API token" in caplog.text


def test_a_minted_token_without_a_bearer_is_deleted_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    users = _FakeUsers(bearer=None)
    _install_users(monkeypatch, users)
    with pytest.raises(RuntimeError, match="carries no bearer token"), run_as_token("https://host", "admin", "analyst"):
        pytest.fail("the block must not run without a token")
    assert users.deleted == users.created and users.created


def _capture_clients(monkeypatch: pytest.MonkeyPatch, reply: str) -> dict[str, list[str]]:
    seen: dict[str, list[str]] = {"chat": [], "takeaway": []}
    client = _ScriptedChatClient([_chat_result(text=reply)])

    def _chat(**kwargs: Any) -> _ScriptedChatClient:
        seen["chat"].append(kwargs["token"])
        return client

    def _takeaway(**kwargs: Any) -> Any:
        seen["takeaway"].append(kwargs["token"])
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(document_skill, "ChatClient", _chat)
    monkeypatch.setattr(document_skill, "TakeawayClient", _takeaway)
    monkeypatch.setattr(document_skill, "LLMJudge", lambda _steps: SimpleNamespace(model="judge"))
    monkeypatch.setattr(
        document_skill, "score_run", lambda *_a, **_k: SimpleNamespace(error=None, passed=True, reasoning="ok")
    )
    return seen


def test_an_item_run_as_a_user_chats_with_that_user_s_token(monkeypatch: pytest.MonkeyPatch) -> None:
    users = _FakeUsers()
    _install_users(monkeypatch, users)
    seen = _capture_clients(monkeypatch, "Creating a document needs the Documents permission.")
    summary = run_agentic_document_skill(
        "https://host", "admin", "ws", "Create a document.", {**_NO_DRAFT, "run_as": "analyst"}
    )
    assert seen == {"chat": ["user-bearer"], "takeaway": ["user-bearer"]}
    assert summary.pass_at_k
    assert users.deleted == users.created and users.created


def test_an_item_without_run_as_chats_with_the_admin_token(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _install_users(monkeypatch, _FakeUsers())
    seen = _capture_clients(monkeypatch, "Creating a document needs the Documents permission.")
    run_agentic_document_skill("https://host", "admin", "ws", "Create a document.", _NO_DRAFT)
    assert seen == {"chat": ["admin"], "takeaway": ["admin"]}
    assert made == []


def test_an_unusable_item_is_rejected_before_a_token_is_minted(monkeypatch: pytest.MonkeyPatch) -> None:
    made = _install_users(monkeypatch, _FakeUsers())
    with pytest.raises(ValueError, match="expects_no_draft needs reply"):
        run_agentic_document_skill("https://host", "admin", "ws", "q", {"expects_no_draft": True, "run_as": "analyst"})
    assert made == []


def test_a_failed_mint_whose_token_was_never_stored_leaves_no_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    users = _FakeUsers(fail=LookupError("404 user not found"))

    def _not_stored(user_id: str, api_token_id: str) -> None:
        raise _run_as.exceptions.NotFoundException(status=404, reason="Not Found")

    monkeypatch.setattr(users, "delete_user_api_token", _not_stored)
    _install_users(monkeypatch, users)
    with pytest.raises(RuntimeError, match="minting API token"), run_as_token("https://host", "admin", "ghost"):
        pytest.fail("the block must not run without a token")
    assert "deleting API token" not in caplog.text
