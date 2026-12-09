# (C) 2026 GoodData Corporation. All rights reserved.
# SPDX-License-Identifier: LicenseRef-GoodData-Enterprise
"""Conversation items as gen-ai stores them, for tests that read failed chat attempts back."""

from __future__ import annotations

import json
from typing import Any


def stored_item(role: str, content: dict[str, Any], response: str | None) -> dict[str, Any]:
    return {"role": role, "content": content, "responseId": response}


def user_item(text: str, response: str | None) -> dict[str, Any]:
    return stored_item("user", {"type": "text", "text": text}, response)


def tool_call_item(name: str, response: str | None, call_id: str = "c", **arguments: Any) -> dict[str, Any]:
    return stored_item(
        "assistant", {"type": "toolCall", "callId": call_id, "name": name, "arguments": arguments}, response
    )


def tool_result_item(response: str | None, call_id: str = "c", **result: Any) -> dict[str, Any]:
    return stored_item("tool", {"type": "toolResult", "callId": call_id, "result": json.dumps(result)}, response)


def set_skills_call_item(response: str | None, *skills: str, call_id: str = "c") -> dict[str, Any]:
    return tool_call_item("set_skills", response, call_id, skill_names=list(skills))


def set_skills_items(response: str | None, *skills: str) -> list[dict[str, Any]]:
    """A set_skills call and its result, as gen-ai stores a call that ran."""
    call_id = f"c-{response}-{'-'.join(skills)}"
    return [
        set_skills_call_item(response, *skills, call_id=call_id),
        tool_result_item(response, call_id, skills_to_activate=list(skills)),
    ]


def created_metric_items(response: str | None, metric_id: str) -> list[dict[str, Any]]:
    """A create_metric call that wrote a new metric, and its result."""
    call_id = f"c-{response}-{metric_id}"
    return [
        tool_call_item("create_metric", response, call_id, title=metric_id),
        tool_result_item(response, call_id, data={"metric_id": metric_id, "created_new": True}),
    ]


def reply_item(response: str | None) -> dict[str, Any]:
    return stored_item("assistant", {"type": "multipart", "parts": [{"type": "text", "text": "Done."}]}, response)
