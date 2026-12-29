# (C) 2026 GoodData Corporation
"""JSON fixtures under ``fixtures/`` read with their top-level shape checked."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_FIXTURES = Path(__file__).parent / "fixtures"


def fixture_object(name: str) -> dict[str, Any]:
    """A fixture whose top level is a non-empty JSON object; any other shape is a broken fixture."""
    raw: Any = json.loads((_FIXTURES / name).read_text())
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{name} must hold a non-empty JSON object, got {type(raw).__name__}")
    return raw
