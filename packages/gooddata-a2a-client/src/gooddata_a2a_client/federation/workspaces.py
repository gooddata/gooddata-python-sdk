# (C) 2026 GoodData Corporation
"""`WorkspaceSet`: the workspaces a federated agent may ask for one user."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence

from gooddata_a2a_client.discovery.workspaces import WorkspaceDirectory, WorkspaceProfile
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.store.federation import WorkspaceRef


class WorkspaceSet:
    """The workspaces in scope, fixed or read from the user's directory.

    A set read from a `WorkspaceDirectory` holds, for each user, only the workspaces that user can
    open. A fixed set is asked as given; GoodData still refuses a workspace the user cannot open.

    Example:
        ```python
        workspaces = WorkspaceSet.of(
            WorkspaceRef(id="sales", title="Sales", covers="Orders, revenue and discounts"),
            WorkspaceRef(id="support", title="Support", covers="Tickets and response times"),
        )
        ```
    """

    def __init__(
        self,
        *,
        refs: Sequence[WorkspaceRef] = (),
        directory: WorkspaceDirectory | None = None,
        where: Callable[[WorkspaceProfile], bool] | None = None,
        agent: str | None = None,
        name: str | None = None,
    ) -> None:
        """Create the set; use `of()`, `from_directory()` or `children_of()` instead.

        Args:
            refs: The fixed workspaces.
            directory: The directory to read the workspaces from, per user.
            where: Keeps the directory's workspaces it returns True for.
            agent: The agent to ask in directory workspaces; each workspace's default when None.
            name: Names a directory set in its `set_id`; required with `directory`.

        Raises:
            ConfigError: Neither or both of `refs` and `directory` are given, a directory set has
                no name, or a workspace id repeats.
        """
        if bool(refs) == (directory is not None):
            raise ConfigError(detail="A WorkspaceSet takes workspaces or a directory, not both or neither.")
        if directory is not None and not name:
            raise ConfigError(detail="A WorkspaceSet read from a directory needs a name, for its state key.")
        ids = [ref.id for ref in refs]
        if len(set(ids)) != len(ids):
            raise ConfigError(detail="A WorkspaceSet lists each workspace once.")
        self._refs = tuple(refs)
        self._directory = directory
        self._where = where
        self._agent = agent
        self._name = name

    @classmethod
    def of(cls, *workspaces: WorkspaceRef | str) -> WorkspaceSet:
        """Return a fixed set; a bare id becomes a workspace titled with its id."""
        return cls(refs=[w if isinstance(w, WorkspaceRef) else WorkspaceRef(id=w, title=w) for w in workspaces])

    @classmethod
    def from_directory(
        cls,
        directory: WorkspaceDirectory,
        *,
        name: str,
        where: Callable[[WorkspaceProfile], bool] | None = None,
        agent: str | None = None,
    ) -> WorkspaceSet:
        """Return the workspaces of each user's directory that `where` keeps.

        Args:
            directory: The directory to read.
            name: Names the set in its `set_id`, so changing the filter can start fresh threads.
            where: Keeps the workspaces it returns True for; every workspace when None.
            agent: The agent to ask in each workspace; each workspace's default when None.
        """
        return cls(directory=directory, where=where, agent=agent, name=name)

    @classmethod
    def children_of(cls, directory: WorkspaceDirectory, parent_id: str, *, agent: str | None = None) -> WorkspaceSet:
        """Return the child workspaces of `parent_id` that each user can open."""
        return cls(
            directory=directory,
            where=lambda profile: profile.parent_id == parent_id,
            agent=agent,
            name=f"children:{parent_id}",
        )

    @property
    def set_id(self) -> str:
        """A stable id of the set, part of the key under which threads remember their workspaces."""
        if self._directory is not None:
            return f"dir:{self._name}"
        return "ids:" + hashlib.sha256("\x1f".join(sorted(r.id for r in self._refs)).encode()).hexdigest()[:32]

    async def resolve(self, user: str | None = None) -> tuple[WorkspaceRef, ...]:
        """Return the workspaces in scope for `user`.

        Raises:
            GoodDataAgentError: Reading the directory failed.
        """
        if self._directory is None:
            return self._refs
        profiles = await self._directory.list(user=user)
        return tuple(
            WorkspaceRef(id=p.id, title=p.title, covers=p.routing_description, agent=self._agent)
            for p in profiles
            if self._where is None or self._where(p)
        )
