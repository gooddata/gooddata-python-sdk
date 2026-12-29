# (C) 2026 GoodData Corporation
"""The tool calls of chat attempts that failed and were sent again, read back from the conversation.

``ChatClient`` resends a message after a transient error. An attempt that failed may still have reached
the agent: its tool calls ran server-side (a ``set_skills`` left the skill active, a ``create_metric``
wrote a metric), but the result of the attempt that succeeded holds only its own calls. gen-ai stores
each attempt that reached it, so its calls are read back from the conversation's stored items.

The calls read back are for routing, skill diagnostics and cleanup. They are not the agent's answer:
the output checks keep reading the result of the attempt that succeeded. Exceptions: the dashboard
skill grades a draft or patch call read back when a later reply shows what it produced and no kept
turn made one (``dashboard_skill._recovered_producing_result``), and a turn that must make no document
draft (``document_skill`` ``expects_no_draft``, the agent switcher's ``document.drafted: false``) fails on
a draft call read back.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from gooddata_eval.core.models import ChatResult, ToolCallEvent

SET_SKILLS_TOOL = "set_skills"


class ItemReader(Protocol):
    """What reading a conversation back needs: ``ChatClient.list_items``."""

    def list_items(self, conversation_id: str) -> list[dict[str, Any]]: ...


@dataclass
class FailedAttemptCalls:
    """What the failed attempts of one message did, as read back from the conversation.

    ``calls`` are the tool calls that have a stored result, in the order they were stored; a
    ``set_skills`` call among them carries only the skills it activated. ``unconfirmed_skills`` are the
    skills of ``set_skills`` calls that never ran (no result) or failed (an error result). ``unreadable`` is why the
    conversation could not be read, or None. ``read_s`` is the time the read took, which is the
    harness's and not the agent's.
    """

    calls: list[ToolCallEvent] = field(default_factory=list)
    unconfirmed_skills: list[str] = field(default_factory=list)
    unreadable: str | None = None
    read_s: float = 0.0

    @property
    def set_skills_calls(self) -> list[ToolCallEvent]:
        return [call for call in self.calls if call.function_name == SET_SKILLS_TOOL]

    def routing_calls(self, result: ChatResult) -> list[ToolCallEvent]:
        """The ``set_skills`` calls that still decide which skills were active when ``result`` came back.

        Empty when ``result`` activated skills of its own: ``set_skills`` replaces the active set, so the
        attempt that answered overrode what the failed attempts declared.
        """
        return [] if activates_skills(result) else self.set_skills_calls


def activates_skills(result: ChatResult) -> bool:
    """Whether ``result`` has a ``set_skills`` call that ran: one whose result is the tool's success shape. A
    call without a result never ran, and one whose result is an error changed nothing, so the skills active
    before it stay active."""
    return any(
        call.function_name == SET_SKILLS_TOOL and _set_skills_outcome(call.result) is not None
        for call in result.tool_call_events or []
    )


def _json_dict(raw: Any) -> dict[str, Any] | None:
    """``raw`` as a dict, parsing it when it is a JSON string; None when it is neither."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


def _set_skills_outcome(result: str | None) -> dict[str, Any] | None:
    """The payload of a ``set_skills`` result that activated skills, or None.

    gen-ai's ``SetSkillsResult`` always carries a ``skills_to_activate`` list, possibly under ``data``; a
    result without one, such as an error, is not an activation.
    """
    data = _json_dict(result)
    payload = data.get("data", data) if data is not None else None
    if not isinstance(payload, dict) or not isinstance(payload.get("skills_to_activate"), list):
        return None
    return payload


def _content(item: dict[str, Any]) -> dict[str, Any]:
    raw = item.get("content")
    return raw if isinstance(raw, dict) else {}


def _stored_results(items: list[dict[str, Any]]) -> dict[str, str]:
    """The stored result of each tool result in ``items``, by call id, as the JSON text a stream carries."""
    results: dict[str, str] = {}
    for item in items:
        content = _content(item)
        call_id = content.get("callId")
        if content.get("type") != "toolResult" or not isinstance(call_id, str):
            continue
        result = content.get("result")
        results[call_id] = result if isinstance(result, str) else json.dumps(result)
    return results


def _declared_skills(arguments: dict[str, Any]) -> list[str]:
    names = arguments.get("skill_names")
    if names is None:
        names = arguments.get("skills")
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def confirmed_calls(items: list[dict[str, Any]]) -> tuple[list[ToolCallEvent], list[str]]:
    """The agent's tool calls in ``items`` that have a stored result, as events, and the skills of the
    ``set_skills`` calls that have none.

    A call without a result never ran, and one whose result is not the tool's success shape (an error)
    changed nothing, so its skills are not active and are reported as unconfirmed. A skill the result
    names as unavailable was not activated either, and is left out of the ``set_skills`` event.
    """
    results = _stored_results(items)
    events: list[ToolCallEvent] = []
    unconfirmed: list[str] = []
    for item in items:
        content = _content(item)
        name = content.get("name")
        if item.get("role") != "assistant" or content.get("type") != "toolCall" or not isinstance(name, str):
            continue
        arguments = _json_dict(content.get("arguments")) or {}
        result = results.get(str(content.get("callId")))
        if name == SET_SKILLS_TOOL:
            declared = _declared_skills(arguments)
            outcome = _set_skills_outcome(result)
            if outcome is None:
                unconfirmed.extend(declared)
                continue
            unavailable = outcome.get("unavailable_skills")
            dropped = (
                {skill for skill in unavailable if isinstance(skill, str)} if isinstance(unavailable, list) else set()
            )
            arguments = {"skill_names": [skill for skill in declared if skill not in dropped]}
        if result is None:
            continue
        events.append(ToolCallEvent(functionName=name, functionArguments=json.dumps(arguments), result=result))
    return events, unconfirmed


def failed_attempt_items(
    items: list[dict[str, Any]], failed_attempts: int, after_response_id: str | None = None
) -> list[dict[str, Any]]:
    """The stored items of the ``failed_attempts`` attempts of the last user message that came before
    the last one, in the order they were stored.

    ``items`` are a conversation's stored items, in order. gen-ai stores each attempt of a message that
    reached the agent as a response of its own: the user item and whatever the attempt did, under one
    ``responseId``, in consecutive items. Going back from the last user item's response, each earlier
    response whose user item has the same content is taken as an attempt of that message, up to
    ``failed_attempts`` of them. An attempt refused before gen-ai stored it (an HTTP 503) leaves no
    response, so an earlier message with the same text, such as a repeated confirmation, can then be
    taken for it: its calls already took effect, so routing is unchanged, but they are reported as the
    failed attempt's. A user item stored differently for each attempt (obfuscated text) ends the walk.
    So does any other response, an item without a ``responseId``, which cannot be told apart, and the
    response ``after_response_id``: the caller's last answer, before which no attempt of this message
    can lie. When that answer is the last user message stored, no attempt of the message sent since
    was stored, and nothing is taken.
    """
    responses: list[tuple[Any, list[dict[str, Any]]]] = []
    for item in items:
        response_id = item.get("responseId")
        if response_id is not None and responses and responses[-1][0] == response_id:
            responses[-1][1].append(item)
        else:
            responses.append((response_id, [item]))
    last = max(
        (index for index, (_, group) in enumerate(responses) if any(i.get("role") == "user" for i in group)),
        default=None,
    )
    if last is None or failed_attempts <= 0 or responses[last][0] in (None, after_response_id):
        # The last user message stored is the caller's answer: every attempt of the message sent since
        # was refused before gen-ai stored it, so none can be read back.
        return []
    message = next(i.get("content") for i in responses[last][1] if i.get("role") == "user")
    attempts: list[list[dict[str, Any]]] = []
    for response_id, group in reversed(responses[:last]):
        if len(attempts) >= failed_attempts or response_id is None or response_id == after_response_id:
            break
        user = next((i for i in group if i.get("role") == "user"), None)
        if user is None or user.get("content") != message:
            break
        attempts.append(group)
    return [item for group in reversed(attempts) for item in group]


def recover_failed_attempts(
    reader: ItemReader, conversation_id: str, result: ChatResult, after_response_id: str | None = None
) -> FailedAttemptCalls:
    """What the attempts that failed before ``result`` did, read from the conversation.

    Reads nothing when no attempt failed. Never raises: a conversation that cannot be read comes back
    with ``unreadable`` set, so the caller can name the harness in what it reports. ``after_response_id``
    bounds the walk back (see ``failed_attempt_items``).

    The walk can take an earlier message with the same text for a failed attempt. That is harmless for
    routing, whose calls took effect either way, but a caller that deletes what the calls created must
    only do so when every response the walk can reach is its own: a conversation it created, one its
    caller created empty just before handing it over, or one bounded by an answer it received.
    """
    if not result.failed_attempts:
        return FailedAttemptCalls()
    started = time.monotonic()
    try:
        items = reader.list_items(conversation_id)
        calls, unconfirmed = confirmed_calls(failed_attempt_items(items, result.failed_attempts, after_response_id))
    except Exception as exc:  # reported with the run, so a failure it causes reads as the harness's
        print(f"[CHAT] could not read conversation {conversation_id} back for its failed attempts: {exc}")
        return FailedAttemptCalls(unreadable=f"{type(exc).__name__}: {exc}", read_s=time.monotonic() - started)
    return FailedAttemptCalls(calls=calls, unconfirmed_skills=unconfirmed, read_s=time.monotonic() - started)
