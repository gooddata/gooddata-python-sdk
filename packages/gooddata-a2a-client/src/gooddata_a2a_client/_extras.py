# (C) 2026 GoodData Corporation
"""Optional dependencies: turn a missing extra into an error that says what to install."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

from gooddata_a2a_client.errors import ConfigError

PACKAGE = "gooddata_a2a_client"


@contextmanager
def requires_extra(extra: str) -> Generator[None]:
    """Turn a missing third-party module, imported inside the block, into a `ConfigError` naming `extra`.

    A missing module of this package itself is a bug, not a missing extra, and is raised as it is.

    Raises:
        ConfigError: A third-party module imported in the block is not installed.
    """
    try:
        yield
    except ModuleNotFoundError as error:
        if error.name is None or error.name == PACKAGE or error.name.startswith(f"{PACKAGE}."):
            raise
        raise ConfigError(
            detail=f"This adapter needs {error.name}: pip install 'gooddata-a2a-client[{extra}]'."
        ) from None
