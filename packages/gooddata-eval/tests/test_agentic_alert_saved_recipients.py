# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""Alert recipients scored on the stored alert, not on the arguments of the create call."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from gooddata_eval.core.agentic._alert_update import AutomationApi, SavedRecipients
from gooddata_eval.core.agentic.alert_skill import (
    AlertRunResult,
    AlertSkillAssertionError,
    _normalize_expected_output,
    _resolve_user_email,
    _saved_recipients_match,
    _scored_checks,
    evaluate_agentic_alert_skill,
    run_agentic_alert_skill,
)
from gooddata_eval.core.agentic.alert_skill import (
    # Bound at import, before conftest replaces the module attribute for every test.
    _read_saved_recipients as _real_read_saved_recipients,
)
from gooddata_eval.core.models import AgenticEvalOutcome, ChatResult

from tests.conftest import StoredAlert

_CREATE_ARGS = {"metric_id": "net_sales", "operator": "LESS_THAN", "threshold": 1000}
_ITEM = {"Metric": "Net Sales (net_sales)", "Operator": "LESS_THAN", "Threshold": "1000"}


def _saved(internal: tuple = (), external: tuple = ()) -> SavedRecipients:
    return SavedRecipients(internal=internal, external=external)


def _match(
    recipients: str, saved: SavedRecipients, current_user_id: str | None = None, current_user_email: str | None = None
) -> bool:
    expected = _normalize_expected_output({**_ITEM, "Recipient(s)": recipients})
    return _saved_recipients_match(expected, saved, current_user_id, current_user_email)


# --- matching the stored recipients ----------------------------------------------------------


@pytest.mark.parametrize(
    ("recipients", "saved", "passes"),
    [
        # A user the expected address names, stored by their id.
        ("a@x.com", _saved(internal=(("user.a", "a@x.com"),)), True),
        # The address kept as an external recipient, in another letter case.
        ("a@x.com", _saved(external=("A@X.com",)), True),
        # One person stored twice, as their user and as their address.
        ("a@x.com", _saved(internal=(("user.a", "a@x.com"),), external=("a@x.com",)), True),
        ("a@x.com, b@x.com", _saved(internal=(("user.a", "a@x.com"),), external=("b@x.com",)), True),
        # Someone missing.
        ("a@x.com, b@x.com", _saved(internal=(("user.a", "a@x.com"),)), False),
        # Someone extra: a stranger's user, or an address next to the right user.
        ("a@x.com", _saved(internal=(("user.a", "a@x.com"), ("stranger", "s@x.com"))), False),
        ("a@x.com", _saved(internal=(("user.a", "a@x.com"),), external=("x@ext.com",)), False),
        # A user whose email is unknown cannot be the expected address.
        ("a@x.com", _saved(internal=(("user.a", None),)), False),
        # An external address is never matched to a user by its local part.
        ("x@external-domain.com", _saved(internal=(("x", "x@example.com"),)), False),
        ("x@external-domain.com", _saved(external=("x@external-domain.com",)), True),
        ("a@x.com", _saved(), False),
        # One address listed twice, in another letter case, names one person.
        ("a@x.com, A@x.com", _saved(external=("a@x.com",)), True),
    ],
    ids=[
        "user-by-email",
        "external-other-case",
        "same-person-twice",
        "user-and-external",
        "missing",
        "extra-user",
        "extra-external",
        "user-without-email",
        "local-part-is-not-a-match",
        "external-kept",
        "nobody",
        "expected-twice",
    ],
)
def test_stored_recipients_match_exactly_the_expected_emails(
    recipients: str, saved: SavedRecipients, passes: bool
) -> None:
    assert _match(recipients, saved) is passes


def test_me_is_the_current_user_by_id() -> None:
    assert _match("me", _saved(internal=(("admin", None),)), current_user_id="admin")
    assert not _match("me", _saved(internal=(("someone", None),)), current_user_id="admin")
    assert not _match("me", _saved(internal=(("admin", None), ("someone", None))), current_user_id="admin")
    assert not _match("me", _saved(internal=(("admin", None),)), current_user_id=None)


def test_me_stored_with_their_own_address_is_one_recipient() -> None:
    saved = _saved(internal=(("admin", "admin@x.com"),), external=("Admin@x.com",))
    assert _match("me", saved, current_user_id="admin")


@pytest.mark.parametrize(
    "saved",
    [
        _saved(internal=(("admin", "owner@x.com"),), external=("owner@x.com",)),
        _saved(internal=(("admin", "owner@x.com"),)),
        _saved(internal=(("admin", None),), external=("owner@x.com",)),
    ],
    ids=["user-and-address", "user-with-that-email", "user-and-address-without-user-email"],
)
def test_me_and_my_own_address_both_match_the_owner(saved: SavedRecipients) -> None:
    assert _match("me, owner@x.com", saved, current_user_id="admin")


def test_me_and_my_own_address_still_reject_someone_extra() -> None:
    saved = _saved(internal=(("admin", "owner@x.com"), ("user.b", "b@x.com")), external=("owner@x.com",))
    assert not _match("me, owner@x.com", saved, current_user_id="admin")


def test_me_stored_only_as_the_owners_address_is_the_owner() -> None:
    # The server keeps the address over the same member's id, so the owner may be stored as an address alone.
    saved = _saved(external=("Owner@x.com",))
    assert _match("me", saved, current_user_id="admin", current_user_email="owner@x.com")
    assert not _match("me", saved, current_user_id="admin")
    assert not _match("me", saved, current_user_id="admin", current_user_email="someone@x.com")
    assert not _match(
        "me", _saved(external=("owner@x.com", "b@x.com")), current_user_id="admin", current_user_email="owner@x.com"
    )


def test_me_and_an_email_need_both() -> None:
    saved = _saved(internal=(("admin", None), ("user.a", "a@x.com")))
    assert _match("me, a@x.com", saved, current_user_id="admin")
    assert not _match("me, a@x.com, b@x.com", saved, current_user_id="admin")


def test_an_item_without_recipients_matches_any_stored_alert() -> None:
    expected = _normalize_expected_output(_ITEM)
    assert _saved_recipients_match(expected, _saved(external=("anyone@x.com",)))


# --- reading the stored alert ----------------------------------------------------------------


def _api(handler: Callable[[httpx.Request], httpx.Response]) -> AutomationApi:
    return AutomationApi("http://host/", "tok", "ws1", transport=httpx.MockTransport(handler))


def _stored_body() -> dict[str, Any]:
    return {
        "data": {
            "id": "alert-1",
            "type": "automation",
            "attributes": {"title": "t", "externalRecipients": [{"email": "x@ext.com"}]},
            "relationships": {
                "recipients": {"data": [{"id": "user.a", "type": "user"}, {"id": "nomail", "type": "user"}]}
            },
        },
        "included": [
            {"id": "user.a", "type": "user", "attributes": {"email": "a@x.com"}},
            {"id": "nomail", "type": "user", "attributes": {}},
        ],
    }


def test_recipients_are_read_with_the_email_of_each_user() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_stored_body())

    saved = _api(handler).recipients("alert-1")
    assert saved == _saved(internal=(("user.a", "a@x.com"), ("nomail", None)), external=("x@ext.com",))
    assert requests[0].url.path == "/api/v1/entities/workspaces/ws1/automations/alert-1"
    assert requests[0].url.params["include"] == "recipients"


def test_an_alert_without_recipients_reads_empty() -> None:
    body = {"data": {"id": "alert-1", "attributes": {"title": "t"}, "relationships": {}}}
    assert _api(lambda _r: httpx.Response(200, json=body)).recipients("alert-1") == _saved()


def test_a_missing_alert_reads_none() -> None:
    assert _api(lambda _r: httpx.Response(404)).recipients("alert-1") is None


def test_a_failed_read_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        _api(lambda _r: httpx.Response(500)).recipients("alert-1")


@pytest.mark.parametrize(
    "body",
    [
        {"data": None},
        {"data": {"attributes": {}, "relationships": {"recipients": {"data": [{"type": "user"}]}}}},
        {"data": {"attributes": {"externalRecipients": [{"name": "x"}]}, "relationships": {}}},
        {"data": {"attributes": {"externalRecipients": "x@ext.com"}, "relationships": {}}},
        {"data": {"attributes": ["x"], "relationships": {}}},
        {"data": {"attributes": {}, "relationships": ["recipients"]}},
        {"data": {"attributes": {}, "relationships": {"recipients": ["user.a"]}}},
        {"data": {"attributes": {}, "relationships": {"recipients": {"data": {}}}}},
        {"data": {"attributes": {"externalRecipients": {}}, "relationships": {}}},
        {"data": {"attributes": {}, "relationships": {}}, "included": {}},
        {"data": {"attributes": [], "relationships": {}}},
        {"data": {"attributes": {}, "relationships": {"recipients": {"data": [{"id": "user.a", "type": "user"}]}}}},
    ],
    ids=[
        "no-data",
        "recipient-without-id",
        "external-without-email",
        "external-not-a-list",
        "attributes-not-an-object",
        "relationships-not-an-object",
        "recipients-not-an-object",
        "recipient-linkage-an-empty-object",
        "external-an-empty-object",
        "included-an-empty-object",
        "attributes-an-empty-list",
        "linked-user-not-included",
    ],
)
def test_a_malformed_alert_raises(body: dict) -> None:
    with pytest.raises(ValueError):
        _api(lambda _r: httpx.Response(200, json=body)).recipients("alert-1")


def test_a_user_with_malformed_attributes_reads_without_an_email() -> None:
    body = {
        "data": {"attributes": {}, "relationships": {"recipients": {"data": [{"id": "user.a", "type": "user"}]}}},
        "included": [{"id": "user.a", "type": "user", "attributes": ["a@x.com"]}],
    }
    saved = _api(lambda _r: httpx.Response(200, json=body)).recipients("alert-1")
    assert saved == _saved(internal=(("user.a", None),))


def test_a_malformed_alert_is_a_harness_error() -> None:
    body = {"data": {"attributes": ["x"], "relationships": {}}}
    saved, error = _real_read_saved_recipients(_api(lambda _r: httpx.Response(200, json=body)), "alert-1")
    assert saved is None and error is not None and "ValueError" in error


def test_a_read_failure_is_a_harness_error_and_a_missing_alert_is_not() -> None:
    api = MagicMock()
    api.recipients.side_effect = httpx.ConnectError("down")
    saved, error = _real_read_saved_recipients(api, "alert-1")
    assert saved is None and error is not None and "alert-1" in error

    api.recipients.side_effect = None
    api.recipients.return_value = None
    assert _real_read_saved_recipients(api, "alert-1") == (None, None)

    saved, error = _real_read_saved_recipients(api, None)
    assert saved is None and error is not None and "alert id" in error


def test_a_result_without_an_id_is_read_by_the_id_the_agent_named() -> None:
    api = MagicMock()
    api.recipients.return_value = _saved(external=("a@x.com",))
    saved = _real_read_saved_recipients(api, None, "net-sales-alert", {"other-alert"})
    assert saved == (_saved(external=("a@x.com",)), None)
    api.recipients.assert_called_once_with("net-sales-alert")
    # The result's own id wins over the named one, and needs no listing of the workspace.
    _real_read_saved_recipients(api, "alert-1", "net-sales-alert", None)
    api.recipients.assert_called_with("alert-1")


@pytest.mark.parametrize(
    ("existing_ids", "reason"),
    [({"net-sales-alert"}, "existed before the run"), (None, "were not listed")],
    ids=["named-alert-existed-before", "workspace-not-listed"],
)
def test_a_named_alert_the_run_may_not_have_saved_is_not_read(existing_ids: set[str] | None, reason: str) -> None:
    # A create that failed on the conflict would otherwise be scored on the alert that was already there.
    api = MagicMock()
    api.recipients.return_value = _saved(external=("a@x.com",))
    saved, error = _real_read_saved_recipients(api, None, "net-sales-alert", existing_ids)
    assert saved is None and error is not None and "net-sales-alert" in error and reason in error
    api.recipients.assert_not_called()


# --- the run ---------------------------------------------------------------------------------


def _created(args: dict, alert_id: str = "alert-1") -> ChatResult:
    return ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "toolCallEvents": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": json.dumps(args),
                    "result": json.dumps({"id": alert_id}),
                }
            ],
        }
    )


@contextmanager
def _agent(chat_result: ChatResult) -> Iterator[MagicMock]:
    """An agent that creates the alert in its first turn; yields the alert-delete mock."""
    client = MagicMock()
    client.create_conversation.return_value = "conv-1"
    client.send_message.return_value = chat_result
    with (
        patch("gooddata_eval.core.agentic.alert_skill.ChatClient", return_value=client),
        patch("gooddata_eval.core.agentic.alert_skill._delete_alert") as mock_delete,
    ):
        yield mock_delete


def _run(recipients: str, args: dict) -> AlertRunResult:
    with _agent(_created(args)):
        return run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": recipients},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        ).best


def test_recipients_are_scored_on_the_stored_alert_not_the_arguments(stored_alert: StoredAlert) -> None:
    # The model read the address back masked; gen-ai restored it before the alert was saved.
    stored_alert.recipients = _saved(external=("a@x.com",))
    run = _run("a@x.com", {**_CREATE_ARGS, "external_recipients": ["[EMAIL]"]})
    assert run.eval.recipients_correct is True
    assert stored_alert.read_ids == ["alert-1"]
    assert run.saved_recipients == {"internal": [], "external": ["a@x.com"]}


def test_a_recipient_only_the_arguments_name_is_not_enough(stored_alert: StoredAlert) -> None:
    # The arguments name one of the two users; the stored alert shows the other one is missing.
    stored_alert.recipients = _saved(internal=(("user.a", "a@x.com"),))
    run = _run("a@x.com, b@x.com", {**_CREATE_ARGS, "internal_recipients": ["user.a"]})
    assert run.eval.recipients_correct is False
    assert run.harness_error is None


def test_an_alert_reported_created_but_not_stored_fails(stored_alert: StoredAlert) -> None:
    stored_alert.recipients = None
    run = _run("a@x.com", {**_CREATE_ARGS, "external_recipients": ["a@x.com"]})
    assert run.eval.recipients_correct is False
    assert run.harness_error is None
    assert run.saved_recipients == {"found": False}


def test_an_item_without_recipients_does_not_read_the_alert(stored_alert: StoredAlert) -> None:
    with _agent(_created(_CREATE_ARGS)):
        run = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output=_ITEM,
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        ).best
    assert stored_alert.read_ids == []
    assert run.eval.recipients_correct is True


def test_the_alert_is_read_before_it_is_deleted(stored_alert: StoredAlert) -> None:
    order: list[str] = []
    stored_alert.recipients = _saved(external=("admin@gooddata.com",))
    read = stored_alert.read

    def reading(
        api: object, alert_id: str | None, named_id: str | None = None, existing_ids: set[str] | None = None
    ) -> tuple[SavedRecipients | None, str | None]:
        order.append("read")
        return read(api, alert_id, named_id, existing_ids)

    with (
        patch("gooddata_eval.core.agentic.alert_skill._read_saved_recipients", reading),
        _agent(_created({**_CREATE_ARGS, "external_recipients": ["admin@gooddata.com"]})) as mock_delete,
    ):
        mock_delete.side_effect = lambda *_args: order.append("delete")
        run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": "admin@gooddata.com"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        )
    assert order == ["read", "delete"]


def _evaluate(recipients: str, args: dict) -> AgenticEvalOutcome:
    with _agent(_created(args)):
        return evaluate_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": recipients},
            k=1,
            max_iterations=1,
        )


def test_an_unreadable_alert_labels_the_run_an_error(stored_alert: StoredAlert) -> None:
    stored_alert.error = "reading the stored alert alert-1 failed: ConnectError: down"
    with pytest.raises(AlertSkillAssertionError) as exc_info:
        _evaluate("a@x.com", {**_CREATE_ARGS, "external_recipients": ["a@x.com"]})
    exc = exc_info.value
    assert exc.harness_error == {"status": "error", "reason": "judge_failed"}
    (failed,) = exc.failed_runs
    assert failed["outcome"] == {"status": "error", "reason": "judge_failed"}
    assert failed["error"] == stored_alert.error
    assert failed["failed_checks"] == []
    assert "recipients_correct" not in failed["detail"]
    assert exc.detail["harness_error"] == stored_alert.error
    # The detail's booleans become the item's quality score.
    assert "recipients_correct" not in exc.detail
    assert "recipients_correct" not in str(exc)


def test_unread_recipients_get_no_langfuse_score(stored_alert: StoredAlert) -> None:
    stored_alert.error = "reading the stored alert alert-1 failed: ConnectError: down"
    captured: dict = {}

    def _capture(_submit: object, _identity: object, **kwargs: Any) -> None:
        captured["write_scores"] = kwargs["write_scores"]

    with (
        _agent(_created({**_CREATE_ARGS, "external_recipients": ["a@x.com"]})),
        patch("gooddata_eval.core.agentic.alert_skill.submit_trace_scoring", _capture),
        pytest.raises(AlertSkillAssertionError),
    ):
        evaluate_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": "a@x.com"},
            k=1,
            max_iterations=1,
            langfuse=MagicMock(),
            dataset_item_id="item-1",
        )
    ctx = MagicMock()
    captured["write_scores"](ctx)
    scores = {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}
    assert "recipients_correct" not in scores
    assert scores["threshold_correct"] == 1.0
    assert scores["eval_error"] == 1


def test_an_unreadable_alert_is_a_fail_when_another_check_failed(stored_alert: StoredAlert) -> None:
    stored_alert.error = "reading the stored alert alert-1 failed: ConnectError: down"
    with pytest.raises(AlertSkillAssertionError) as exc_info:
        _evaluate("a@x.com", {**_CREATE_ARGS, "threshold": 5, "external_recipients": ["a@x.com"]})
    (failed,) = exc_info.value.failed_runs
    assert failed["outcome"]["status"] == "fail"
    assert [c["name"] for c in failed["failed_checks"]] == ["threshold_correct"]
    assert failed["detail"]["threshold_correct"] is False
    assert "recipients_correct" not in failed["detail"]


def test_unread_recipients_are_not_published_as_a_score(stored_alert: StoredAlert) -> None:
    stored_alert.error = "reading failed"
    run = _run("a@x.com", {**_CREATE_ARGS, "external_recipients": ["a@x.com"]})
    assert "recipients_correct" in run.eval.checks()
    assert "recipients_correct" not in _scored_checks(run)
    stored_alert.error = None
    stored_alert.recipients = _saved(external=("a@x.com",))
    assert "recipients_correct" in _scored_checks(_run("a@x.com", _CREATE_ARGS))


def _created_without_id(args: dict) -> ChatResult:
    """A create call whose result is plain text, so it carries no alert id."""
    return ChatResult.model_validate(
        {
            "text_response": "Done.",
            "toolCallEvents": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": json.dumps(args),
                    "result": "Error: invalid metric",
                }
            ],
        }
    )


def test_a_create_without_an_id_whose_named_alert_is_missing_fails(stored_alert: StoredAlert) -> None:
    stored_alert.recipients = None
    args = {**_CREATE_ARGS, "automation_id": "net-sales-alert", "external_recipients": ["a@x.com"]}
    with _agent(_created_without_id(args)):
        run = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": "a@x.com"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        ).best
    assert stored_alert.read_ids == ["net-sales-alert"]
    assert run.harness_error is None
    assert run.eval.recipients_correct is False
    assert run.saved_recipients == {"found": False}


def test_a_create_without_an_id_naming_an_existing_alert_is_a_harness_error(
    stored_alert: StoredAlert, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The named alert was in the workspace before the run, so it is not the one the run saved.
    monkeypatch.setattr("gooddata_eval.core.agentic.alert_skill._read_saved_recipients", _real_read_saved_recipients)
    monkeypatch.setattr("gooddata_eval.core.agentic.alert_skill._automation_ids", lambda *_args: {"net-sales-alert"})
    api = MagicMock()
    api.recipients.return_value = _saved(external=("a@x.com",))
    args = {**_CREATE_ARGS, "automation_id": "net-sales-alert", "external_recipients": ["a@x.com"]}
    with (
        _agent(_created_without_id(args)),
        patch("gooddata_eval.core.agentic.alert_skill.AutomationApi", return_value=api),
    ):
        run = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": "a@x.com"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        ).best
    api.recipients.assert_not_called()
    assert run.harness_error is not None and "existed before the run" in run.harness_error
    assert "recipients_correct" not in _scored_checks(run)


def _run_me() -> AlertRunResult:
    args = {**_CREATE_ARGS, "internal_recipients": ["admin"]}
    with (
        _agent(_created(args)),
        patch("gooddata_eval.core.agentic.alert_skill._resolve_current_user_id", return_value="admin"),
    ):
        return run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": "me"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        ).best


def test_an_unread_owner_email_is_a_harness_error_when_an_address_may_be_theirs(stored_alert: StoredAlert) -> None:
    stored_alert.owner_email_error = "reading the email of user admin failed: ConnectError: down"
    stored_alert.recipients = _saved(external=("owner@x.com",))
    run = _run_me()
    assert run.harness_error == stored_alert.owner_email_error
    assert "recipients_correct" not in _scored_checks(run)


@pytest.mark.parametrize(
    ("saved", "passes"),
    [
        # The owner stored by their user is matched by id, with no email needed.
        (_saved(internal=(("admin", None),)), True),
        # No stored address could be the owner's, so the missing email cannot change the verdict.
        (_saved(internal=(("stranger", "s@x.com"),)), False),
    ],
    ids=["owner-by-id", "no-address-to-match"],
)
def test_an_unread_owner_email_is_not_an_error_when_no_address_needs_it(
    stored_alert: StoredAlert, saved: SavedRecipients, passes: bool
) -> None:
    stored_alert.owner_email_error = "reading the email of user admin failed: ConnectError: down"
    stored_alert.recipients = saved
    run = _run_me()
    assert run.harness_error is None
    assert run.eval.recipients_correct is passes


def test_an_owner_without_an_email_is_scored_on_their_id(stored_alert: StoredAlert) -> None:
    # The lookup succeeded and the owner has no email: an address cannot be theirs, so it is the agent's FAIL.
    stored_alert.recipients = _saved(external=("owner@x.com",))
    run = _run_me()
    assert run.harness_error is None
    assert run.eval.recipients_correct is False
    assert "recipients_correct" in _scored_checks(run)


def test_the_owner_stored_as_their_address_scores_as_me(stored_alert: StoredAlert) -> None:
    stored_alert.owner_email = "owner@x.com"
    stored_alert.recipients = _saved(external=("owner@x.com",))
    with (
        _agent(_created({**_CREATE_ARGS, "internal_recipients": ["admin"], "external_recipients": ["owner@x.com"]})),
        patch("gooddata_eval.core.agentic.alert_skill._resolve_current_user_id", return_value="admin"),
    ):
        run = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="q",
            expected_output={**_ITEM, "Recipient(s)": "me"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        ).best
    assert run.eval.recipients_correct is True


def test_the_owners_email_is_read_from_their_user() -> None:
    body = {"data": {"id": "admin", "type": "user", "attributes": {"email": "owner@x.com"}}}
    with patch(
        "gooddata_eval.core.agentic.alert_skill.httpx.get",
        return_value=httpx.Response(
            200, json=body, request=httpx.Request("GET", "http://host/api/v1/entities/users/admin")
        ),
    ) as mock_get:
        assert _resolve_user_email("http://host/", "tok", "admin") == ("owner@x.com", None)
    assert mock_get.call_args.args[0] == "http://host/api/v1/entities/users/admin"


def test_an_owner_without_an_email_has_none_and_no_error() -> None:
    response = httpx.Response(200, json={"data": {"id": "admin", "type": "user", "attributes": {}}})
    response.request = httpx.Request("GET", "http://host/api/v1/entities/users/admin")
    with patch("gooddata_eval.core.agentic.alert_skill.httpx.get", return_value=response):
        assert _resolve_user_email("http://host", "tok", "admin") == (None, None)


@pytest.mark.parametrize(
    "outcome",
    [httpx.Response(403, json={}), httpx.ConnectError("down")],
    ids=["forbidden", "unreachable"],
)
def test_a_failed_owner_email_lookup_is_an_error(outcome: httpx.Response | httpx.ConnectError) -> None:
    if isinstance(outcome, httpx.Response):
        outcome.request = httpx.Request("GET", "http://host/api/v1/entities/users/admin")
        mocked = patch("gooddata_eval.core.agentic.alert_skill.httpx.get", return_value=outcome)
    else:
        mocked = patch("gooddata_eval.core.agentic.alert_skill.httpx.get", side_effect=outcome)
    with mocked:
        email, error = _resolve_user_email("http://host", "tok", "admin")
    assert email is None and error is not None and "admin" in error


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"id": "admin", "type": "user", "attributes": ["invalid"]}},
        {"data": "invalid"},
        ["invalid"],
        {"data": {"id": "admin", "type": "user", "attributes": {"email": 42}}},
    ],
    ids=["attributes-list", "data-string", "body-list", "email-number"],
)
def test_a_malformed_owner_user_is_an_error(body: object) -> None:
    response = httpx.Response(200, json=body)
    response.request = httpx.Request("GET", "http://host/api/v1/entities/users/admin")
    with patch("gooddata_eval.core.agentic.alert_skill.httpx.get", return_value=response):
        email, error = _resolve_user_email("http://host", "tok", "admin")
    assert email is None and error is not None and "admin" in error


def test_an_unread_run_is_counted_as_ungraded(stored_alert: StoredAlert) -> None:
    stored_alert.error = "reading the stored alert alert-1 failed: ConnectError: down"
    with pytest.raises(AlertSkillAssertionError) as exc_info:
        _evaluate("a@x.com", {**_CREATE_ARGS, "external_recipients": ["a@x.com"]})
    assert exc_info.value.detail["unscored_runs"] == 1


def test_a_scored_run_is_not_counted_as_ungraded(stored_alert: StoredAlert) -> None:
    stored_alert.recipients = _saved(external=("b@x.com",))
    with pytest.raises(AlertSkillAssertionError) as exc_info:
        _evaluate("a@x.com", {**_CREATE_ARGS, "external_recipients": ["a@x.com"]})
    assert "unscored_runs" not in exc_info.value.detail
    assert "'recipients_correct': False" in str(exc_info.value)
