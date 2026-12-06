# (C) 2026 GoodData Corporation
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("aiosqlite")

from gooddata_a2a_client import AgentConfig, ConfigError, ConversationState, GoodDataAgent, SqlStore
from gooddata_a2a_client.answer import WriteIntent
from gooddata_a2a_client.config import RetryPolicy
from gooddata_a2a_client.federation import FederationState, PendingInput, WorkspaceRef
from gooddata_a2a_client.store import FederationStore
from gooddata_a2a_client.testing import FakeGoodDataServer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.anyio

FEDERATION = FederationState(
    last_workspaces=("sales",),
    pending=PendingInput(
        kind="choose_workspace", text="Which one?", choices=(WorkspaceRef(id="sales", title="Sales"),)
    ),
    turns=2,
    updated_at=2.0,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def state(context_id: str = "ctx") -> ConversationState:
    return ConversationState(context_id=context_id, protocol_version="1.0", updated_at=1.0)


def url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'conversations.db'}"


async def new_store(tmp_path: Path, **kwargs: Any) -> SqlStore:
    store = SqlStore(url(tmp_path), **kwargs)
    await store.create_tables()
    return store


async def test_conversation_and_federation_state_round_trip_and_delete(tmp_path: Path) -> None:
    store = await new_store(tmp_path)
    assert isinstance(store, FederationStore)
    await store.set("k", state(), ttl_s=60)
    await store.set_federation("f", FEDERATION, ttl_s=60)
    assert await store.get("k") == state()
    assert await store.get_federation("f") == FEDERATION
    await store.delete("k")
    await store.delete("k")
    await store.delete_federation("f")
    assert await store.get("k") is None
    assert await store.get_federation("f") is None
    await store.aclose()


async def test_a_pending_change_and_input_rounds_round_trip(tmp_path: Path) -> None:
    store = await new_store(tmp_path)
    saved = ConversationState(
        context_id="ctx",
        protocol_version="1.0",
        updated_at=1.0,
        input_rounds=2,
        pending_write=WriteIntent(kind="alert", artifact="alert-proposal", summary="Alert on revenue"),
    )
    await store.set("k", saved, ttl_s=60)
    assert await store.get("k") == saved
    await store.aclose()


async def test_saving_again_overwrites_the_state(tmp_path: Path) -> None:
    store = await new_store(tmp_path)
    await store.set("k", state("first"), ttl_s=60)
    await store.set("k", state("second"), ttl_s=60)
    assert await store.get("k") == state("second")
    await store.aclose()


async def test_expired_rows_read_as_missing_and_are_purged(tmp_path: Path) -> None:
    clock = Clock()
    store = await new_store(tmp_path, clock=clock)
    await store.set("short", state(), ttl_s=10)
    await store.set_federation("f", FEDERATION, ttl_s=10)
    await store.set("long", state(), ttl_s=100)
    clock.now += 9.9
    assert await store.get("short") is not None
    clock.now += 0.1
    assert await store.get("short") is None
    assert await store.get_federation("f") is None
    assert await store.purge_expired() == 2
    assert await store.purge_expired() == 0
    assert await store.get("long") == state()
    await store.aclose()


async def test_unreadable_state_is_ignored(tmp_path: Path) -> None:
    store = await new_store(tmp_path)
    await store.set("k", state(), ttl_s=60)
    engine = create_async_engine(url(tmp_path))
    async with engine.begin() as connection:
        await connection.execute(text("UPDATE gd_a2a_conversations SET state = 'not json'"))
    await engine.dispose()
    assert await store.get("k") is None
    await store.aclose()


async def test_create_tables_twice_and_the_prefix_names_the_table(tmp_path: Path) -> None:
    store = await new_store(tmp_path, table_prefix="app_")
    await store.create_tables()
    await store.set("k", state(), ttl_s=60)
    engine = create_async_engine(url(tmp_path))
    async with engine.connect() as connection:
        rows = (await connection.execute(text("SELECT key, kind FROM app_conversations"))).all()
    await engine.dispose()
    assert [tuple(row) for row in rows] == [("k", "conv")]
    await store.aclose()


async def test_a_given_engine_is_used_and_not_disposed(tmp_path: Path) -> None:
    engine = create_async_engine(url(tmp_path))
    pool = engine.sync_engine.pool
    store = SqlStore(engine=engine)
    await store.create_tables()
    await store.set("k", state(), ttl_s=60)
    await store.aclose()
    # Disposing an engine replaces its pool.
    assert engine.sync_engine.pool is pool
    async with engine.connect() as connection:
        assert (await connection.execute(text("SELECT count(*) FROM gd_a2a_conversations"))).scalar() == 1
    await engine.dispose()


async def test_needs_exactly_one_of_url_and_engine(tmp_path: Path) -> None:
    engine = create_async_engine(url(tmp_path))
    with pytest.raises(ConfigError):
        SqlStore()
    with pytest.raises(ConfigError):
        SqlStore(url(tmp_path), engine=engine)
    await engine.dispose()


async def test_a_database_other_than_postgresql_or_sqlite_is_refused() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    engine.sync_engine.dialect.name = "mysql"
    with pytest.raises(ConfigError, match="PostgreSQL and SQLite"):
        SqlStore(engine=engine)
    await engine.dispose()


async def test_repr_shows_the_dialect_but_not_the_url() -> None:
    store = SqlStore("sqlite+aiosqlite:///secret-path.db")
    assert "sqlite" in repr(store)
    assert "secret" not in repr(store)
    await store.aclose()


async def test_a_second_agent_on_the_same_database_continues_the_conversation(tmp_path: Path) -> None:
    server = FakeGoodDataServer(streams=["chart_follow_up"])
    no_wait = RetryPolicy(backoff_base_s=0.0, backoff_max_s=0.0)
    config = AgentConfig(host=server.host, token="tok", workspace=server.workspace, agent="a", retry=no_wait)
    stores = [await new_store(tmp_path), await new_store(tmp_path)]
    async with server.client() as http:
        first = await GoodDataAgent(config, http=http, store=stores[0]).ask("Top 5", thread="t1")
        await GoodDataAgent(config, http=http, store=stores[1]).ask("And the bottom 3?", thread="t1")
    context_ids = [p.body["params"]["message"].get("contextId") for p in server.posts]
    assert context_ids == [None, first.context_id]
    for store in stores:
        await store.aclose()


def test_the_package_imports_without_sqlalchemy_and_names_the_extra() -> None:
    code = (
        "import sys\n"
        "sys.modules['sqlalchemy'] = None\n"
        "import gooddata_a2a_client\n"
        "from gooddata_a2a_client import *\n"
        "from gooddata_a2a_client.store import *\n"
        "from gooddata_a2a_client import ConfigError\n"
        "for module in (gooddata_a2a_client, gooddata_a2a_client.store):\n"
        "    try:\n"
        "        module.SqlStore\n"
        "    except ConfigError as error:\n"
        '        assert "gooddata-a2a-client[sql]" in str(error), error\n'
        "    else:\n"
        "        raise AssertionError('SqlStore imported without sqlalchemy')\n"
        "try:\n"
        "    gooddata_a2a_client.NoSuchName\n"
        "except AttributeError:\n"
        "    pass\n"
    )
    subprocess.run([sys.executable, "-I", "-c", code], check=True)
