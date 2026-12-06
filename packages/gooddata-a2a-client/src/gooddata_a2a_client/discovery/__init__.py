# (C) 2026 GoodData Corporation
"""Find what to talk to: the agent behind an endpoint, and the workspaces a user can reach."""

from gooddata_a2a_client.discovery.card import (
    CARD_TTL_S,
    JSONRPC,
    UNPINNED_WARNING,
    Discovery,
    ResolvedAgent,
    endpoint_url,
)
from gooddata_a2a_client.discovery.workspaces import (
    AgentInfo,
    DirectoryObject,
    WorkspaceDirectory,
    WorkspaceProfile,
    routing_description,
)

__all__ = [
    "CARD_TTL_S",
    "JSONRPC",
    "UNPINNED_WARNING",
    "AgentInfo",
    "DirectoryObject",
    "Discovery",
    "ResolvedAgent",
    "WorkspaceDirectory",
    "WorkspaceProfile",
    "endpoint_url",
    "routing_description",
]
