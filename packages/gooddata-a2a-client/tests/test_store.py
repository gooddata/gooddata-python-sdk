# (C) 2026 GoodData Corporation
from typing import Any

import pytest
from gooddata_a2a_client import ConfigError, ConversationState, InMemoryStore, RedisStore
from gooddata_a2a_client.answer import WriteIntent
from gooddata_a2a_client.federation import FederationState, PendingInput, WorkspaceRef
from gooddata_a2a_client.store import conversation_key, federation_key
from gooddata_a2a_client.testing import FakeRedis

pytestmark = pytest.mark.anyio


def state(context_id: str = "ctx") -> ConversationState:
    return ConversationState(context_id=context_id, protocol_version="1.0", updated_at=1.0)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_conversation_key_separates_every_part_and_hides_them() -> None:
    base: dict[str, Any] = {"thread": "slack:C1:123", "workspace": "ws", "agent": "a", "user_id": "jane.doe"}
    key = conversation_key(**base)
    assert key.startswith("gd-a2a:conv:v1:")
    assert key == conversation_key(**base)
    for part, other in (("thread", "t2"), ("workspace", "ws2"), ("agent", None), ("user_id", None)):
        changed: dict[str, Any] = {**base, part: other}
        assert conversation_key(**changed) != key
    assert "jane" not in key
    assert "slack" not in key


async def test_in_memory_store_round_trip_and_delete() -> None:
    store = InMemoryStore()
    await store.set("k", state(), ttl_s=60)
    assert await store.get("k") == state()
    await store.delete("k")
    await store.delete("k")
    assert await store.get("k") is None


async def test_in_memory_store_drops_the_least_recently_used() -> None:
    store = InMemoryStore(max_entries=2)
    await store.set("a", state("a"), ttl_s=60)
    await store.set("b", state("b"), ttl_s=60)
    await store.get("a")
    await store.set("c", state("c"), ttl_s=60)
    assert await store.get("b") is None
    assert await store.get("a") == state("a")
    assert len(store) == 2


async def test_in_memory_store_expires_entries() -> None:
    clock = Clock()
    store = InMemoryStore(clock=clock)
    await store.set("k", state(), ttl_s=10)
    clock.now = 9.9
    assert await store.get("k") is not None
    clock.now = 10
    assert await store.get("k") is None
    assert len(store) == 0


async def test_redis_store_saves_json_with_an_expiry() -> None:
    redis = FakeRedis()
    store = RedisStore(client=redis)
    await store.set("k", state(), ttl_s=600)
    assert redis.expiry["k"] == 600
    assert '"context_id":"ctx"' in redis.values["k"]
    assert await store.get("k") == state()
    await store.delete("k")
    assert await store.get("k") is None
    await store.aclose()
    assert not redis.closed


async def test_redis_store_ignores_unreadable_state() -> None:
    redis = FakeRedis()
    redis.values["k"] = "not json"
    assert await RedisStore(client=redis).get("k") is None


async def test_redis_store_needs_exactly_one_of_url_and_client() -> None:
    wrong: list[dict[str, Any]] = [{}, {"url": "redis://localhost", "client": FakeRedis()}]
    for kwargs in wrong:
        with pytest.raises(ConfigError):
            RedisStore(**kwargs)
    store = RedisStore("redis://localhost:6379/0")
    await store.aclose()


OLD_STATE_JSON = '{"context_id":"ctx","protocol_version":"0.3","updated_at":5.0}'


async def test_state_saved_before_v02_loads_with_the_new_fields_defaulted() -> None:
    redis = FakeRedis()
    redis.values["k"] = OLD_STATE_JSON
    loaded = await RedisStore(client=redis).get("k")
    assert loaded is not None
    assert (loaded.context_id, loaded.input_rounds, loaded.pending_write) == ("ctx", 0, None)


async def test_new_conversation_fields_round_trip_in_both_stores() -> None:
    saved = ConversationState(
        context_id="ctx",
        protocol_version="1.0",
        updated_at=1.0,
        input_rounds=2,
        pending_write=WriteIntent(kind="alert", artifact="alert-proposal", summary="Alert on revenue"),
    )
    for store in (InMemoryStore(), RedisStore(client=FakeRedis())):
        await store.set("k", saved, ttl_s=60)
        assert await store.get("k") == saved


def test_federation_key_separates_set_user_and_thread_and_hides_them() -> None:
    base: dict[str, Any] = {"set_id": "s1", "user_key": "jane.doe", "thread": "slack:C1:1"}
    key = federation_key(**base)
    assert key.startswith("gd-a2a:fed:v1:")
    assert key == federation_key(**base)
    for part, other in (("set_id", "s2"), ("user_key", None), ("thread", "t2")):
        changed: dict[str, Any] = {**base, part: other}
        assert federation_key(**changed) != key
    assert "jane" not in key
    assert key != conversation_key(thread="slack:C1:1", workspace="s1", agent=None, user_id="jane.doe")


FEDERATION = FederationState(
    last_workspaces=("sales", "support"),
    pending=PendingInput(
        kind="choose_workspace", text="Which one?", choices=(WorkspaceRef(id="sales", title="Sales"),)
    ),
    pending_question="How did revenue develop?",
    turns=3,
    updated_at=2.0,
)


async def test_federation_state_round_trips_and_deletes_in_both_stores() -> None:
    for store in (InMemoryStore(), RedisStore(client=FakeRedis())):
        await store.set_federation("f", FEDERATION, ttl_s=60)
        assert await store.get_federation("f") == FEDERATION
        await store.delete_federation("f")
        assert await store.get_federation("f") is None


async def test_federation_state_expires_and_redis_gets_the_ttl() -> None:
    clock = Clock()
    memory = InMemoryStore(clock=clock)
    await memory.set_federation("f", FEDERATION, ttl_s=10)
    clock.now = 10
    assert await memory.get_federation("f") is None
    redis = FakeRedis()
    await RedisStore(client=redis).set_federation("f", FEDERATION, ttl_s=600)
    assert redis.expiry["f"] == 600


async def test_redis_store_ignores_unreadable_federation_state() -> None:
    redis = FakeRedis()
    redis.values["f"] = "{"
    assert await RedisStore(client=redis).get_federation("f") is None
