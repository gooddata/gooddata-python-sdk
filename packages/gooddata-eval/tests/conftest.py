# (C) 2026 GoodData Corporation
from pathlib import Path

import pytest
from gooddata_eval.core import _retry as retry_mod
from gooddata_eval.core.agentic._alert_update import SavedRecipients

from tests._fake_langfuse import FakeLangfuse


@pytest.fixture
def fixtures_dir() -> Path:
    return Path(__file__).parent / "fixtures"


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The backoff sleeps of the endpoint clients' retries, recorded instead of slept."""
    recorded: list[float] = []
    monkeypatch.setattr(retry_mod.time, "sleep", recorded.append)
    return recorded


# gd-eval reads connection and retry settings from the environment, so a developer
# shell that exports them (as a real eval run must) would otherwise rewrite what
# these tests expect -- e.g. GOODDATA_EVAL_CHAT_MAX_RETRIES=1 turns the expected
# 6 attempts into 2. CI has none of them set, so this is a no-op there.
_LEAKY_ENV = (
    "GOODDATA_TOKEN",
    "GOODDATA_HOST",
    "GOODDATA_PROFILE",
    "GOODDATA_EVAL_CHAT_MAX_RETRIES",
    "GOODDATA_EVAL_CHAT_INITIAL_BACKOFF_S",
    "GOODDATA_EVAL_CHAT_BACKOFF_FACTOR",
    "GOODDATA_EVAL_CHAT_MAX_BACKOFF_S",
    "GOODDATA_EVAL_CHAT_TURN_TIMEOUT_S",
    "GOODDATA_EVAL_CHAT_ITEM_TIMEOUT_S",
    "GOODDATA_EVAL_JOIN_GENAI_TRACE",
)


@pytest.fixture(autouse=True)
def _isolate_gooddata_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _LEAKY_ENV:
        monkeypatch.delenv(name, raising=False)
    # The join is on when unset; pin it off so a test that does not ask for it sends no join baggage.
    monkeypatch.setenv("GOODDATA_EVAL_JOIN_GENAI_TRACE", "0")


@pytest.fixture
def fake_langfuse(monkeypatch: pytest.MonkeyPatch):
    """A running fake Langfuse server with the real client's env vars pointed at it."""
    with FakeLangfuse() as server:
        monkeypatch.setenv("LANGFUSE_BASE_URL", server.base_url)
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-fake")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-fake")
        monkeypatch.delenv("LANGFUSE_HOST", raising=False)
        yield server


@pytest.fixture(autouse=True)
def _no_metric_delete_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    """A MagicMock SDK reports every metric as present, so the recheck would sleep and
    delete again. Tests of the recheck itself set the delays they need."""
    monkeypatch.setattr("gooddata_eval.core.agentic.metric_skill._DELETE_RECHECK_DELAYS_S", ())


@pytest.fixture(autouse=True)
def _no_alert_automation_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The alert runner lists the workspace's automations over HTTP before and after a run.
    Tests have no server: an unlistable workspace skips the cleanup by named id."""
    monkeypatch.setattr("gooddata_eval.core.agentic.alert_skill._automation_ids", lambda *_args: None)


_UNSET = SavedRecipients(internal=(), external=())


class StoredAlert:
    """What the fake workspace holds for an alert the agent created. A test that scores recipients sets
    ``recipients`` (None: the alert does not exist) or ``error``; reading an unset one fails the test.
    ``owner_email`` and ``owner_email_error`` are what looking up the token owner's email returns."""

    def __init__(self) -> None:
        self.recipients: SavedRecipients | None = _UNSET
        self.error: str | None = None
        self.owner_email: str | None = None
        self.owner_email_error: str | None = None
        self.read_ids: list[str | None] = []

    def read(
        self,
        _api: object,
        alert_id: str | None,
        named_id: str | None = None,
        _existing_ids: set[str] | None = None,
    ) -> tuple[SavedRecipients | None, str | None]:
        self.read_ids.append(alert_id or named_id)
        if self.error is not None:
            return None, self.error
        if self.recipients is _UNSET:
            pytest.fail("The run read the stored alert: set stored_alert.recipients to the alert the test means")
        return self.recipients, None

    def email_of(self, _host: str, _token: str, _user_id: str) -> tuple[str | None, str | None]:
        return self.owner_email, self.owner_email_error


@pytest.fixture(autouse=True)
def stored_alert(monkeypatch: pytest.MonkeyPatch) -> StoredAlert:
    """The alert runner reads the created alert back over HTTP to score its recipients. Tests have no
    server: the read returns ``stored_alert.recipients``, which a test sets to the alert it means, or fails
    with ``stored_alert.error`` when that is set."""
    stored = StoredAlert()
    monkeypatch.setattr("gooddata_eval.core.agentic.alert_skill._read_saved_recipients", stored.read)
    monkeypatch.setattr("gooddata_eval.core.agentic.alert_skill._resolve_user_email", stored.email_of)
    return stored
