# (C) 2026 GoodData Corporation
"""Test your integration offline: a fake GoodData A2A server and recorded streams.

The streams under `streams/` were recorded from GoodData Cloud for A2A 0.3 and 1.0. Each file
states its source: `recorded` for a real turn, `derived` for a failure case cut or edited from a
real turn.
"""

from gooddata_a2a_client.testing.fake_redis import FakeRedis
from gooddata_a2a_client.testing.fake_server import (
    DEFAULT_HOST,
    DEFAULT_WORKSPACE,
    DirectoryEntry,
    FakeGoodDataServer,
    RecordedRequest,
    RecordedTurn,
    WorkspaceScenario,
    load_stream,
    stream_names,
)

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_WORKSPACE",
    "DirectoryEntry",
    "FakeGoodDataServer",
    "FakeRedis",
    "RecordedRequest",
    "RecordedTurn",
    "WorkspaceScenario",
    "load_stream",
    "stream_names",
]
