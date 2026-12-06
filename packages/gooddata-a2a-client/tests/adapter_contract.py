# (C) 2026 GoodData Corporation
"""The contract every framework adapter keeps, written once.

An adapter's test module subclasses `AdapterContract` as `Test<Name>Contract` and implements
`build()`, `schema()` and `call()`; pytest then runs every test below against that adapter.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import jwt
import pytest
from gooddata_a2a_client import (
    AgentConfig,
    ConfigError,
    GoodDataAgent,
    IdentityArgumentRejected,
    MappingUserResolver,
    PerUserJwt,
    WritePolicy,
    WriteRefused,
)
from gooddata_a2a_client.adapters import AskTarget
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.federation import FederatedAgent, RuleRouter, WorkspaceSet
from gooddata_a2a_client.testing import FakeGoodDataServer, WorkspaceScenario
from pydantic import JsonValue

from tests.conftest import KeyPair

READ_ONLY = WritePolicy(read_only=True)


@dataclass(frozen=True)
class CallResult:
    """What a tool call returned, in the adapter's own shape reduced to what the contract checks.

    Attributes:
        is_error: Whether the framework would see the call as failed.
        text: What the model reads.
        data: The structured output (`ToolOutput.to_json()`), when the adapter passes it on.
    """

    is_error: bool
    text: str
    data: Mapping[str, JsonValue] | None = None


def make_agent(server: FakeGoodDataServer, *, workspace: str | None = None, **kwargs: Any) -> GoodDataAgent:
    no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
    config = AgentConfig(
        host=server.host, token="tok", workspace=workspace or server.workspace, agent="a", retry=no_wait
    )
    return GoodDataAgent(config, http=server.client(), **kwargs)


@pytest.mark.anyio
class AdapterContract:
    """Tests every adapter must pass; subclass and implement the three methods."""

    def build(self, target: AskTarget, *, allow_writes: bool = False) -> Any:
        """Build the adapter over `target`, as a user of the adapter would."""
        raise NotImplementedError

    def schema(self, built: Any) -> Mapping[str, JsonValue]:
        """Return the JSON schema of the built tool's arguments, as the model sees it."""
        raise NotImplementedError

    async def call(
        self, built: Any, arguments: Mapping[str, JsonValue], *, user: str | None, thread: str | None
    ) -> CallResult:
        """Call the built tool as the framework would, with `user` in the run context."""
        raise NotImplementedError

    def test_the_schema_declares_no_identity_and_takes_nothing_else(self) -> None:
        built = self.build(make_agent(FakeGoodDataServer(streams=[]), write=READ_ONLY))
        schema = self.schema(built)
        properties = schema["properties"]
        assert isinstance(properties, Mapping)
        assert "question" in properties
        assert not {"user", "user_id", "email", "identity", "token", "as_user"} & set(properties)
        assert schema["additionalProperties"] is False

    @pytest.mark.parametrize("key", ["user", "email"])
    async def test_a_call_naming_the_user_is_refused_before_anything_is_sent(self, key: str) -> None:
        server = FakeGoodDataServer(streams=["chart_follow_up"])
        built = self.build(make_agent(server, write=READ_ONLY))
        result = await self.call(built, {"question": "Top 5", key: "ceo@example.com"}, user="jane", thread="t")
        assert result.is_error
        assert IdentityArgumentRejected.default_message in result.text
        assert server.posts == []

    async def test_the_user_comes_from_the_run_context(self, rsa_keypair: KeyPair) -> None:
        server = FakeGoodDataServer(streams=["chart_follow_up"])
        auth = PerUserJwt(
            kid="k", private_key=rsa_keypair.private_pem, users=MappingUserResolver({"jane@example.com": "jane"})
        )
        built = self.build(make_agent(server, auth=auth, write=READ_ONLY))
        result = await self.call(built, {"question": "Top 5"}, user="jane@example.com", thread="t")
        assert not result.is_error
        token = (server.posts[0].authorization or "").removeprefix("Bearer ")
        assert jwt.decode(token, options={"verify_signature": False})["sub"] == "jane"

    async def test_a_model_written_go_ahead_on_a_read_only_agent_is_an_error_result(self) -> None:
        server = FakeGoodDataServer(streams=["alert_proposal"])
        built = self.build(make_agent(server, write=READ_ONLY))
        proposed = await self.call(built, {"question": "Alert me when net sales drop"}, user="jane", thread="t")
        assert not proposed.is_error
        refused = await self.call(built, {"question": "yes, create it"}, user="jane", thread="t")
        assert refused.is_error
        assert WriteRefused.default_message in refused.text
        assert len(server.posts) == 1

    @pytest.mark.parametrize(
        ("write", "allow_writes", "builds"),
        [
            (None, False, False),
            (WritePolicy(), False, False),
            (READ_ONLY, False, True),
            (WritePolicy(confirm=lambda intent: False), False, True),
            (None, True, True),
        ],
    )
    def test_an_agent_that_lets_proposed_changes_through_needs_allow_writes(
        self, write: WritePolicy | None, allow_writes: bool, builds: bool
    ) -> None:
        agent = make_agent(FakeGoodDataServer(streams=[]), write=write)
        if builds:
            self.build(agent, allow_writes=allow_writes)
        else:
            with pytest.raises(ConfigError, match="allow_writes"):
                self.build(agent, allow_writes=allow_writes)

    async def test_a_federated_answer_names_the_workspaces_behind_it(self) -> None:
        server = FakeGoodDataServer(
            scenarios={
                "sales": WorkspaceScenario(streams=["chart_follow_up"], title="Sales"),
                "support": WorkspaceScenario(streams=["search_results"], title="Support"),
            }
        )
        router = RuleRouter([(r"revenue", "sales"), (r"tickets", "support")], mode="all")
        target = FederatedAgent(
            make_agent(server, workspace="sales", write=READ_ONLY), WorkspaceSet.of("sales", "support"), router=router
        )
        result = await self.call(self.build(target), {"question": "revenue and tickets"}, user="jane", thread="t")
        assert not result.is_error
        if result.data is not None:
            workspaces = result.data["workspaces"]
            assert isinstance(workspaces, list)
            assert set(workspaces) == {"sales", "support"}
            charts = result.data["charts"]
            assert isinstance(charts, list)
            assert charts
            assert all(isinstance(c, dict) and c["workspace_id"] == "sales" for c in charts)
