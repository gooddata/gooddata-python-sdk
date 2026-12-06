# (C) 2026 GoodData Corporation
import pytest
from gooddata_a2a_client import (
    A2ANotEnabled,
    AuthError,
    AuthRejected,
    ConfigError,
    GoodDataAgentError,
    IdentityArgumentRejected,
    IdentityMissing,
    ProtocolError,
    StreamClosed,
    ToolArgumentError,
    TransientError,
    TurnFailed,
    TurnTimeout,
    UserNotFound,
)
from gooddata_a2a_client._redact import redact

JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJqYW5lIn0.c2lnbmF0dXJl"
PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"


@pytest.mark.parametrize(
    "error_class",
    [
        A2ANotEnabled,
        AuthRejected,
        ConfigError,
        IdentityArgumentRejected,
        IdentityMissing,
        ProtocolError,
        StreamClosed,
        ToolArgumentError,
        TransientError,
        TurnFailed,
        TurnTimeout,
        UserNotFound,
    ],
)
def test_every_error_has_a_default_user_message(error_class: type[GoodDataAgentError]) -> None:
    error = error_class()
    assert error.user_message
    assert error.detail is None
    assert str(error) == error.user_message


def test_auth_errors_share_a_base_class() -> None:
    for error_class in (IdentityMissing, UserNotFound, AuthRejected):
        assert issubclass(error_class, AuthError)
        assert issubclass(error_class, GoodDataAgentError)


def test_a_rejected_identity_argument_is_not_an_auth_failure() -> None:
    # The credential was fine; the model tried to choose the user, so a retry with new credentials is wrong.
    assert issubclass(IdentityArgumentRejected, GoodDataAgentError)
    assert not issubclass(IdentityArgumentRejected, AuthError)


def test_detail_is_scrubbed_of_credentials() -> None:
    error = AuthRejected(detail=f"401 for Authorization: Bearer {JWT} with key {PEM}")
    assert JWT not in str(error)
    assert "MIIEvQ" not in str(error)
    assert error.detail == "401 for Authorization: Bearer [REDACTED] with key [REDACTED]"


def test_redact_handles_bare_jwt_and_basic_credentials() -> None:
    assert redact(f"token={JWT}") == "token=[REDACTED]"
    assert redact("Authorization: Basic dXNlcjpwYXNz") == "Authorization: Basic [REDACTED]"
    assert redact("nothing secret here") == "nothing secret here"
