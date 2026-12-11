# (C) 2026 GoodData Corporation
"""The workspaces a user can open, each with what it holds, to route questions between them."""

from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.errors import ConfigError, GoodDataAgentError
from gooddata_a2a_client.identity import Credential
from gooddata_a2a_client.rest import entity_client

if TYPE_CHECKING:
    from gooddata_a2a_client.agent import GoodDataAgent

_logger = get_logger(__name__)

ROUTING_CHARS = 600
_OBJECTS_PER_KIND = 500
_CONCURRENCY = 4


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class DirectoryObject(_Frozen):
    """A dataset or metric of a workspace.

    Attributes:
        id: The object id.
        type: `dataset` or `metric`.
        title: The object's title; the id when it has none.
        description: The object's description.
    """

    id: str
    type: Literal["dataset", "metric"]
    title: str
    description: str = ""


class AgentInfo(_Frozen):
    """An AI agent the user can use in a workspace.

    Attributes:
        id: The agent id, for the `agent` argument of `ask()`.
        title: The agent's name.
        description: The agent's description.
        skills: The skills the agent may use there, such as `visualization` or `alert`.
        available_to_all: Whether every user of the workspace can use it.
    """

    id: str
    title: str
    description: str = ""
    skills: tuple[str, ...] = ()
    available_to_all: bool = True


class WorkspaceProfile(_Frozen):
    """One workspace a user can open, with what it holds.

    Attributes:
        id: The workspace id.
        title: The workspace name.
        description: The workspace description.
        parent_id: The parent workspace id, for a child workspace.
        datasets: The top datasets: those with a description first, then by title.
        metrics: The top metrics, ordered the same way.
        agents: The agents the user can use there, when the directory lists them.
        routing_description: Title, description, datasets and metrics in at most 600 characters,
            for a router to choose between workspaces.
        fetched_at: When the profile was read, in seconds since the epoch.
    """

    id: str
    title: str
    description: str = ""
    parent_id: str | None = None
    datasets: tuple[DirectoryObject, ...] = ()
    metrics: tuple[DirectoryObject, ...] = ()
    agents: tuple[AgentInfo, ...] = ()
    routing_description: str = ""
    fetched_at: float = 0.0


class WorkspaceDirectory:
    """Lists the workspaces a user can open, read as that user and cached per user.

    GoodData answers each listing with what the user may see, so two users get different
    directories from one instance.

    Example:
        ```python
        directory = WorkspaceDirectory(agent)
        for workspace in await directory.list(user="jane@example.com"):
            print(workspace.title, workspace.routing_description)
        ```
    """

    def __init__(
        self,
        agent: GoodDataAgent,
        *,
        ttl_s: float = 600.0,
        top_n: int = 8,
        with_agents: bool = False,
        max_users: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the directory.

        Args:
            agent: The agent whose host, HTTP pool and credentials read the directory.
            ttl_s: How long a user's directory is reused.
            top_n: How many datasets and metrics each profile keeps; with 0 no dataset or metric
                is read, so a listing costs one request per page of workspaces.
            with_agents: Also list the agents the user can use in each workspace.
            max_users: How many users' directories are cached; the least recently used goes first.
            clock: Monotonic clock in seconds; injectable for tests.
        """
        self._agent = agent
        self._ttl_s = ttl_s
        self._top_n = top_n
        self._with_agents = with_agents
        self._max_users = max_users
        self._clock = clock
        self._cache: dict[str | None, tuple[tuple[WorkspaceProfile, ...], float]] = {}
        # A user's lock lives only while a listing holds or awaits it.
        self._locks: weakref.WeakValueDictionary[str | None, asyncio.Lock] = weakref.WeakValueDictionary()

    async def list(self, *, user: str | None = None, refresh: bool = False) -> tuple[WorkspaceProfile, ...]:
        """Return the workspaces `user` can open, in GoodData's order.

        Args:
            user: Whose directory; as `ask()` understands it.
            refresh: Read GoodData again instead of the cached directory.

        Returns:
            The profiles.

        Raises:
            GoodDataAgentError: The workspace listing failed, such as `AuthRejected`.
        """
        key = await self._agent.conversation_user(user)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._cache.get(key)
            if cached is not None and not refresh and cached[1] > self._clock():
                self._cache[key] = self._cache.pop(key)  # most recently used last
                return cached[0]
            profiles = await self._read(user)
            self._cache.pop(key, None)
            self._cache[key] = (profiles, self._clock() + self._ttl_s)
            while len(self._cache) > self._max_users:
                del self._cache[next(iter(self._cache))]
            return profiles

    async def get(self, workspace_id: str, *, user: str | None = None, refresh: bool = False) -> WorkspaceProfile:
        """Return one workspace of `user`'s directory.

        Raises:
            ConfigError: `user` cannot open the workspace, or it does not exist.
        """
        for profile in await self.list(user=user, refresh=refresh):
            if profile.id == workspace_id:
                return profile
        raise ConfigError(detail=f"Workspace {workspace_id!r} is not in the user's directory.")

    async def list_agents(self, workspace_id: str, *, user: str | None = None) -> tuple[AgentInfo, ...]:
        """Return the agents `user` can use in a workspace, with the skills each may use there."""
        credential = await entity_client(self._agent).credential(user)
        return await self._agents(workspace_id, credential)

    async def invalidate(self, user: str | None = None, *, everyone: bool = False) -> None:
        """Drop the cached directory of `user`, or of every user.

        Args:
            user: Whose directory; as passed to `list()`.
            everyone: Drop every user's directory instead.
        """
        if everyone:
            self._cache.clear()
        else:
            self._cache.pop(await self._agent.conversation_user(user), None)

    async def _read(self, user: str | None) -> tuple[WorkspaceProfile, ...]:
        entities = entity_client(self._agent)
        credential = await entities.credential(user)
        items = await entities.list_all(
            "/api/v1/entities/workspaces", credential=credential, params={"include": "parent"}, page_size=250
        )
        gate = asyncio.Semaphore(_CONCURRENCY)

        async def profile(item: Mapping[str, Any]) -> WorkspaceProfile | None:
            workspace_id = item.get("id")
            if not isinstance(workspace_id, str):
                return None
            async with gate:
                return await self._profile(workspace_id, item, credential)

        profiles = await asyncio.gather(*(profile(item) for item in items))
        return tuple(p for p in profiles if p is not None)

    async def _profile(self, workspace_id: str, item: Mapping[str, Any], credential: Credential) -> WorkspaceProfile:
        attributes = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        title = _text(attributes, "name") or workspace_id
        description = _text(attributes, "description")
        datasets = await self._objects(workspace_id, "dataset", credential) if self._top_n else ()
        metrics = await self._objects(workspace_id, "metric", credential) if self._top_n else ()
        agents = await self._listed_agents(workspace_id, credential) if self._with_agents else ()
        return WorkspaceProfile(
            id=workspace_id,
            title=title,
            description=description,
            parent_id=_parent(item),
            datasets=datasets,
            metrics=metrics,
            agents=agents,
            routing_description=routing_description(title, description, datasets, metrics),
            fetched_at=time.time(),
        )

    async def _objects(
        self, workspace_id: str, kind: Literal["dataset", "metric"], credential: Credential
    ) -> tuple[DirectoryObject, ...]:
        path = f"/api/v1/entities/workspaces/{quote(workspace_id, safe='')}/{kind}s"
        try:
            items = await entity_client(self._agent).list_all(path, credential=credential, max_items=_OBJECTS_PER_KIND)
        except GoodDataAgentError as error:
            # A workspace stays routable by its name when its model cannot be read.
            _logger.warning("Could not list the %ss of %s: %s", kind, workspace_id, type(error).__name__)
            return ()
        objects = [
            DirectoryObject(
                id=item["id"],
                type=kind,
                title=_text(item.get("attributes"), "title") or item["id"],
                description=_text(item.get("attributes"), "description"),
            )
            for item in items
            if isinstance(item.get("id"), str)
        ]
        objects.sort(key=lambda o: (not o.description, o.title.casefold()))
        return tuple(objects[: self._top_n])

    async def _listed_agents(self, workspace_id: str, credential: Credential) -> tuple[AgentInfo, ...]:
        try:
            return await self._agents(workspace_id, credential)
        except GoodDataAgentError as error:
            # Like an unreadable model: the workspace stays in the directory, without its agents.
            _logger.warning("Could not list the agents of %s: %s", workspace_id, type(error).__name__)
            return ()

    async def _agents(self, workspace_id: str, credential: Credential) -> tuple[AgentInfo, ...]:
        path = f"/api/v1/ai/workspaces/{quote(workspace_id, safe='')}/agents"
        document = await entity_client(self._agent).get(path, credential=credential)
        found = document.get("agents")
        return tuple(
            AgentInfo(
                id=agent["id"],
                title=_text(agent, "name") or agent["id"],
                description=_text(agent, "description"),
                skills=tuple(s for s in agent.get("skills") or () if isinstance(s, str)),
                available_to_all=agent.get("isAvailableToAll") is not False,
            )
            for agent in found or ()
            if isinstance(agent, dict) and isinstance(agent.get("id"), str)
        )


def routing_description(
    title: str, description: str, datasets: tuple[DirectoryObject, ...], metrics: tuple[DirectoryObject, ...]
) -> str:
    """Describe a workspace in at most 600 characters: title, description, datasets and metrics."""
    parts = [f"{title}: {description}" if description else title]
    if datasets:
        parts.append("Datasets: " + ", ".join(d.title for d in datasets))
    if metrics:
        parts.append("Metrics: " + ", ".join(m.title for m in metrics))
    text = ". ".join(parts)
    return text if len(text) <= ROUTING_CHARS else text[: ROUTING_CHARS - 1] + "…"


def _text(source: object, key: str) -> str:
    value = source.get(key) if isinstance(source, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _parent(item: Mapping[str, Any]) -> str | None:
    relationships = item.get("relationships")
    parent = relationships.get("parent") if isinstance(relationships, dict) else None
    data = parent.get("data") if isinstance(parent, dict) else None
    parent_id = data.get("id") if isinstance(data, dict) else None
    return parent_id if isinstance(parent_id, str) else None
