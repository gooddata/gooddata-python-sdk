# (C) 2026 GoodData Corporation
"""One event shape for both protocol versions, and the folding of a stream into one task.

a2a-sdk 1.x hands every event over as a protobuf `StreamResponse`, whichever protocol was on the
wire (its 0.3 transport converts). The raw path reads the JSON-RPC `result` payloads directly, in
the 0.3 shape (`kind`, kebab-case states, `final`) or the 1.0 shape (wrapped events,
`TASK_STATE_*`). Both end in `WireEvent`, so readers and fixtures never care which produced it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Literal

from a2a.types import StreamResponse
from google.protobuf.json_format import MessageToDict

from gooddata_a2a_client.errors import ProtocolError

EventKind = Literal["task", "status", "artifact", "message"]

TERMINAL_STATES = frozenset({"completed", "input-required", "auth-required", "failed", "canceled", "rejected"})

_WRAPPED: dict[str, EventKind] = {
    "task": "task",
    "statusUpdate": "status",
    "artifactUpdate": "artifact",
    "message": "message",
}
# Members whose content belongs to the agent or the caller, never to the protocol.
_OPAQUE = frozenset({"data", "metadata"})
_LEGACY_KINDS: dict[str, EventKind] = {
    "task": "task",
    "status-update": "status",
    "artifact-update": "artifact",
    "message": "message",
}


@dataclass(frozen=True)
class WireEvent:
    """One stream event in the canonical shape.

    Attributes:
        kind: `task` (a whole task), `status` (a status update), `artifact` (an artifact update) or
            `message` (a bare message instead of a task).
        payload: The event as camelCase JSON, with states (`input-required`), roles (`agent`) and
            parts (`{"text": ...}`, `{"data": ...}`, `{"file": ...}`) normalized.
    """

    kind: EventKind
    payload: dict[str, Any]

    @property
    def state(self) -> str | None:
        """The task state this event reports, if any."""
        if self.kind == "message":
            return None
        status = self.payload.get("status")
        return status.get("state") if isinstance(status, dict) else None


def from_stream_response(response: StreamResponse) -> WireEvent:
    """Normalize an a2a-sdk `StreamResponse`.

    Args:
        response: One event as the SDK yields it.

    Returns:
        The canonical event.

    Raises:
        ProtocolError: The response carries no known event.
    """
    return from_json(_integral_numbers(MessageToDict(response)))


def _integral_numbers(value: Any) -> Any:
    # A data part is a protobuf `Value`, which holds every number as a double, so `MessageToDict`
    # returns 1000.0 where GoodData sent 1000. Turn whole numbers back into ints, as the JSON had
    # them, so a count such as `rowCount` reads as an int on both paths.
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _integral_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_integral_numbers(item) for item in value]
    return value


def from_json(result: Any) -> WireEvent:
    """Normalize a raw JSON-RPC `result` payload of either protocol version.

    Args:
        result: The `result` member of one streamed JSON-RPC response.

    Returns:
        The canonical event.

    Raises:
        ProtocolError: The payload is not a known event.
    """
    if not isinstance(result, dict):
        raise ProtocolError(detail=f"Stream event is not an object: {type(result).__name__}")
    if "kind" in result:
        kind = _LEGACY_KINDS.get(result["kind"])
        body = result
    else:
        wrapper = next((key for key in _WRAPPED if key in result), None)
        kind = _WRAPPED.get(wrapper) if wrapper else None
        body = result[wrapper] if wrapper else None
    if kind is None or not isinstance(body, dict):
        raise ProtocolError(detail=f"Unknown stream event with keys {sorted(result)[:5]}")
    return WireEvent(kind=kind, payload=_normalize(body))


def _normalize(value: Any) -> Any:
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key in ("kind", "final"):
            continue
        if key in _OPAQUE:
            out[key] = copy.deepcopy(item)
        elif key == "state" and isinstance(item, str):
            out[key] = _state(item)
        elif key == "role" and isinstance(item, str):
            out[key] = item.removeprefix("ROLE_").lower()
        elif key == "parts" and isinstance(item, list):
            out[key] = [_part(part) for part in item]
        else:
            out[key] = _normalize(item)
    return out


def _state(value: str) -> str:
    if value.startswith("TASK_STATE_"):
        value = value.removeprefix("TASK_STATE_").lower().replace("_", "-")
    return "unknown" if value in ("unspecified", "") else value


def _part(part: Any) -> Any:
    if not isinstance(part, dict):
        return part
    # Part content belongs to the agent: copied as sent, never normalized.
    out = {k: copy.deepcopy(v) for k, v in part.items() if k != "kind"}
    # 1.0 carries a file as url/raw plus filename and media type; 0.3 as a nested "file" object.
    if "file" not in out and ("url" in out or "raw" in out):
        out = {
            "file": {k: out.pop(k) for k in ("url", "raw", "filename", "mediaType") if k in out},
            **out,
        }
    return out


@dataclass
class TaskFolder:
    """Fold a stream's events into one task snapshot, the way the server's task would look.

    Attributes:
        task: The task so far: `id`, `contextId`, `status`, `artifacts`, as canonical JSON.
    """

    task: dict[str, Any] = field(default_factory=dict)

    @property
    def state(self) -> str | None:
        """The latest task state, or None before any status arrived."""
        status = self.task.get("status")
        return status.get("state") if isinstance(status, dict) else None

    @property
    def context_id(self) -> str | None:
        """GoodData's conversation id, once the server sent it."""
        return self.task.get("contextId")

    @property
    def task_id(self) -> str | None:
        """The task id, once the server sent it."""
        return self.task.get("id")

    @property
    def is_terminal(self) -> bool:
        """Whether the task reached a state that ends the turn."""
        return self.state in TERMINAL_STATES

    def apply(self, event: WireEvent) -> None:
        """Fold one event into the task.

        Args:
            event: The next event of the stream.
        """
        payload = event.payload
        if event.kind == "task":
            artifacts = self.task.get("artifacts", [])
            self.task = copy.deepcopy(payload)
            self.task.setdefault("artifacts", artifacts)
            return
        self._adopt_ids(payload)
        if event.kind == "status":
            self.task["status"] = copy.deepcopy(payload.get("status", {}))
        elif event.kind == "artifact":
            self._apply_artifact(payload)
        else:
            # A bare message instead of a task: treat it as the completed answer.
            self.task["status"] = {"state": "completed", "message": copy.deepcopy(payload)}

    def _adopt_ids(self, payload: dict[str, Any]) -> None:
        if payload.get("taskId") and not self.task.get("id"):
            self.task["id"] = payload["taskId"]
        if payload.get("contextId") and not self.task.get("contextId"):
            self.task["contextId"] = payload["contextId"]

    def _apply_artifact(self, payload: dict[str, Any]) -> None:
        artifact = copy.deepcopy(payload.get("artifact", {}))
        artifacts: list[dict[str, Any]] = self.task.setdefault("artifacts", [])
        artifact_id = artifact.get("artifactId")
        existing = next((a for a in artifacts if artifact_id and a.get("artifactId") == artifact_id), None)
        if existing is None:
            artifacts.append(artifact)
        elif payload.get("append"):
            existing.setdefault("parts", []).extend(artifact.get("parts", []))
        else:
            artifacts[artifacts.index(existing)] = artifact
