# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
import json
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.agentic._alert_update import SavedRecipients
from gooddata_eval.core.agentic._catalog import AnomalyDetectionGranularity
from gooddata_eval.core.agentic.alert_skill import (
    AlertEvaluation,
    AlertRunResult,
    AlertSkillAssertionError,
    _check_attributes,
    _check_comparison,
    _check_dashboard,
    _check_filters,
    _check_granularity,
    _check_recipients,
    _check_title,
    _check_trigger,
    _deep_subset,
    _normalize_expected_output,
    _resolve_current_user_id,
    _to_number,
    evaluate_agentic_alert_skill,
    generate_simulated_alert_response,
    render_alert_proposal,
    render_turn_for_simulated_user,
    run_agentic_alert_skill,
)
from gooddata_eval.core.chat.sse_client import ChatError, TurnIncompleteError, TurnTimeoutError
from gooddata_eval.core.models import ChatResult, LoopExit

from tests.conftest import StoredAlert

_DATE_FILTER = {
    "relativeDateFilter": {
        "dataset": {"identifier": {"id": "order_date", "type": "dataset"}},
        "granularity": "MONTH",
        "from": -1,
        "to": -1,
    }
}
_ATTR_FILTER = {
    "positiveAttributeFilter": {
        "label": {"identifier": {"id": "customer_country", "type": "label"}},
        "in": {"values": ["United States"]},
    }
}

# Group-by entries arrive in two vocabularies for the same thing: fixtures author the AAC
# tool-input form, `create_metric_alert` receives the resolved AFM form forwarded verbatim
# from prepare_metric_alert_proposal. A test pairing AFM against AFM would prove nothing.
_AFM_MONTH_GROUPING = {
    "localIdentifier": "a0",
    "label": {"identifier": {"id": "customer_created_date.month", "type": "label"}},
}
_AFM_BRAND_GROUPING = {
    "localIdentifier": "a0",
    "label": {"identifier": {"id": "product_brand", "type": "label"}},
}
_AAC_MONTH_GROUPING = {"using": "label/customer_created_date.month"}
_AAC_BRAND_GROUPING = {"using": "label/product_brand"}

_PROPOSAL = {
    "title": "# of Orders Alert - Greater Than 500",
    "cta": "Should I create this alert?",
    "recipients": [{"email": "admin@gooddata.com"}],
    "dashboard": {"id": "dash-1", "title": "Orders overview"},
    "alert": {
        "trigger": "ALWAYS",
        "condition": {"comparison": {"operator": "GREATER_THAN", "right": {"value": 500}}},
        "execution": {"measures": [{"opaque": "afm"}]},
    },
}


def _no_alert_chat_result() -> ChatResult:
    """A turn where the agent refuses outright -- no tool calls, so no alert is created."""
    return ChatResult.model_validate(
        {
            "text_response": "I cannot create the alert",
            "created_visualizations": None,
            "tool_call_events": [],
            "reasoning_step_count": 1,
        }
    )


@contextmanager
def _patched(client, *, simulated_reply=None, delete_alert=False):
    """Patch alert_skill's ChatClient, and optionally its simulated user and alert cleanup.

    ``simulated_reply`` is what the simulated user answers; ``delete_alert`` stubs out the
    teardown call a run makes for an alert it created. Yields the
    ``generate_simulated_alert_response`` mock, or None when the test asked for no reply.
    """
    with ExitStack() as stack:
        stack.enter_context(patch("gooddata_eval.core.agentic.alert_skill.ChatClient", return_value=client))
        mock_sim = None
        if simulated_reply is not None:
            mock_sim = stack.enter_context(
                patch(
                    "gooddata_eval.core.agentic.alert_skill.generate_simulated_alert_response",
                    return_value=simulated_reply,
                )
            )
        if delete_alert:
            stack.enter_context(patch("gooddata_eval.core.agentic.alert_skill._delete_alert"))
        yield mock_sim


def test_to_number_int():
    assert _to_number("42") == 42


def test_to_number_float():
    assert abs(_to_number("3.14") - 3.14) < 1e-9


def test_to_number_none():
    assert _to_number("abc") is None


def test_deep_subset_simple():
    assert _deep_subset({"a": 1}, {"a": 1, "b": 2}) is True


def test_deep_subset_missing_key():
    assert _deep_subset({"a": 1, "c": 3}, {"a": 1}) is False


def test_check_trigger_missing_or_null_defaults_to_always():
    # "Every time" is the product default -> the agent may omit the trigger arg
    # entirely, or serialise it as null. Both must count as ALWAYS, not a mismatch.
    expected = _normalize_expected_output({"Operator": "GREATER_THAN", "Trigger": "Every time"})
    assert _check_trigger(expected, {"operator": "GREATER_THAN"}) is True  # key absent
    assert _check_trigger(expected, {"trigger": None}) is True  # present-but-null (the bug)
    assert _check_trigger(expected, {"trigger": "ALWAYS"}) is True


def test_check_trigger_once_needs_explicit_once():
    # A "One time" expectation must still require an explicit ONCE - the null-default
    # fix must not turn a wrong/absent trigger into a pass here.
    expected = _normalize_expected_output({"Operator": "LESS_THAN", "Trigger": "One time"})
    assert _check_trigger(expected, {"trigger": "ONCE"}) is True
    assert _check_trigger(expected, {"trigger": None}) is False  # null != ONCE
    assert _check_trigger(expected, {"trigger": "ONCE_PER_INTERVAL"}) is False  # real model error stays a fail


# --- filters: "no filters" is an expectation, "unspecified" is not (QA-28623) ---------------
#
# `_check_filters` used to return True whenever the expectation was empty, so an alert that
# bolted on an unrequested relativeDateFilter scored filters_correct=1 and the drift the
# ticket is about was invisible in the eval and on the trace.


def test_check_filters_stated_none_rejects_extra_date_filter():
    expected = _normalize_expected_output({"Operator": "GREATER_THAN", "Time window/Filters": "None (All time)"})
    assert expected.filters == []  # stated, not merely absent
    assert _check_filters(expected, {"filters": []}) is True
    assert _check_filters(expected, {}) is True
    assert _check_filters(expected, {"filters": [_DATE_FILTER]}) is False


def test_check_filters_unspecified_is_not_asserted():
    # Prose-only expectation: describes a filter the alert must have, but not comparably.
    # Demanding emptiness here would fail an alert whose filters are in fact correct.
    expected = _normalize_expected_output(
        {"Operator": "LESS_THAN", "Time window/Filters": "Customer Country = United States"}
    )
    assert expected.filters is None
    assert _check_filters(expected, {"filters": [_ATTR_FILTER, _DATE_FILTER]}) is True


def test_check_filters_absent_time_window_is_not_asserted():
    expected = _normalize_expected_output({"Operator": "ANOMALY"})
    assert expected.filters is None
    assert _check_filters(expected, {"filters": [_DATE_FILTER]}) is True


def test_check_filters_explicit_list_still_requires_subset():
    expected = _normalize_expected_output({"Operator": "LESS_THAN", "Filters": [_ATTR_FILTER]})
    assert _check_filters(expected, {"filters": [_ATTR_FILTER]}) is True
    assert _check_filters(expected, {"filters": []}) is False
    # An extra filter beyond the expected list is still a length mismatch -> fail.
    assert _check_filters(expected, {"filters": [_ATTR_FILTER, _DATE_FILTER]}) is False


def test_normalize_expected_filters_prefers_machine_readable_list():
    # Both columns present: the list wins over the prose, which merely paraphrases it.
    expected = _normalize_expected_output(
        {"Operator": "LESS_THAN", "Filters": [_ATTR_FILTER], "Time window/Filters": "Customer Country = United States"}
    )
    assert expected.filters == [_ATTR_FILTER]


def test_normalize_expected_filters_reads_none_marker_from_filters_column():
    expected = _normalize_expected_output({"Operator": "LESS_THAN", "Filters": "None (All time)"})
    assert expected.filters == []


def test_normalize_expected_filters_treats_prose_filters_column_as_unspecified():
    # Prose in `Filters` used to be returned verbatim, so `_check_filters` compared a string to a
    # list of filter dicts and could never pass — a guaranteed failure for a correct alert.
    expected = _normalize_expected_output({"Operator": "LESS_THAN", "Filters": "Product Category = X"})
    assert expected.filters is None
    assert _check_filters(expected, {"filters": [_ATTR_FILTER]}) is True


def test_check_recipients_matches_external_recipients_without_sdk():
    # The common path never needs a network call at all -- confirms adding the
    # internal_recipients fallback doesn't force a lookup when it isn't needed.
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    assert _check_recipients(expected, {"recipients": ["user@example.com"]}, sdk=mock_sdk) is True
    mock_sdk._client.entities_api.get_all_entities_users.assert_not_called()


def test_check_recipients_matches_internal_recipients_via_resolved_user_id():
    # Some notification channels are workspace-restricted to internal users --
    # create_metric_alert then addresses the alert by internal user id via
    # `internal_recipients`, never by email, so the plain email/external-recipients
    # comparison alone can never match this delivery path.
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [
        MagicMock(id="user.abc123"),
    ]
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=mock_sdk) is True
    mock_sdk._client.entities_api.get_all_entities_users.assert_called_once_with(filter="email=in=('user@example.com')")


def test_check_recipients_reads_a_json_encoded_internal_recipient_list() -> None:
    # Some models send the list JSON-encoded into a string; gen-ai decodes it before calling the server.
    expected = _normalize_expected_output({"Recipient(s)": "me"})
    assert _check_recipients(expected, {"internal_recipients": '["admin"]'}, current_user_id="admin") is True


def test_check_recipients_matches_internal_recipients_as_a_bare_string():
    # internal_recipients is declared `anyOf: [array of string, string, null]` in the
    # create_metric_alert tool schema -- a single id as a bare string is schema-legal,
    # not a malformed call. Confirmed live: gpt-5.5 passed a bare string for a
    # single-recipient alert and this comparison silently failed before the fix.
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [
        MagicMock(id="user.abc123"),
    ]
    assert _check_recipients(expected, {"internal_recipients": "user.abc123"}, sdk=mock_sdk) is True


def test_check_recipients_escapes_apostrophe_in_email_for_rsql_filter():
    # o'hara@example.com must not break the RSQL filter string -- the apostrophe
    # has to be escaped before interpolation, same as the query engine requires.
    expected = _normalize_expected_output({"Recipients": ["o'hara@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [
        MagicMock(id="user.abc123"),
    ]
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=mock_sdk) is True
    mock_sdk._client.entities_api.get_all_entities_users.assert_called_once_with(
        filter="email=in=('o\\'hara@example.com')"
    )


def test_check_recipients_resolves_multiple_emails_in_a_single_bulk_request():
    # N expected recipients must cost one request, not N -- confirmed against the
    # live Users entities API that RSQL `=in=(...)` returns only the matching subset.
    expected = _normalize_expected_output({"Recipients": ["a@example.com", "b@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [
        MagicMock(id="user.a"),
        MagicMock(id="user.b"),
    ]
    assert _check_recipients(expected, {"internal_recipients": ["user.a", "user.b"]}, sdk=mock_sdk) is True
    mock_sdk._client.entities_api.get_all_entities_users.assert_called_once_with(
        filter="email=in=('a@example.com','b@example.com')"
    )


def test_check_recipients_internal_recipients_mismatch_still_fails():
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [
        MagicMock(id="someone.else"),
    ]
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=mock_sdk) is False


def test_check_recipients_internal_recipients_without_sdk_fails_gracefully():
    # No sdk available to resolve the email -> no crash, just no match (the plain
    # external-recipients comparison already ran and failed by this point).
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=None) is False


def test_check_recipients_resolution_failure_fails_gracefully():
    # A lookup error (permissions, network) must not crash the evaluation --
    # it just means this comparison path can't match, same as no sdk at all.
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.side_effect = RuntimeError("boom")
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=mock_sdk) is False


def test_check_recipients_logs_when_no_user_has_the_expected_email(capsys: pytest.CaptureFixture[str]) -> None:
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = []
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=mock_sdk) is False
    out = capsys.readouterr().out
    assert "No user has any of the 1 recipient email(s)" in out
    assert "user@example.com" not in out


def test_check_recipients_logs_a_failed_email_lookup(capsys: pytest.CaptureFixture[str]) -> None:
    expected = _normalize_expected_output({"Recipients": ["user@example.com"]})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.side_effect = RuntimeError("boom")
    assert _check_recipients(expected, {"internal_recipients": ["user.abc123"]}, sdk=mock_sdk) is False
    assert "failed: boom" in capsys.readouterr().out


# --- Current user as the recipient ------------------------------------------------------


@pytest.mark.parametrize("spelling", ["me", "Me", " current user ", "current_user", "myself"])
def test_current_user_recipient_spellings_normalize_to_me(spelling: str) -> None:
    assert _normalize_expected_output({"Recipient(s)": spelling}).recipients == ["me"]


def test_check_recipients_accepts_the_current_user_by_id() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me"})
    mock_sdk = MagicMock()
    assert _check_recipients(expected, {"internal_recipients": ["admin"]}, sdk=mock_sdk, current_user_id="admin")
    assert _check_recipients(expected, {"internal_recipients": "admin"}, sdk=mock_sdk, current_user_id="admin")
    mock_sdk._client.entities_api.get_all_entities_users.assert_not_called()


@pytest.mark.parametrize(
    "actual_args",
    [
        {"internal_recipients": ["someone.else"]},
        {"external_recipients": ["admin@gooddata.com"]},
        {"internal_recipients": ["admin", "someone.else"]},
        {"internal_recipients": ["admin"], "external_recipients": ["admin@gooddata.com"]},
        {},
    ],
)
def test_check_recipients_rejects_anything_but_exactly_the_current_user(actual_args: dict) -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me"})
    assert _check_recipients(expected, actual_args, sdk=MagicMock(), current_user_id="admin") is False


def test_check_recipients_fails_when_the_current_user_is_unknown() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me"})
    assert _check_recipients(expected, {"internal_recipients": ["admin"]}, current_user_id=None) is False


def test_check_recipients_accepts_the_current_user_alongside_an_email() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me, bob@example.com"})
    args = {"internal_recipients": ["admin"], "external_recipients": ["bob@example.com"]}
    assert _check_recipients(expected, args, current_user_id="admin") is True
    assert _check_recipients(expected, {"internal_recipients": ["admin"]}, current_user_id="admin") is False
    extra = {"internal_recipients": ["admin", "carol.id"], "external_recipients": ["bob@example.com"]}
    assert _check_recipients(expected, extra, current_user_id="admin") is False


@pytest.mark.parametrize(
    ("internal_recipients", "passes"),
    [
        # Some models (haiku) JSON-encode the list; gen-ai decodes it before calling the server.
        ('["admin"]', True),
        ("admin", True),
        (["admin"], True),
        ('["someone_else"]', False),
        ("[]", False),
        ("null", False),
        ("", False),
        ("  ", False),
        # Not a list of strings, so the whole string is one (unknown) id.
        ('["admin", 1]', False),
    ],
)
def test_check_recipients_decodes_a_json_encoded_internal_recipients_string(
    internal_recipients: object, passes: bool
) -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me"})
    args = {"internal_recipients": internal_recipients}
    assert _check_recipients(expected, args, sdk=MagicMock(), current_user_id="admin") is passes


def test_check_recipients_decodes_json_encoded_strings_next_to_an_email() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me, bob@example.com"})
    args = {"internal_recipients": '["admin"]', "external_recipients": '["bob@example.com"]'}
    assert _check_recipients(expected, args, current_user_id="admin") is True
    extra = {"internal_recipients": '["admin", "carol.id"]', "external_recipients": '["bob@example.com"]'}
    assert _check_recipients(expected, extra, current_user_id="admin") is False


@pytest.mark.parametrize(
    ("external_recipients", "passes"),
    [
        ('["a@example.com", "b@example.com"]', True),
        (["a@example.com", "b@example.com"], True),
        ("a@example.com; b@example.com", True),
        ("a@example.com, b@example.com", True),
        ('["a@example.com"]', False),
        ("null", False),
        ("", False),
        (" ; ", False),
        (None, False),
    ],
)
def test_check_recipients_normalizes_every_external_recipients_shape(external_recipients: object, passes: bool) -> None:
    expected = _normalize_expected_output({"Recipient(s)": "a@example.com, b@example.com"})
    args = {"external_recipients": external_recipients}
    assert _check_recipients(expected, args) is passes


def test_check_recipients_scores_a_non_string_internal_recipient_false_instead_of_raising() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me"})
    args = {"internal_recipients": ["admin", {"id": "carol.id"}]}
    assert _check_recipients(expected, args, current_user_id="admin") is False


def test_check_recipients_accepts_an_email_delivered_as_a_user_id_next_to_the_current_user() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me, bob@example.com"})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [MagicMock(id="bob.id")]
    args = {"internal_recipients": ["admin", "bob.id"]}
    assert _check_recipients(expected, args, sdk=mock_sdk, current_user_id="admin") is True
    mock_sdk._client.entities_api.get_all_entities_users.assert_called_once_with(filter="email=in=('bob@example.com')")


def test_check_recipients_rejects_a_user_id_that_matches_no_expected_email() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me, bob@example.com"})
    mock_sdk = MagicMock()
    mock_sdk._client.entities_api.get_all_entities_users.return_value.data = [MagicMock(id="bob.id")]
    args = {"internal_recipients": ["admin", "bob.id", "carol.id"]}
    assert _check_recipients(expected, args, sdk=mock_sdk, current_user_id="admin") is False


def test_check_recipients_rejects_an_expected_email_that_resolves_to_no_user() -> None:
    expected = _normalize_expected_output({"Recipient(s)": "me, bob@example.com, carol@example.com"})
    mock_sdk = MagicMock()
    bob, nobody = MagicMock(data=[MagicMock(id="bob.id")]), MagicMock(data=[])
    mock_sdk._client.entities_api.get_all_entities_users.side_effect = [bob, nobody]
    args = {"internal_recipients": ["admin", "bob.id"]}
    assert _check_recipients(expected, args, sdk=mock_sdk, current_user_id="admin") is False


def test_resolve_current_user_id_reads_the_profile() -> None:
    with patch("gooddata_eval.core.agentic.alert_skill.httpx.get") as mock_get:
        mock_get.return_value.json.return_value = {"userId": "admin", "organizationId": "org"}
        assert _resolve_current_user_id("http://host/", "tok") == "admin"
    mock_get.assert_called_once_with(
        "http://host/api/v1/profile", headers={"Authorization": "Bearer tok"}, timeout=30.0
    )


def test_resolve_current_user_id_logs_and_returns_none_on_failure(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("gooddata_eval.core.agentic.alert_skill.httpx.get", side_effect=RuntimeError("down")):
        assert _resolve_current_user_id("http://host", "tok") is None
    assert "Resolving the current user failed: down" in capsys.readouterr().out


def test_sim_user_for_a_current_user_alert_gives_no_email() -> None:
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Recipient(s)": "me"}, current_user_id="admin")
    assert "recipients=me (yourself, the current user, user id admin)" in prompt
    assert "Never give an email address" in prompt
    assert "'You'" in prompt
    assert "Proactively include your email recipient" not in prompt


def test_sim_user_still_volunteers_an_email_recipient() -> None:
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Recipient(s)": "bob@example.com"})
    assert "recipients=bob@example.com" in prompt
    assert "Proactively include your email recipient" in prompt


def test_run_agentic_alert_skill_scores_a_current_user_alert(stored_alert: StoredAlert) -> None:
    stored_alert.recipients = SavedRecipients(internal=(("admin", None),), external=())
    asked_turn = ChatResult.model_validate({"text_response": "Which dashboard?", "tool_call_events": []})
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "tool_call_events": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": (
                        '{"operator": "LESS_THAN", "threshold": 30000, "internal_recipients": ["admin"]}'
                    ),
                    "result": '{"id": "alert-1"}',
                }
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.send_message.side_effect = [asked_turn, created_turn]

    with (
        _patched(mock_client, simulated_reply="Any dashboard is fine.", delete_alert=True) as mock_sim,
        patch("gooddata_eval.core.agentic.alert_skill._resolve_current_user_id", return_value="admin") as mock_me,
    ):
        summary = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Alert me when profit drops below 30000.",
            expected_output={"Operator": "LESS_THAN", "Threshold": "30000", "Recipient(s)": "me"},
            k=1,
            max_iterations=6,
            initial_conversation_id="conv-1",
        )

    mock_me.assert_called_once_with("http://host", "tok")
    assert mock_sim.call_args.kwargs["current_user_id"] == "admin"
    assert summary.best.eval.recipients_correct is True


def test_run_agentic_alert_skill_skips_the_profile_lookup_for_email_recipients() -> None:
    mock_client = MagicMock()
    mock_client.send_message.return_value = _no_alert_chat_result()
    with (
        _patched(mock_client, simulated_reply="ok"),
        patch("gooddata_eval.core.agentic.alert_skill._resolve_current_user_id") as mock_me,
    ):
        run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Alert me",
            expected_output={"Operator": "LESS_THAN", "Recipient(s)": "admin@gooddata.com"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        )
    mock_me.assert_not_called()


def test_run_agentic_alert_skill_errors_when_the_current_user_cannot_be_resolved() -> None:
    mock_client = MagicMock()
    with (
        _patched(mock_client, simulated_reply="ok") as mock_sim,
        patch("gooddata_eval.core.agentic.alert_skill._resolve_current_user_id", return_value=None),
        pytest.raises(RuntimeError, match="user id could not be resolved"),
    ):
        run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Alert me",
            expected_output={"Operator": "LESS_THAN", "Recipient(s)": "me"},
            k=1,
            max_iterations=1,
            initial_conversation_id="conv-1",
        )
    mock_client.send_message.assert_not_called()
    mock_sim.assert_not_called()


def test_alert_evaluation_strict_pass():
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
    )
    assert ev.strict_pass is True


def test_alert_evaluation_strict_fail():
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=False,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
    )
    assert ev.strict_pass is False


def test_run_agentic_alert_skill_no_alert_created():
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _no_alert_chat_result()
    mock_client._base = "http://host/api/v1/actions/workspaces/ws1/ai"
    mock_client._auth = {"Authorization": "Bearer tok"}

    with _patched(mock_client):
        summary = run_agentic_alert_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 100},
            k=1,
            max_iterations=1,
        )

    assert summary.pass_at_k is False
    assert summary.best.eval.alert_created is False
    mock_client.close.assert_called_once()


def test_run_agentic_alert_skill_uses_initial_conversation_for_run_0():
    mock_client = MagicMock()
    mock_client.send_message.return_value = _no_alert_chat_result()
    with _patched(mock_client):
        run_agentic_alert_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 100},
            k=1,
            max_iterations=1,
            initial_conversation_id="existing-conv",
        )
    mock_client.create_conversation.assert_not_called()
    mock_client.delete_conversation.assert_not_called()


def test_run_agentic_alert_skill_creates_fresh_conversations_for_remaining_runs():
    mock_client = MagicMock()
    mock_client.create_conversation.side_effect = ["fresh-1", "fresh-2"]
    mock_client.send_message.return_value = _no_alert_chat_result()
    with _patched(mock_client):
        run_agentic_alert_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 100},
            k=3,
            max_iterations=1,
            initial_conversation_id="existing-conv",
        )
    assert mock_client.create_conversation.call_count == 2
    assert mock_client.delete_conversation.call_count == 2


# --- simulated user prompt (QA-28623) --------------------------------------------------------
#
# The drift these rules guard against was the sim-user's, not the agent's: asked "what time
# window should each check use? Day / Week / Month" it volunteered "monthly", then confirmed a
# summary that plainly read "Trigger: once per month".


def _sim_user_prompt(expected_output: dict, question: str = "", current_user_id: str | None = None) -> str:
    """Run the sim-user against a stub OpenAI client and return the system prompt it built."""
    fake_openai = MagicMock()
    fake_openai.return_value.chat.completions.create.return_value = MagicMock(
        choices=[MagicMock(message=MagicMock(content="ok"))]
    )
    with (
        patch("gooddata_eval.core.agentic.alert_skill._OpenAI", fake_openai),
        patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}),
    ):
        generate_simulated_alert_response(
            "What time period should each check cover?",
            _normalize_expected_output(expected_output),
            [],
            question=question,
            current_user_id=current_user_id,
        )
    call = fake_openai.return_value.chat.completions.create.call_args
    return call.kwargs["messages"][0]["content"]


def test_sim_user_states_always_trigger_in_natural_language():
    # `trigger=ALWAYS` alone left the sim-user silent about cadence; it must now ask for it
    # in words a role-playing user would actually use.
    prompt = _sim_user_prompt({"Operator": "GREATER_THAN", "Trigger": "Every time"})
    assert "EVERY TIME" in prompt
    assert "not once per day, week or month" in prompt


def test_sim_user_asks_for_always_cadence_when_fixture_omits_trigger():
    # A fixture with no Trigger still demands ALWAYS (the product default `_check_trigger`
    # asserts), so rule 6 must ask for it rather than echo the "not specified" placeholder.
    prompt = _sim_user_prompt({"Operator": "GREATER_THAN"})
    assert "EVERY TIME" in prompt


def test_sim_user_states_once_trigger_in_natural_language():
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Trigger": "One time"})
    assert "ONLY THE FIRST TIME" in prompt


def test_sim_user_goal_renders_omitted_trigger_as_always():
    # Rule 3 tells the sim-user to accept fields the goal reports as "not specified". Leaving the
    # trigger placeholder in the goal therefore licensed it to confirm a ONCE / ONCE_PER_INTERVAL
    # proposal — which `_check_trigger` then fails, because an omitted trigger means ALWAYS.
    expected = {"Operator": "GREATER_THAN"}
    prompt = _sim_user_prompt(expected)
    assert "trigger=ALWAYS" in prompt
    assert "trigger=not specified" not in prompt
    assert _check_trigger(_normalize_expected_output(expected), {"trigger": "ONCE"}) is False


def test_sim_user_prompt_carries_the_original_request():
    # The opening question goes straight to the agent, so the sim-user's first call has an empty
    # history. Rule 5's "the filters your original request implies" needs the request in view.
    question = "Notify me when the number of orders from the United States falls below 100"
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Threshold": "100"}, question=question)
    assert question in prompt


def test_run_agentic_alert_skill_passes_question_to_sim_user():
    # Interaction: the agent asks for a filter the fixture never restates, so the sim-user can
    # only supply it by reading the original request out of its own prompt.
    question = "Notify me when the number of orders from the United States falls below 100"
    asked_turn = ChatResult.model_validate(
        {"text_response": "Which country should the alert filter on?", "tool_call_events": []}
    )
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "tool_call_events": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "LESS_THAN", "threshold": 100}',
                    "result": '{"id": "alert-1"}',
                }
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.send_message.side_effect = [asked_turn, created_turn]

    with _patched(mock_client, simulated_reply="United States.", delete_alert=True) as mock_sim:
        run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question=question,
            expected_output={"operator": "LESS_THAN", "threshold": 100},
            k=1,
            max_iterations=6,
            initial_conversation_id="conv-1",
        )

    assert mock_sim.call_args.kwargs["question"] == question
    # The agent message stays positional so existing callers/patches keep working.
    assert mock_sim.call_args.args[0] == "Which country should the alert filter on?"


def test_sim_user_goal_states_between_bounds():
    # BETWEEN keeps its value in threshold_from/to, so `threshold` is None. Reporting the goal
    # as "not specified" made the sim-user demand the agent delete both bounds — impossible, so
    # it looped until max_iterations and the alert was never created (gpt56luna run, item _5).
    prompt = _sim_user_prompt(
        {"Operator": "BETWEEN", "Threshold_from": 50000, "Threshold_to": 200000, "Trigger": "Every time"}
    )
    assert "threshold=between 50000 and 200000" in prompt
    assert "threshold=not specified" not in prompt


def test_sim_user_accepts_fields_the_goal_leaves_unspecified():
    # Rule 3 must not turn an absent expectation into a correction demand.
    prompt = _sim_user_prompt({"Operator": "ANOMALY"})
    assert "'not specified' is one you have NO expectation about" in prompt
    assert "never ask for it to be removed" in prompt
    # The phrase must survive literal concatenation intact — a line break mid-sentence used to
    # render it as "'not    specified'", which the sim-user reads as a different instruction.
    assert "'not    specified'" not in prompt


def test_sim_user_refuses_invented_time_window_when_no_filters_expected():
    prompt = _sim_user_prompt({"Operator": "GREATER_THAN", "Time window/Filters": "None (All time)"})
    assert "NO filters" in prompt
    assert "last Day / Week / Month" in prompt
    assert "all time" in prompt


def test_sim_user_is_not_told_no_filters_when_expectation_is_unstated():
    # Prose-only expectation normalizes to None, not []. Claiming "NO filters" there would make
    # the sim-user refuse the country filter this request genuinely implies — the fixture would
    # still pass (filters are not asserted) while testing much less than it looks like.
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Time window/Filters": "Customer Country = United States"})
    assert "NO filters" not in prompt
    assert "do not invent an evaluation period" in prompt


def test_sim_user_refuses_extra_filters_when_filters_expected():
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Filters": [_ATTR_FILTER]})
    assert "NOTHING else" in prompt
    assert "refuse it" in prompt


def test_sim_user_verifies_trigger_and_filters_before_confirming():
    # Rule 3 checked recipients only, so a summary showing the wrong trigger was rubber-stamped.
    prompt = _sim_user_prompt({"Operator": "GREATER_THAN", "Trigger": "Every time"})
    rule_3 = prompt.split("3.", 1)[1].split("4.", 1)[0]
    for field in ("recipients", "trigger", "filters", "threshold", "operator"):
        assert field in rule_3, f"final-summary check must cover {field}"
    assert "do NOT confirm" in rule_3


def test_render_alert_proposal_keeps_verifiable_fields_and_drops_afm():
    rendered = render_alert_proposal(_PROPOSAL)
    # The CTA leads so the simulated user reads it as a question.
    assert rendered.startswith("Should I create this alert?")
    # Rule 3 of the sim-user prompt requires verifying recipients against its goal.
    assert "admin@gooddata.com" in rendered
    assert "GREATER_THAN" in rendered
    assert "Orders overview" in rendered
    # Opaque AFM wire dicts must not crowd out the fields above.
    assert "execution" not in rendered


def test_render_alert_proposal_drops_afm_when_execution_is_the_only_alert_field():
    # Truthiness-gated replacement used to leave the original execution-bearing dict in place.
    rendered = render_alert_proposal({"alert": {"execution": {"measures": [{"opaque": "afm"}]}}})
    assert "execution" not in rendered
    assert "opaque" not in rendered


def test_render_alert_proposal_falls_back_to_default_cta():
    assert render_alert_proposal({}).startswith("Should I create this alert?")


def test_render_alert_proposal_shows_filters_but_not_group_bys() -> None:
    # Rule 3 asks the simulated user to check the filters, which live only in `execution`. It is told
    # nothing about group-bys, and a date group-by would read as a time window, so they stay out.
    proposal = {
        "alert": {
            "condition": {"comparison": {"operator": "LESS_THAN", "right": {"value": 1000}}},
            "execution": {
                "measures": [{"opaque": "afm"}],
                "attributes": [_AFM_MONTH_GROUPING],
                "filters": [_DATE_FILTER, _ATTR_FILTER],
            },
        }
    }
    rendered = render_alert_proposal(proposal)
    assert "relativeDateFilter" in rendered
    assert "United States" in rendered
    assert "customer_created_date.month" not in rendered
    assert "opaque" not in rendered
    assert "execution" not in rendered


def test_render_alert_proposal_shows_that_there_are_no_filters() -> None:
    rendered = render_alert_proposal({"alert": {"execution": {"measures": [{"opaque": "afm"}]}}})
    assert '"filters": []' in rendered


def _create_call(result: str | None, threshold: int = 500) -> dict:
    return {
        "functionName": "create_metric_alert",
        "functionArguments": json.dumps({"operator": "GREATER_THAN", "threshold": threshold}),
        "result": result,
    }


_MCP_ERROR = '{"data": {"isError": true, "error": {"text": "Error calling tool \'create_metric_alert\'"}}}'
# gen-ai's tool registry reports rejected arguments and a failed execution this way, with no isError.
_REGISTRY_ERROR = (
    '{"success": false, "error": "Tool \'create_metric_alert\' execution failed due to an internal error."}'
)


def _turn(*calls: dict, text: str = "Done.") -> ChatResult:
    return ChatResult.model_validate({"text_response": text, "toolCallEvents": list(calls)})


def _run_turns(
    *turns: ChatResult | ChatError, max_iterations: int = 1, expected_output: dict | None = None
) -> tuple[AlertRunResult, list[str]]:
    """Run one alert conversation over these agent turns; returns the run and the alert ids it deleted.

    A ``ChatError`` among the turns is raised by that turn's send, as a broken stream is.
    """
    client = MagicMock()
    client.send_message.side_effect = list(turns)
    with (
        _patched(client, simulated_reply="Please try again."),
        patch("gooddata_eval.core.agentic.alert_skill._delete_alert") as mock_delete,
    ):
        summary = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output=expected_output
            if expected_output is not None
            else {"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=max_iterations,
            initial_conversation_id="conv-1",
        )
    sent = [c.args for c in client.send_message.call_args_list]
    question = "Notify me whenever the number of orders goes above 500"
    assert sent == [("conv-1", question)] + [("conv-1", "Please try again.")] * (len(sent) - 1)
    return summary.best, [c.args[2] for c in mock_delete.call_args_list]


@pytest.mark.parametrize("error", [_MCP_ERROR, _REGISTRY_ERROR], ids=["mcp_error", "registry_error"])
def test_retry_after_failed_create_scores_and_deletes_the_alert_it_created(error: str) -> None:
    # The first call errored: the retry's alert is the one scored and deleted.
    run, deleted = _run_turns(_turn(_create_call(error, threshold=1), _create_call('{"id": "alert-2"}')))
    assert run.eval.alert_created is True
    assert run.eval.threshold_correct is True
    assert run.alert_id == "alert-2"
    assert deleted == ["alert-2"]


def test_a_failed_call_after_a_created_alert_does_not_replace_its_arguments() -> None:
    run, deleted = _run_turns(_turn(_create_call('{"id": "alert-1"}'), _create_call(_REGISTRY_ERROR, threshold=1)))
    assert run.eval.threshold_correct is True
    assert run.alert_id == "alert-1"
    assert deleted == ["alert-1"]


def test_the_first_created_alert_is_scored_and_every_one_is_deleted() -> None:
    # When no call failed, the run is scored on the first one.
    run, deleted = _run_turns(
        _turn(_create_call('{"id": "alert-1"}'), _create_call('{"data": {"id": "alert-2"}}', threshold=7))
    )
    assert run.eval.threshold_correct is True
    assert run.alert_id == "alert-1"
    assert deleted == ["alert-1", "alert-2"]


def test_the_reported_alert_id_belongs_to_the_scored_call() -> None:
    # A result without an id still counts as a created alert; the next call's id is not its id.
    run, deleted = _run_turns(_turn(_create_call('{"status": "ok"}'), _create_call('{"id": "alert-2"}', threshold=7)))
    assert run.eval.alert_created is True
    assert run.actual_alert_arguments["threshold"] == 500
    assert run.alert_id is None
    assert deleted == ["alert-2"]


def test_the_run_ends_when_the_agent_says_nothing_after_every_create_call_failed() -> None:
    # The rendered turn holds no tool results, so the simulated user would answer an empty message.
    client = MagicMock()
    client.send_message.side_effect = [
        _turn(_create_call(_REGISTRY_ERROR), text=""),
        _turn(_create_call('{"id": "alert-2"}')),
    ]
    with (
        _patched(client, simulated_reply="Please try again.") as mock_sim,
        patch("gooddata_eval.core.agentic.alert_skill._delete_alert") as mock_delete,
    ):
        summary = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=2,
            initial_conversation_id="conv-1",
        )
    assert mock_sim is not None
    mock_sim.assert_not_called()
    assert client.send_message.call_count == 1
    assert summary.best.exit_reason == LoopExit.AGENT_SILENT
    assert summary.best.eval.alert_created is False
    mock_delete.assert_not_called()


@pytest.mark.parametrize("result", [None, "Alert created."], ids=["no_result", "not_json"])
def test_a_create_call_whose_result_cannot_be_read_still_counts_as_created(result: str | None) -> None:
    # An unusual result shape must not turn into a false failure.
    # Such a result carries no id, so there is nothing to delete.
    run, deleted = _run_turns(_turn(_create_call(result)))
    assert run.eval.alert_created is True
    assert run.exit_reason == LoopExit.SUCCESS
    assert run.alert_id is None
    assert deleted == []


def test_a_broken_stream_deletes_only_the_alerts_its_create_calls_created() -> None:
    # The cleanup of the chat-error path reads every call too: a failed call
    # created nothing to delete, and its retry's alert must not leak.
    partial = _turn(_create_call(_REGISTRY_ERROR, threshold=1), _create_call('{"id": "alert-2"}'), text="")
    run, deleted = _run_turns(ChatError("stream died after create", partial_result=partial))
    assert run.exit_reason == LoopExit.CHAT_ERROR
    assert run.eval.alert_created is False
    assert deleted == ["alert-2"]


def test_create_calls_that_all_failed_create_no_alert() -> None:
    run, deleted = _run_turns(_turn(_create_call(_MCP_ERROR), _create_call(_REGISTRY_ERROR, threshold=1)))
    assert run.eval.alert_created is False
    assert run.eval.strict_pass is False
    assert run.exit_reason == LoopExit.BUDGET_EXHAUSTED
    # Kept for triage, not scored.
    assert run.actual_alert_arguments["threshold"] == 1
    assert deleted == []


def test_the_agent_gets_a_turn_to_recover_after_every_create_call_failed() -> None:
    run, deleted = _run_turns(
        _turn(_create_call(_MCP_ERROR, threshold=1), text="The channel id was rejected. Should I try again?"),
        _turn(_create_call('{"id": "alert-2"}')),
        max_iterations=2,
    )
    assert run.exit_reason == LoopExit.SUCCESS
    assert run.total_turns == 2
    assert run.eval.threshold_correct is True
    assert run.alert_id == "alert-2"
    assert deleted == ["alert-2"]


_QUESTIONS_PART = {
    "type": "clarifyingQuestions",
    "questions": [
        {
            "text": "Which date?",
            "control": {
                "type": "singleChoice",
                "options": [{"text": "{dataset/date}"}, {"text": "{dataset/created}"}],
            },
        },
    ],
}


@pytest.mark.parametrize(
    ("turn", "must_contain"),
    [
        ({"text_response": "Pick both.", "unhandled_parts": [_QUESTIONS_PART]}, ["Pick both.", "{dataset/date}"]),
        ({"text_response": "Here it is.", "alert_proposals": [_PROPOSAL]}, ["Here it is.", "GREATER_THAN"]),
        ({"alert_proposals": [_PROPOSAL]}, ["Should I create this alert?", "GREATER_THAN"]),
        ({"text_response": "Which metric?"}, ["Which metric?"]),
    ],
    ids=["text_and_questions", "text_and_proposal", "proposal_only", "text_only"],
)
def test_simulated_user_reads_every_part_of_the_turn(turn, must_contain):
    rendered = render_turn_for_simulated_user(ChatResult(**turn))
    for fragment in must_contain:
        assert fragment in rendered


def test_simulated_user_reads_nothing_of_a_silent_turn():
    assert render_turn_for_simulated_user(ChatResult()) == ""


def test_run_agentic_alert_skill_passes_question_options_to_simulated_user() -> None:
    client = MagicMock()
    client.send_message.return_value = ChatResult(text_response="Pick one.", unhandled_parts=[_QUESTIONS_PART])
    with _patched(client, simulated_reply="Use the created date.") as mock_sim:
        run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Create an alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=2,
            initial_conversation_id="conv-1",
        )

    agent_message = mock_sim.call_args.args[0]
    assert "Pick one." in agent_message
    assert "{dataset/date}" in agent_message
    assert "{dataset/created}" in agent_message


@pytest.mark.parametrize("text_response", [None, "Here it is."])
def test_run_agentic_alert_skill_answers_proposal_confirmation_turn(text_response: str | None) -> None:
    """Confirmation keeps the proposal fields visible alongside any prose."""
    proposal_turn = ChatResult.model_validate(
        {
            "text_response": text_response,
            "alertProposals": [_PROPOSAL],
            "tool_call_events": [
                {"functionName": "prepare_metric_alert_proposal", "functionArguments": "{}", "result": None}
            ],
        }
    )
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "tool_call_events": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "GREATER_THAN", "threshold": 500}',
                    "result": '{"id": "alert-1"}',
                }
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.send_message.side_effect = [proposal_turn, created_turn]

    with _patched(
        mock_client, simulated_reply="Yes, please proceed to create the alert.", delete_alert=True
    ) as mock_sim:
        summary = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=6,
            initial_conversation_id="conv-1",
        )

    agent_message = mock_sim.call_args.args[0]
    if text_response:
        assert text_response in agent_message
    assert "Should I create this alert?" in agent_message
    assert "admin@gooddata.com" in agent_message
    assert summary.best.eval.alert_created is True
    assert summary.best.alert_id == "alert-1"


def test_run_agentic_alert_skill_accumulates_reasoning_steps_across_iterations():
    proposal_turn = ChatResult.model_validate(
        {
            "text_response": None,
            "alertProposals": [_PROPOSAL],
            "toolCallEvents": [
                {"functionName": "prepare_metric_alert_proposal", "functionArguments": "{}", "result": None}
            ],
            "reasoningSteps": ["step one"],
        }
    )
    created_turn = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "toolCallEvents": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "GREATER_THAN", "threshold": 500}',
                    "result": '{"id": "alert-1"}',
                }
            ],
            "reasoningSteps": ["step two"],
        }
    )
    mock_client = MagicMock()
    mock_client.send_message.side_effect = [proposal_turn, created_turn]

    with _patched(mock_client, simulated_reply="Yes, please proceed to create the alert.", delete_alert=True):
        summary = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=6,
            initial_conversation_id="conv-1",
        )

    assert summary.best.reasoning_steps == ["step one", "step two"]


def test_evaluate_agentic_alert_skill_returns_reasoning_steps_on_pass():
    chat_result = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "toolCallEvents": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "GREATER_THAN", "threshold": 500}',
                    "result": '{"id": "alert-1"}',
                }
            ],
            "reasoningSteps": ["thinking about it"],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = chat_result

    with _patched(mock_client, delete_alert=True):
        outcome = evaluate_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=1,
        )

    assert outcome.reasoning_steps == ["thinking about it"]
    assert outcome.conversation_id == "conv-1"
    assert outcome.response_id is None
    assert outcome.detail == {
        "alert_created": True,
        "operator_correct": True,
        "threshold_correct": True,
        "trigger_correct": True,
        "filters_correct": True,
        "metric_correct": True,
        "recipients_correct": True,
        "attributes_correct": True,
        "granularity_correct": True,
        "actual_alert_arguments": {"operator": "GREATER_THAN", "threshold": 500},
        "exit_reason": "success",
        "turns_used": 1,
        "max_iterations": 1,
        "latency_breakdown": [],
        "tool_calls": [],
    }
    assert len(outcome.run_latencies_s) == outcome.runs_effective == 1
    assert all(latency >= 0 for latency in outcome.run_latencies_s)


def test_evaluate_agentic_alert_skill_attaches_reasoning_steps_to_exception_on_fail():
    chat_result = ChatResult.model_validate(
        {
            "text_response": "I cannot create the alert",
            "toolCallEvents": [],
            "reasoningSteps": ["confused thinking"],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = chat_result

    with _patched(mock_client), pytest.raises(AlertSkillAssertionError) as exc_info:
        evaluate_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Create alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 100},
            k=1,
            max_iterations=1,
        )
    assert exc_info.value.reasoning_steps == ["confused thinking"]
    assert exc_info.value.conversation_id == "conv-1"
    assert exc_info.value.response_id is None
    assert exc_info.value.detail == {
        "alert_created": False,
        "operator_correct": False,
        "threshold_correct": False,
        "trigger_correct": False,
        "filters_correct": False,
        "metric_correct": False,
        "recipients_correct": False,
        "attributes_correct": False,
        "granularity_correct": False,
        "actual_alert_arguments": {},
        # The agent replied but never called create_metric_alert, and the loop had only one
        # iteration to give -- budget_exhausted, not a refusal.
        "exit_reason": "budget_exhausted",
        "turns_used": 1,
        "max_iterations": 1,
        "latency_breakdown": [],
        "tool_calls": [],
    }
    assert len(exc_info.value.run_latencies_s) == exc_info.value.runs_effective == 1


# --- attributes: a date narrows an alert as a group-by too ----------------------------------
#
# `_check_filters` reads only `filters`, and a group-by in `attributes` narrows an alert just
# as much: it makes the alert fire per period value instead of on the latest one, which is a
# different alert from the one the fixture describes. The expectation mirrors the `filters`
# contract — absent means unasserted, `[]` means "no grouping", a list means that grouping —
# but the comparison cannot: the fixture side is AAC-shaped and the actual side is AFM-shaped,
# so both are canonicalised to a label id first.


def test_check_attributes_absent_expectation_is_not_asserted():
    expected = _normalize_expected_output({"Operator": "GREATER_THAN"})
    assert expected.attributes is None
    assert _check_attributes(expected, {"attributes": [_AFM_MONTH_GROUPING]}) is True


def test_explicit_empty_attributes_rejects_month_grouping():
    expected = _normalize_expected_output({"Attributes": []})
    assert expected.attributes == []
    assert _check_attributes(expected, {"attributes": [_AFM_MONTH_GROUPING]}) is False


def test_explicit_empty_attributes_accepts_no_grouping():
    expected = _normalize_expected_output({"Attributes": []})
    assert _check_attributes(expected, {"attributes": []}) is True
    assert _check_attributes(expected, {}) is True
    assert _check_attributes(expected, {"attributes": None}) is True


def test_display_format_none_reads_as_no_grouping():
    """Fixtures are written in display format, where "None" is how absence is spelled."""
    expected = _normalize_expected_output({"Attributes": "None"})
    assert expected.attributes == []
    assert _check_attributes(expected, {"attributes": [_AFM_MONTH_GROUPING]}) is False


def test_aac_expectation_matches_resolved_afm_actual():
    """The two sides name the same grouping in different vocabularies and must still match."""
    expected = _normalize_expected_output({"Attributes": [_AAC_BRAND_GROUPING]})
    assert _check_attributes(expected, {"attributes": [_AFM_BRAND_GROUPING]}) is True


def test_stored_product_brand_fixture_still_passes():
    """The one dataset item that already carries an Attributes expectation, verbatim."""
    expected = _normalize_expected_output(
        {
            "Metric": "Returns (returns)",
            "Operator": "GREATER_THAN",
            "Threshold": "30",
            "Attributes": [{"using": "label/product_brand"}],
            "Time window/Filters": "For: each value of Product Brand",
        }
    )
    actual = {
        "attributes": [{"localIdentifier": "a0", "label": {"identifier": {"id": "product_brand", "type": "label"}}}]
    }
    assert _check_attributes(expected, actual) is True


def test_afm_spelled_expectation_matches_the_same_actual():
    """A fixture may also be written AFM-side; both spellings mean one grouping."""
    expected = _normalize_expected_output({"Attributes": [_AFM_BRAND_GROUPING]})
    assert _check_attributes(expected, {"attributes": [_AFM_BRAND_GROUPING]}) is True


def test_date_group_by_keeps_its_granularity_suffix():
    """`customer_created_date.month` and `customer_created_date` are different groupings."""
    expected = _normalize_expected_output({"Attributes": [_AAC_MONTH_GROUPING]})
    assert _check_attributes(expected, {"attributes": [_AFM_MONTH_GROUPING]}) is True
    coarser = {"localIdentifier": "a0", "label": {"identifier": {"id": "customer_created_date", "type": "label"}}}
    assert _check_attributes(expected, {"attributes": [coarser]}) is False


def test_bare_string_and_identifier_spellings_are_accepted():
    for spelling in ("product_brand", "label/product_brand", {"identifier": {"id": "product_brand"}}):
        expected = _normalize_expected_output({"Attributes": [spelling]})
        assert _check_attributes(expected, {"attributes": [_AFM_BRAND_GROUPING]}) is True


def test_explicit_attributes_list_rejects_no_grouping():
    expected = _normalize_expected_output({"Attributes": [_AAC_BRAND_GROUPING]})
    assert _check_attributes(expected, {"attributes": []}) is False
    assert _check_attributes(expected, {}) is False


def test_explicit_attributes_list_rejects_an_added_date_grouping():
    """Requiring a grouping must not license a second, unrequested one."""
    expected = _normalize_expected_output({"Attributes": [_AAC_BRAND_GROUPING]})
    actual = {"attributes": [_AFM_BRAND_GROUPING, _AFM_MONTH_GROUPING]}
    assert _check_attributes(expected, actual) is False


def test_grouping_comparison_is_order_insensitive():
    expected = _normalize_expected_output({"Attributes": [_AAC_MONTH_GROUPING, _AAC_BRAND_GROUPING]})
    actual = {"attributes": [_AFM_BRAND_GROUPING, _AFM_MONTH_GROUPING]}
    assert _check_attributes(expected, actual) is True


def test_show_all_values_is_not_asserted():
    """The check compares identity; per-entry properties are the agent's to choose."""
    expected = _normalize_expected_output({"Attributes": [_AAC_BRAND_GROUPING]})
    actual = {"attributes": [{**_AFM_BRAND_GROUPING, "showAllValues": True}]}
    assert _check_attributes(expected, actual) is True


def test_unrecognised_expectation_shape_raises():
    """A spelling the canonicaliser does not know must fail loudly, not compare unequal."""
    with pytest.raises(ValueError, match="expected group-by"):
        _normalize_expected_output({"Attributes": [{"dimension": "product_brand"}]})
    with pytest.raises(ValueError, match="expected group-by"):
        _normalize_expected_output({"Attributes": [{"using": "attribute/product_brand"}]})


def test_malformed_actual_attributes_fail_rather_than_error():
    """A non-list argument is the agent answering wrongly, and a wrong answer is a FAIL.

    An ERROR would be excluded from the run's failure count, ranking a malformed answer
    above a merely wrong one.
    """
    expected_none = _normalize_expected_output({"Attributes": []})
    for malformed in ({}, "", 0, {"using": "label/product_brand"}, "product_brand"):
        assert _check_attributes(expected_none, {"attributes": malformed}) is False

    expected_brand = _normalize_expected_output({"Attributes": [_AAC_BRAND_GROUPING]})
    for malformed in ({}, "", 0, "product_brand", {"using": "label/product_brand"}):
        assert _check_attributes(expected_brand, {"attributes": malformed}) is False


def test_unrecognised_actual_shape_raises():
    expected = _normalize_expected_output({"Attributes": [_AAC_BRAND_GROUPING]})
    with pytest.raises(ValueError, match="actual group-by"):
        _check_attributes(expected, {"attributes": [{"dimension": "product_brand"}]})


def test_attributes_prose_is_not_asserted():
    """Prose describes a grouping without encoding it, so it cannot be compared."""
    expected = _normalize_expected_output({"Attributes": "Product Brand"})
    assert expected.attributes is None
    assert _check_attributes(expected, {"attributes": [_AFM_MONTH_GROUPING]}) is True


def test_attributes_expectation_of_a_wrong_type_fails_loudly():
    """A malformed fixture must not silently degrade into "not asserted"."""
    with pytest.raises(ValueError, match="Attributes"):
        _normalize_expected_output({"Attributes": 7})


def test_alert_evaluation_strict_fail_on_attributes_alone():
    """A group-by alone sinks strict_pass, with every other check passing."""
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
        attributes_correct=False,
    )
    assert ev.strict_pass is False


def test_alert_evaluation_attributes_correct_defaults_to_true():
    """Fixtures stating no grouping expectation must not be failed by the new check."""
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
    )
    assert ev.attributes_correct is True
    assert ev.strict_pass is True


# --- ANOMALY granularity ----------------------------------------------------------------


def test_sim_user_supplies_the_granularity_an_anomaly_alert_needs():
    prompt = _sim_user_prompt({"Operator": "ANOMALY", "Granularity": "DAY", "Time window/Filters": "None (All time)"})
    assert "use DAY granularity" in prompt
    assert "never refuse to give one" in prompt


def test_sim_user_is_not_told_to_refuse_a_granularity_for_an_anomaly_alert():
    prompt = _sim_user_prompt({"Operator": "ANOMALY", "Time window/Filters": "None (All time)"})
    assert "invent" not in prompt.lower()


def test_sim_user_still_refuses_an_unrequested_granularity_for_a_normal_alert():
    prompt = _sim_user_prompt({"Operator": "GREATER_THAN", "Time window/Filters": "None (All time)"})
    assert "Do not invent an evaluation period, a granularity" in prompt
    assert "no date filter at all" in prompt


@pytest.mark.parametrize("operator", ["INCREASES_BY", "DECREASES_BY", "CHANGES_BY"])
def test_sim_user_delegates_the_comparison_period_of_a_relative_alert(operator: str) -> None:
    prompt = _sim_user_prompt({"Operator": operator, "Time window/Filters": "None (All time)"})
    rule_7 = prompt.split("7.", 1)[1]
    assert "NOT a date filter" in rule_7
    assert "never applies to the comparison" in rule_7
    assert "Pick whichever date and period fit best" in rule_7
    assert "Do not invent an evaluation period, a granularity" not in prompt


def test_sim_user_falls_back_to_day_when_an_anomaly_item_states_no_granularity():
    prompt = _sim_user_prompt({"Operator": "ANOMALY"})
    assert "use DAY granularity" in prompt


def test_normalize_expected_output_reads_granularity():
    assert _normalize_expected_output({"Operator": "ANOMALY", "Granularity": "WEEK"}).granularity == "WEEK"
    assert _normalize_expected_output({"Operator": "ANOMALY"}).granularity is None


def test_granularity_is_not_mistaken_for_a_filter():
    expected = _normalize_expected_output(
        {"Operator": "ANOMALY", "Granularity": "DAY", "Time window/Filters": "None (All time)"}
    )
    assert expected.filters == []
    assert expected.granularity == "DAY"


def test_granularity_is_asserted_when_the_fixture_states_one():
    expected = _normalize_expected_output({"Operator": "ANOMALY", "Granularity": "DAY"})
    assert _check_granularity(expected, {"granularity": "DAY"}) is True
    assert _check_granularity(expected, {"granularity": "MONTH"}) is False
    assert _check_granularity(expected, {}) is False


def test_granularity_comparison_is_case_insensitive():
    expected = _normalize_expected_output({"Operator": "ANOMALY", "Granularity": "day"})
    assert _check_granularity(expected, {"granularity": "DAY"}) is True


def test_granularity_is_unasserted_when_the_fixture_states_none():
    expected = _normalize_expected_output({"Operator": "GREATER_THAN"})
    assert _check_granularity(expected, {"granularity": "MONTH"}) is True
    assert _check_granularity(expected, {}) is True


def test_a_mismatched_granularity_fails_strict_pass():
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
        granularity_correct=False,
    )
    assert ev.strict_pass is False


def test_granularity_is_canonicalised_to_the_enum():
    expected = _normalize_expected_output({"Operator": "ANOMALY", "Granularity": " week "})
    assert expected.granularity is AnomalyDetectionGranularity.WEEK


def test_an_unknown_granularity_is_rejected_before_the_run_starts():
    with pytest.raises(ValueError, match="Invalid granularity"):
        _normalize_expected_output({"Operator": "ANOMALY", "Granularity": "fortnight"})


def test_every_gen_ai_interval_is_accepted():
    for value in ("HOUR", "DAY", "WEEK", "MONTH", "QUARTER", "YEAR"):
        assert AnomalyDetectionGranularity.parse(value.lower()) is AnomalyDetectionGranularity(value)
    assert AnomalyDetectionGranularity.parse(None) is None
    assert AnomalyDetectionGranularity.parse("  ") is None


# --- Period comparison ------------------------------------------------------------------

# What create_metric_alert receives for "decreases by more than 15% compared with the previous
# period": the comparison properties plus the date filter that sets the compared period.
_PREVIOUS_PERIOD_ARGS = {
    "metric_id": "net_sales",
    "operator": "DECREASES_BY",
    "threshold": 0.15,
    "arithmetic_operator": "CHANGE",
    "comparison_kind": "PREVIOUS_PERIOD",
    "comparison_date_dataset_id": "date",
    "comparison_periods_ago": 1,
    "filters": [_DATE_FILTER],
}
_PREVIOUS_PERIOD_EXPECTATION = {
    "Operator": "DECREASES_BY",
    "Threshold": "0.15",
    "Comparison": {"kind": "PREVIOUS_PERIOD", "periods_ago": 1, "arithmetic_operator": "CHANGE"},
}


def test_comparison_matching_the_request_passes() -> None:
    expected = _normalize_expected_output(_PREVIOUS_PERIOD_EXPECTATION)
    assert _check_comparison(expected, _PREVIOUS_PERIOD_ARGS) is True


@pytest.mark.parametrize(
    "wrong_args",
    [
        {"comparison_kind": "SAME_PERIOD_PRIOR_YEAR"},
        {"comparison_periods_ago": 2},
        {"arithmetic_operator": "DIFFERENCE"},
        # A hand-made "previous period" metric instead of a comparison.
        {"comparison_kind": None, "compare_metric_id": "net_sales_previous_period"},
    ],
)
def test_comparison_differing_from_the_request_fails(wrong_args: dict) -> None:
    expected = _normalize_expected_output(_PREVIOUS_PERIOD_EXPECTATION)
    assert _check_comparison(expected, {**_PREVIOUS_PERIOD_ARGS, **wrong_args}) is False


def test_omitted_comparison_arguments_count_as_the_tool_defaults() -> None:
    expected = _normalize_expected_output(
        {"Comparison": {"kind": "PREVIOUS_PERIOD", "periods_ago": 1, "arithmetic_operator": "DIFFERENCE"}}
    )
    assert _check_comparison(expected, {"comparison_kind": "PREVIOUS_PERIOD"}) is True
    assert _check_comparison(expected, {"comparison_kind": "PREVIOUS_PERIOD", "arithmetic_operator": None}) is True


def test_only_the_stated_comparison_properties_are_asserted() -> None:
    expected = _normalize_expected_output({"Comparison": {"kind": "previous_period", "date_dataset_id": ""}})
    assert expected.comparison == {"comparison_kind": "PREVIOUS_PERIOD"}
    assert _check_comparison(expected, {**_PREVIOUS_PERIOD_ARGS, "comparison_periods_ago": 3}) is True


def test_comparison_accepts_tool_argument_spellings() -> None:
    expected = _normalize_expected_output(
        {"comparison": {"comparison_kind": "PREVIOUS_PERIOD", "date_dataset_id": "date"}}
    )
    assert expected.comparison == {"comparison_kind": "PREVIOUS_PERIOD", "comparison_date_dataset_id": "date"}
    assert _check_comparison(expected, _PREVIOUS_PERIOD_ARGS) is True
    assert _check_comparison(expected, {**_PREVIOUS_PERIOD_ARGS, "comparison_date_dataset_id": "order_date"}) is False
    assert _check_comparison(expected, {**_PREVIOUS_PERIOD_ARGS, "comparison_date_dataset_id": " date "}) is False


@pytest.mark.parametrize("unstated", [{}, {"Comparison": ""}, {"Comparison": {}}, {"Comparison": "vs last month"}])
def test_comparison_is_unasserted_when_the_fixture_states_none(unstated: dict) -> None:
    expected = _normalize_expected_output({"Operator": "DECREASES_BY", **unstated})
    assert expected.comparison is None
    assert _check_comparison(expected, {}) is True
    assert _check_comparison(expected, _PREVIOUS_PERIOD_ARGS) is True


@pytest.mark.parametrize("marker", ["None", "no comparison"])
def test_a_none_comparison_rejects_any_period_comparison(marker: str) -> None:
    expected = _normalize_expected_output({"Operator": "GREATER_THAN", "Comparison": marker})
    assert _check_comparison(expected, {"operator": "GREATER_THAN"}) is True
    assert _check_comparison(expected, _PREVIOUS_PERIOD_ARGS) is False


@pytest.mark.parametrize(
    "bad",
    [
        {"Comparison": {"period": "MONTH"}},
        {"Comparison": ["PREVIOUS_PERIOD"]},
        {"Comparison": {"kind": "PREVIOUS_PERIOD", "periods_ago": "one"}},
    ],
)
def test_a_malformed_comparison_expectation_fails_before_the_run(bad: dict) -> None:
    with pytest.raises(ValueError, match="omparison"):
        _normalize_expected_output(bad)


def test_a_none_comparison_display_string_with_a_note_is_still_stated() -> None:
    expected = _normalize_expected_output({"Comparison": "None (no period comparison)"})
    assert expected.comparison == {"comparison_kind": None}


def test_a_metric_comparison_is_read_the_same_whether_its_kind_is_spelled_or_defaulted() -> None:
    implicit = {"operator": "INCREASES_BY", "compare_metric_id": "budget"}
    explicit = {**implicit, "comparison_kind": "METRIC"}
    as_metric = _normalize_expected_output({"Comparison": {"kind": "METRIC"}})
    no_comparison = _normalize_expected_output({"Comparison": "None"})
    assert _check_comparison(as_metric, implicit) is True
    assert _check_comparison(as_metric, explicit) is True
    assert _check_comparison(no_comparison, implicit) is False
    assert _check_comparison(no_comparison, explicit) is False


def test_tool_defaults_do_not_stand_in_for_a_missing_comparison() -> None:
    expected = _normalize_expected_output({"Comparison": {"periods_ago": 1}})
    assert _check_comparison(expected, {"operator": "GREATER_THAN"}) is False
    assert _check_comparison(expected, {"comparison_kind": "PREVIOUS_PERIOD"}) is True


def test_a_metric_comparison_gets_no_periods_ago_default() -> None:
    """A hand-made "previous period" metric must not satisfy a stated periods_ago."""
    expected = _normalize_expected_output({"Comparison": {"periods_ago": 1}})
    assert _check_comparison(expected, {"compare_metric_id": "net_sales_previous_period"}) is False
    assert _check_comparison(expected, {"comparison_kind": "SAME_PERIOD_PRIOR_YEAR"}) is True
    # arithmetic_operator does default on a METRIC comparison: the tool applies it to every relative alert.
    arithmetic = _normalize_expected_output({"Comparison": {"arithmetic_operator": "DIFFERENCE"}})
    assert _check_comparison(arithmetic, {"compare_metric_id": "budget"}) is True


def test_same_period_prior_year_date_attribute_can_be_asserted() -> None:
    expected = _normalize_expected_output(
        {"Comparison": {"kind": "SAME_PERIOD_PRIOR_YEAR", "date_attribute_id": "date.year"}}
    )
    args = {"comparison_kind": "SAME_PERIOD_PRIOR_YEAR", "comparison_date_attribute_id": "date.year"}
    assert _check_comparison(expected, args) is True
    assert _check_comparison(expected, {**args, "comparison_date_attribute_id": "date.month"}) is False


def test_a_mismatched_comparison_fails_strict_pass() -> None:
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
        comparison_correct=False,
    )
    assert ev.strict_pass is False


# --- Title and dashboard binding --------------------------------------------------------

_SALES_DASHBOARD_ID = "bf439696-d6c6-4d41-a102-dd98e2f3da35"


def test_requested_title_is_asserted_exactly() -> None:
    expected = _normalize_expected_output({"Title": " QA margin watch qz7 "})
    assert expected.title == "QA margin watch qz7"
    assert _check_title(expected, {"title": "QA margin watch qz7"}) is True
    assert _check_title(expected, {"title": "Gross Profit Margin Alert"}) is False
    assert _check_title(expected, {"title": "qa margin watch qz7"}) is False
    assert _check_title(expected, {"title": " QA margin watch qz7 "}) is False


def test_a_title_surviving_only_in_the_automation_id_fails() -> None:
    expected = _normalize_expected_output({"Title": "QA margin watch qz7"})
    assert _check_title(expected, {"automation_id": "qa-margin-watch-qz7"}) is False
    assert _check_title(expected, {"automation_id": "qa-margin-watch-qz7", "title": None}) is False


@pytest.mark.parametrize("unstated", [{}, {"Title": ""}, {"Title": "  "}])
def test_title_is_unasserted_when_the_fixture_states_none(unstated: dict) -> None:
    expected = _normalize_expected_output(unstated)
    assert expected.title is None
    assert _check_title(expected, {"title": "Anything"}) is True
    assert _check_title(expected, {}) is True


@pytest.mark.parametrize(
    "stated",
    [
        {"Dashboard": f"2. Sales ({_SALES_DASHBOARD_ID})"},
        {"dashboard_id": _SALES_DASHBOARD_ID},
    ],
)
def test_dashboard_binding_is_asserted_by_id(stated: dict) -> None:
    expected = _normalize_expected_output(stated)
    assert expected.dashboard_id == _SALES_DASHBOARD_ID
    assert _check_dashboard(expected, {"dashboard_id": _SALES_DASHBOARD_ID}) is True
    assert _check_dashboard(expected, {"dashboard_id": "092929af-375a-4e9c-964f-2add8cdbd259"}) is False
    assert _check_dashboard(expected, {"dashboard_id": f" {_SALES_DASHBOARD_ID} "}) is False
    assert _check_dashboard(expected, {}) is False


_OVERVIEW_DASHBOARD_ID = "092929af-375a-4e9c-964f-2add8cdbd259"
# A dashboard_id argument as gpt-5.6-luna sometimes sends it: the id, then stray text.
_STRAY_TEXT_DASHBOARD_ARG = f"{_SALES_DASHBOARD_ID}}} qc_placeholder invalid? nope"


def _saved_on(dashboard_id: str) -> dict:
    """The relationships of an automation saved on this dashboard, as the create result shows them."""
    return {
        "notificationChannel": {"data": {"id": "defaultSmtp", "type": "notificationChannel"}},
        "analyticalDashboard": {"data": {"id": dashboard_id, "type": "analyticalDashboard"}},
    }


def test_dashboard_is_scored_on_the_saved_relationship_not_the_argument() -> None:
    expected = _normalize_expected_output({"dashboard_id": _SALES_DASHBOARD_ID})
    assert _check_dashboard(expected, {"dashboard_id": _STRAY_TEXT_DASHBOARD_ARG}, _saved_on(_SALES_DASHBOARD_ID))
    assert not _check_dashboard(expected, {"dashboard_id": _SALES_DASHBOARD_ID}, _saved_on(_OVERVIEW_DASHBOARD_ID))
    # Relationships without a dashboard: the alert was saved on none.
    no_dashboard = {"notificationChannel": {"data": {"id": "defaultSmtp", "type": "notificationChannel"}}}
    assert not _check_dashboard(expected, {"dashboard_id": _SALES_DASHBOARD_ID}, no_dashboard)
    assert not _check_dashboard(expected, {"dashboard_id": _SALES_DASHBOARD_ID}, {"analyticalDashboard": None})


def test_dashboard_argument_is_compared_verbatim_when_the_result_shows_no_relationships() -> None:
    expected = _normalize_expected_output({"dashboard_id": _SALES_DASHBOARD_ID})
    assert _check_dashboard(expected, {"dashboard_id": _SALES_DASHBOARD_ID}, None) is True
    assert _check_dashboard(expected, {"dashboard_id": _STRAY_TEXT_DASHBOARD_ARG}, None) is False


@pytest.mark.parametrize("wrapped", [True, False], ids=["under_data", "top_level"])
@pytest.mark.parametrize(
    ("saved_on", "passes"), [(_SALES_DASHBOARD_ID, True), (_OVERVIEW_DASHBOARD_ID, False)], ids=["right", "wrong"]
)
def test_a_created_alert_is_scored_on_the_dashboard_its_result_shows(
    wrapped: bool, saved_on: str, passes: bool
) -> None:
    entity = {"id": "alert-1", "type": "automation", "relationships": _saved_on(saved_on)}
    call = {
        "functionName": "create_metric_alert",
        "functionArguments": json.dumps(
            {"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _STRAY_TEXT_DASHBOARD_ARG}
        ),
        "result": json.dumps({"data": entity} if wrapped else entity),
    }
    run, deleted = _run_turns(
        _turn(call),
        expected_output={"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _SALES_DASHBOARD_ID},
    )
    assert run.eval.dashboard_correct is passes
    assert run.eval.threshold_correct is True
    assert run.actual_alert_arguments["dashboard_id"] == _STRAY_TEXT_DASHBOARD_ARG
    assert deleted == ["alert-1"]


def test_a_retry_is_scored_on_its_own_result_not_the_failed_call() -> None:
    failed = {
        "functionName": "create_metric_alert",
        "functionArguments": json.dumps(
            {"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _STRAY_TEXT_DASHBOARD_ARG}
        ),
        "result": _MCP_ERROR,
    }
    retry = {
        "functionName": "create_metric_alert",
        "functionArguments": json.dumps(
            {"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _SALES_DASHBOARD_ID}
        ),
        "result": '{"id": "alert-2"}',
    }
    run, _ = _run_turns(
        _turn(failed, retry),
        expected_output={"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _SALES_DASHBOARD_ID},
    )
    assert run.eval.dashboard_correct is True
    assert run.alert_id == "alert-2"


@pytest.mark.parametrize(
    ("first_on", "second_on", "passes"),
    [(_SALES_DASHBOARD_ID, _OVERVIEW_DASHBOARD_ID, True), (_OVERVIEW_DASHBOARD_ID, _SALES_DASHBOARD_ID, False)],
    ids=["first_right", "first_wrong"],
)
def test_the_dashboard_is_read_from_the_result_of_the_scored_call(first_on: str, second_on: str, passes: bool) -> None:
    # Two alerts created in one turn: the first is scored, so its own result decides the dashboard.
    def created(alert_id: str, saved_on: str) -> dict:
        return {
            "functionName": "create_metric_alert",
            "functionArguments": json.dumps(
                {"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _STRAY_TEXT_DASHBOARD_ARG}
            ),
            "result": json.dumps({"data": {"id": alert_id, "relationships": _saved_on(saved_on)}}),
        }

    run, deleted = _run_turns(
        _turn(created("alert-1", first_on), created("alert-2", second_on)),
        expected_output={"operator": "GREATER_THAN", "threshold": 500, "dashboard_id": _SALES_DASHBOARD_ID},
    )
    assert run.eval.dashboard_correct is passes
    assert run.alert_id == "alert-1"
    assert deleted == ["alert-1", "alert-2"]


@pytest.mark.parametrize("unstated", [{}, {"Dashboard": ""}, {"dashboard_id": None}])
def test_dashboard_is_unasserted_when_the_fixture_states_none(unstated: dict) -> None:
    expected = _normalize_expected_output(unstated)
    assert expected.dashboard_id is None
    assert _check_dashboard(expected, {"dashboard_id": _SALES_DASHBOARD_ID}) is True
    assert _check_dashboard(expected, {}) is True


@pytest.mark.parametrize("bad", [{"Title": 7}, {"Dashboard": ["2. Sales"]}])
def test_a_non_string_title_or_dashboard_expectation_fails_before_the_run(bad: dict) -> None:
    with pytest.raises(ValueError, match="must be a string"):
        _normalize_expected_output(bad)


@pytest.mark.parametrize("display", ["2. Sales", _SALES_DASHBOARD_ID])
def test_a_dashboard_without_an_id_fails_before_the_run(display: str) -> None:
    with pytest.raises(ValueError, match="Title \\(id\\)"):
        _normalize_expected_output({"Dashboard": display})


def test_unasserted_conditional_checks_are_neither_reported_nor_gated() -> None:
    refused = AlertEvaluation(
        alert_created=False,
        operator_correct=False,
        threshold_correct=False,
        trigger_correct=False,
        filters_correct=False,
        metric_correct=False,
        recipients_correct=False,
    )
    assert not {"comparison_correct", "title_correct", "dashboard_correct"} & refused.checks().keys()
    passed = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
        title_correct=True,
    )
    assert passed.checks()["title_correct"] is True
    assert "dashboard_correct" not in passed.checks()
    assert passed.strict_pass is True


def test_a_refusal_fails_a_stated_title_and_reports_no_unstated_check() -> None:
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _no_alert_chat_result()

    with _patched(mock_client):
        summary = run_agentic_alert_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create an alert titled 'QA margin watch qz7'",
            expected_output={"operator": "LESS_THAN", "threshold": 0.2, "Title": "QA margin watch qz7"},
            k=1,
            max_iterations=1,
        )

    checks = summary.best.eval.checks()
    assert checks["title_correct"] is False
    assert "comparison_correct" not in checks
    assert "dashboard_correct" not in checks


@pytest.mark.parametrize("field", ["title_correct", "dashboard_correct"])
def test_a_wrong_title_or_dashboard_fails_strict_pass(field: str) -> None:
    ev = AlertEvaluation(
        alert_created=True,
        operator_correct=True,
        threshold_correct=True,
        trigger_correct=True,
        filters_correct=True,
        metric_correct=True,
        recipients_correct=True,
        **{field: False},
    )
    assert ev.strict_pass is False


def test_sim_user_insists_on_a_stated_title() -> None:
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Title": "QA margin watch qz7"})
    assert 'named exactly "QA margin watch qz7"' in prompt


def test_sim_user_is_not_told_a_title_or_dashboard_the_fixture_leaves_open() -> None:
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Dashboard": f"2. Sales ({_SALES_DASHBOARD_ID})"})
    assert "named exactly" not in prompt
    assert _SALES_DASHBOARD_ID not in prompt


# --- LoopExit: why the simulated-user loop stopped ------------------------------------------
# alert_created=False is reached three different ways, and before exit_reason existed they
# were indistinguishable in the result. Every downstream check is `alert_created and ...`, so
# a run that merely ran out of turns also reported operator/threshold/metric/recipients as
# False -- six specific-sounding content failures for work never attempted.


def _text_only_result(text="Which dashboard should I bind it to?"):
    return ChatResult.model_validate({"text_response": text, "toolCallEvents": [], "reasoningSteps": []})


def _alert_created_result() -> ChatResult:
    """A turn where the agent actually calls the tool -- the run passes."""
    return ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "toolCallEvents": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "GREATER_THAN", "threshold": 500}',
                    "result": '{"id": "alert-1"}',
                }
            ],
            "reasoningSteps": [],
        }
    )


def _run_alert(mock_client, *, max_iterations, simulated_reply="the revenue one"):
    with _patched(mock_client, simulated_reply=simulated_reply, delete_alert=True):
        try:
            outcome = evaluate_agentic_alert_skill(
                host="http://host",
                token="tok",
                workspace_id="ws1",
                question="Notify me whenever the number of orders goes above 500",
                expected_output={"operator": "GREATER_THAN", "threshold": 500},
                k=1,
                max_iterations=max_iterations,
            )
            return outcome.detail
        except AlertSkillAssertionError as exc:
            return exc.detail


def test_exit_reason_budget_exhausted_when_the_agent_keeps_talking():
    """The agent is responsive and on-topic but never reaches the tool inside the budget."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _text_only_result()

    detail = _run_alert(mock_client, max_iterations=3)

    assert detail["exit_reason"] == "budget_exhausted"
    assert detail["turns_used"] == 3
    assert detail["max_iterations"] == 3
    assert detail["alert_created"] is False


def test_exit_reason_agent_silent_is_not_budget_exhausted():
    """An empty response stops the loop early -- a different failure from running out of turns."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = ChatResult.model_validate(
        {"text_response": "", "toolCallEvents": [], "reasoningSteps": []}
    )

    detail = _run_alert(mock_client, max_iterations=6)

    assert detail["exit_reason"] == "agent_silent"
    # Stopped on the first turn rather than burning all six -- the distinction the field exists for.
    assert detail["turns_used"] == 1
    assert detail["max_iterations"] == 6
    assert detail["alert_created"] is False


def test_exit_reason_success_records_the_turn_the_tool_landed_on():
    """Turn count is the point: it says how much of the budget a passing run needed."""
    created = ChatResult.model_validate(
        {
            "text_response": "Alert created.",
            "toolCallEvents": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "GREATER_THAN", "threshold": 500}',
                    "result": '{"id": "alert-1"}',
                }
            ],
            "reasoningSteps": [],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = [_text_only_result(), _text_only_result(), created]

    detail = _run_alert(mock_client, max_iterations=6)

    assert detail["exit_reason"] == "success"
    assert detail["turns_used"] == 3
    assert detail["alert_created"] is True


def test_budget_exhausted_and_agent_silent_are_otherwise_identical():
    """The regression guard: without exit_reason these two are the same result.

    Both fail, both report every per-field check False. If a future change drops the field
    or stops assigning it, this is what catches it.
    """
    talky = MagicMock()
    talky.create_conversation.return_value = "conv-1"
    talky.send_message.return_value = _text_only_result()

    silent = MagicMock()
    silent.create_conversation.return_value = "conv-1"
    silent.send_message.return_value = ChatResult.model_validate(
        {"text_response": "", "toolCallEvents": [], "reasoningSteps": []}
    )

    scored = ("alert_created", "operator_correct", "threshold_correct", "metric_correct", "recipients_correct")
    d_talky = _run_alert(talky, max_iterations=2)
    d_silent = _run_alert(silent, max_iterations=2)

    assert {k: d_talky[k] for k in scored} == {k: d_silent[k] for k in scored}
    assert all(d_talky[k] is False for k in scored)
    assert d_talky["exit_reason"] != d_silent["exit_reason"]


def test_exit_reason_chat_error_keeps_the_run_instead_of_losing_the_whole_item():
    """A mid-run chat fault used to escape run_agentic_alert_skill entirely.

    That discarded every K-run already completed along with any exit_reason, so an
    infrastructure blip on the last run erased the results of the ones that had worked.
    It is now recorded on the run, leaving the fault distinguishable from an agent that
    simply never created the alert.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = ChatError("gen-ai fell over")

    detail = _run_alert(mock_client, max_iterations=3)

    assert detail["exit_reason"] == "chat_error"
    assert detail["alert_created"] is False
    # Distinct from the budget case: the loop stopped on turn 1, it did not use its 3.
    assert detail["turns_used"] == 1


def test_exit_reason_simulated_user_failed_is_recorded_not_raised():
    """The harness's own simulated user failing is a harness fault, not an agent one.

    It used to propagate as a hard error, which did keep it from being scored as a content
    failure -- but also threw away the completed K-runs. SIMULATED_USER_FAILED separates the
    two just as well while keeping them, matching metric_skill and kda_skill.
    """
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _text_only_result()

    with _patched(mock_client, simulated_reply="unused", delete_alert=True) as mock_sim:
        mock_sim.side_effect = RuntimeError("openai down")
        try:
            detail = evaluate_agentic_alert_skill(
                host="http://host",
                token="tok",
                workspace_id="ws1",
                question="Notify me whenever the number of orders goes above 500",
                expected_output={"operator": "GREATER_THAN", "threshold": 500},
                k=1,
                max_iterations=3,
            ).detail
        except AlertSkillAssertionError as exc:
            detail = exc.detail

    assert detail["exit_reason"] == "simulated_user_failed"
    assert detail["alert_created"] is False


def test_a_chat_error_on_a_later_run_does_not_discard_the_earlier_ones():
    """K-run preservation, which is the whole point of catching rather than raising."""
    mock_client = MagicMock()
    mock_client.create_conversation.side_effect = ["conv-1", "conv-2"]
    mock_client.send_message.side_effect = [_alert_created_result(), ChatError("boom")]

    with _patched(mock_client, delete_alert=True):
        summary = run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=2,
            max_iterations=3,
        )

    assert len(summary.run_results) == 2
    assert summary.run_results[0].exit_reason is LoopExit.SUCCESS
    assert summary.run_results[1].exit_reason is LoopExit.CHAT_ERROR
    assert summary.pass_at_k is True  # run 0 still counts


def test_run_agentic_alert_skill_counts_the_turns_and_reasoning_steps_it_used():
    """QA-29110: the effort comparison reads these. A refusal still took a turn, and the turn
    count is what separates a wrong answer from a run max_iterations cut short."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _no_alert_chat_result()
    mock_client._base = "http://host/api/v1/actions/workspaces/ws1/ai"
    mock_client._auth = {"Authorization": "Bearer tok"}

    with _patched(mock_client, simulated_reply="Yes please"):
        summary = run_agentic_alert_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 100},
            k=1,
            max_iterations=2,
        )

    # _no_alert_chat_result has no tool calls and non-empty text, so the run replies once and
    # stops at max_iterations: 2 turns, 1 reasoning step each.
    assert summary.best.total_turns == 2
    assert summary.best.total_steps == 2


def test_alert_skill_writes_the_turn_and_step_counts_to_langfuse():
    """The counters exist to reach Langfuse; asserting only the dataclass would pass even if
    the scores were never written."""
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.return_value = _no_alert_chat_result()
    mock_client._base = "http://host/api/v1/actions/workspaces/ws1/ai"
    mock_client._auth = {"Authorization": "Bearer tok"}
    captured = {}

    def _capture(_submit, _identity, **kwargs):
        captured["write_scores"] = kwargs["write_scores"]

    with (
        _patched(mock_client),
        patch("gooddata_eval.core.agentic.alert_skill.submit_trace_scoring", _capture),
        pytest.raises(AlertSkillAssertionError),
    ):
        evaluate_agentic_alert_skill(
            host="http://host/api/v1/actions/workspaces/ws1/ai",
            token="tok",
            workspace_id="ws1",
            question="Create alert",
            expected_output={"operator": "GREATER_THAN", "threshold": 100},
            k=1,
            max_iterations=1,
            langfuse=MagicMock(),
            dataset_item_id="item-1",
        )

    ctx = MagicMock()
    captured["write_scores"](ctx)
    scores = {c.kwargs["name"]: c.kwargs["value"] for c in ctx.score.call_args_list}

    assert scores["turns"] == 1
    assert scores["steps"] == 1


def test_an_alert_created_before_the_stream_broke_is_still_cleaned_up():
    """The stream can break AFTER create_metric_alert already succeeded server-side.

    The id reached alert_id_to_delete only from the normal path, so the ChatError branch
    used to leave a real alert behind in the workspace -- an object leaking out of a
    failed run, which then fires for real.
    """
    partial = ChatResult.model_validate(
        {
            "text_response": "",
            "tool_call_events": [
                {
                    "functionName": "create_metric_alert",
                    "functionArguments": '{"operator": "GREATER_THAN", "threshold": 500}',
                    "result": '{"id": "alert-1"}',
                }
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = ChatError("stream died after create", partial_result=partial)

    with (
        patch("gooddata_eval.core.agentic.alert_skill.ChatClient", return_value=mock_client),
        patch("gooddata_eval.core.agentic.alert_skill._delete_alert") as mock_delete,
    ):
        run_agentic_alert_skill(
            host="http://host",
            token="tok",
            workspace_id="ws1",
            question="Notify me whenever the number of orders goes above 500",
            expected_output={"operator": "GREATER_THAN", "threshold": 500},
            k=1,
            max_iterations=1,
        )

    assert mock_delete.call_count == 1
    assert mock_delete.call_args.args[-1] == "alert-1"


@pytest.mark.parametrize(
    ("exc", "exit_value"),
    [
        (TurnTimeoutError("agent exceeded the 60s turn budget"), "agent_timeout"),
        (TurnIncompleteError("no final answer", reason="max iterations"), "turn_incomplete"),
    ],
)
def test_exit_reason_names_the_agents_own_chat_failure(exc, exit_value):
    mock_client = MagicMock()
    mock_client.create_conversation.return_value = "conv-1"
    mock_client.send_message.side_effect = exc

    detail = _run_alert(mock_client, max_iterations=3)

    assert detail["exit_reason"] == exit_value
    assert detail["alert_created"] is False


# The agent offers metrics as {type/id} and may describe one as ignoring filters, which read
# like rule 5's "no filters"; the simulated user named that metric instead of the fixture's.
def test_sim_user_is_told_which_offered_metric_to_choose() -> None:
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Threshold": 1000, "metric_id": "of_orders"})
    assert "choose the option for your goal metric (of_orders;" in prompt
    assert "repeat that option as the agent wrote it" in prompt
    assert "never changes which metric you want: rule 5 is about filters on the alert" in prompt
    # The reply repeats the agent's option; the prompt hands it no reference to volunteer.
    assert "metric/of_orders" not in prompt


# When the fixture's metric is the all-time one, nothing in the rule may steer away from it.
def test_sim_user_choice_rule_does_not_argue_against_an_all_time_goal() -> None:
    prompt = _sim_user_prompt({"Operator": "LESS_THAN", "Threshold": 1000, "metric_id": "orders_all_time"})
    assert "choose the option for your goal metric (orders_all_time;" in prompt
    assert "different metric" not in prompt


def test_sim_user_without_a_metric_gets_no_metric_choice_rule() -> None:
    assert "choose the option for your goal metric" not in _sim_user_prompt(
        {"Operator": "LESS_THAN", "Threshold": 1000}
    )
