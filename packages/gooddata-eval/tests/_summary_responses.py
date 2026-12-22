# (C) 2026 GoodData Corporation
"""Response bodies of the dashboard-summary endpoint captured on staging (`fixtures/summary_responses.json`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_PATH = Path(__file__).parent / "fixtures" / "summary_responses.json"


def summary_response(name: str) -> dict[str, Any]:
    """A fresh copy of one captured body: `with_agent`, `no_data` or `with_excluded`."""
    return json.loads(_PATH.read_text())[name]
