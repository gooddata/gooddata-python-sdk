# (C) 2026 GoodData Corporation
import pytest


@pytest.fixture
def anyio_backend() -> str:
    """Run async tests (marked `pytest.mark.anyio`) on asyncio only."""
    return "asyncio"
