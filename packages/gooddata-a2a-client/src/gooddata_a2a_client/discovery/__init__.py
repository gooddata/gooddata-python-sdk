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

__all__ = ["CARD_TTL_S", "JSONRPC", "UNPINNED_WARNING", "Discovery", "ResolvedAgent", "endpoint_url"]
