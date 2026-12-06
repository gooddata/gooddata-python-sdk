# (C) 2026 GoodData Corporation
"""Conversation state in a SQL database, shared by every instance of your orchestrator.

Needs the `sql` extra: `pip install gooddata-a2a-client[sql]`, plus the async driver for your
database: `asyncpg` for PostgreSQL or `aiosqlite` for SQLite. Other databases are refused: the
store saves with a single upsert statement, which it has only for these two.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import Column, Double, MetaData, String, Table, Text, delete, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.store.base import ConversationState
from gooddata_a2a_client.store.federation import FederationState

_logger = get_logger(__name__)

Kind = Literal["conv", "fed"]
SUPPORTED_DIALECTS = ("postgresql", "sqlite")
StateT = TypeVar("StateT", bound=BaseModel)


class SqlStore:
    """Keeps conversation state in one SQL table, as JSON with an expiry.

    A drop-in for `RedisStore` where a database is what you have: the same keys, the same JSON, so
    two instances of your orchestrator on one database continue each other's conversations. Keys
    come from `conversation_key()` and `federation_key()`, so chat ids and user ids never appear in
    the table. Expired rows read as missing; delete them with `purge_expired()`, for example from a
    scheduled job. The table is created by `create_tables()`, or by your own migrations.

    Table `{table_prefix}conversations`: `key` (primary key), `kind` (`conv` or `fed`), `state`
    (JSON text), `updated_at` and `expires_at` (seconds since the epoch, `expires_at` indexed).
    """

    def __init__(
        self,
        url: str | None = None,
        *,
        engine: AsyncEngine | None = None,
        table_prefix: str = "gd_a2a_",
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Create the store from a database URL or from an engine you already have.

        Args:
            url: An async SQLAlchemy URL, such as `postgresql+asyncpg://...` or
                `sqlite+aiosqlite:///conversations.db`.
            engine: An `AsyncEngine`; it is not disposed by `aclose()`.
            table_prefix: Prefix of the table name.
            clock: Wall clock in seconds since the epoch, shared by every instance; injectable for tests.

        Raises:
            ConfigError: Neither or both of `url` and `engine` are given, or the database is not
                PostgreSQL or SQLite.
        """
        if (url is None) == (engine is None):
            raise ConfigError(detail="Give SqlStore a database URL or an engine, not both or neither.")
        resolved = engine if engine is not None else create_async_engine(url or "")
        if resolved.dialect.name not in SUPPORTED_DIALECTS:
            raise ConfigError(detail=f"SqlStore supports PostgreSQL and SQLite, not {resolved.dialect.name!r}.")
        self._owned = engine is None
        self._engine = resolved
        self._clock = clock
        self._table = Table(
            f"{table_prefix}conversations",
            MetaData(),
            Column("key", String(512), primary_key=True),
            Column("kind", String(8), nullable=False),
            Column("state", Text, nullable=False),
            # Double precision: a single-precision float holds epoch seconds only to about a minute.
            Column("updated_at", Double, nullable=False),
            Column("expires_at", Double, nullable=False, index=True),
        )

    async def create_tables(self) -> None:
        """Create the table and its index if they do not exist."""
        async with self._engine.begin() as connection:
            await connection.run_sync(self._table.metadata.create_all)

    async def get(self, key: str) -> ConversationState | None:
        """Return the state saved under `key`, or None when there is none, it expired or is unreadable."""
        return await self._read(key, ConversationState)

    async def set(self, key: str, state: ConversationState, ttl_s: int) -> None:
        """Save `state` under `key` for `ttl_s` seconds."""
        await self._write(key, "conv", state, ttl_s)

    async def delete(self, key: str) -> None:
        """Remove the state saved under `key`, if any."""
        await self._delete(key)

    async def get_federation(self, key: str) -> FederationState | None:
        """Return the federation state saved under `key`, or None when there is none, it expired or is unreadable."""
        return await self._read(key, FederationState)

    async def set_federation(self, key: str, state: FederationState, ttl_s: int) -> None:
        """Save the federation state under `key` for `ttl_s` seconds."""
        await self._write(key, "fed", state, ttl_s)

    async def delete_federation(self, key: str) -> None:
        """Remove the federation state saved under `key`, if any."""
        await self._delete(key)

    async def purge_expired(self) -> int:
        """Delete expired rows and return how many were deleted."""
        async with self._engine.begin() as connection:
            result = await connection.execute(delete(self._table).where(self._table.c.expires_at <= self._clock()))
        return result.rowcount

    async def aclose(self) -> None:
        """Dispose of the engine the store created from a URL."""
        if self._owned:
            await self._engine.dispose()

    def __repr__(self) -> str:
        # The URL can hold a password, so only the dialect is shown.
        return f"SqlStore(dialect={self._engine.dialect.name!r}, table={self._table.name!r})"

    async def _read(self, key: str, model: type[StateT]) -> StateT | None:
        table = self._table
        query = select(table.c.state).where(table.c.key == key, table.c.expires_at > self._clock())
        async with self._engine.connect() as connection:
            value = (await connection.execute(query)).scalar_one_or_none()
        if value is None:
            return None
        try:
            return model.model_validate_json(value)
        except ValidationError:
            _logger.warning("Ignoring unreadable %s state in the SQL store.", model.__name__)
            return None

    async def _write(self, key: str, kind: Kind, state: BaseModel, ttl_s: int) -> None:
        now = self._clock()
        row = {"key": key, "kind": kind, "state": state.model_dump_json(), "updated_at": now, "expires_at": now + ttl_s}
        async with self._engine.begin() as connection:
            await self._upsert(connection, row)

    async def _upsert(self, connection: AsyncConnection, row: dict[str, str | float]) -> None:
        table = self._table
        changed = {name: value for name, value in row.items() if name != "key"}
        # One statement, so two first writes of the same key cannot collide.
        if connection.dialect.name == "postgresql":
            insert = postgresql_insert(table).values(row)
            await connection.execute(insert.on_conflict_do_update(index_elements=[table.c.key], set_=changed))
        else:
            insert = sqlite_insert(table).values(row)
            await connection.execute(insert.on_conflict_do_update(index_elements=[table.c.key], set_=changed))

    async def _delete(self, key: str) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(delete(self._table).where(self._table.c.key == key))
