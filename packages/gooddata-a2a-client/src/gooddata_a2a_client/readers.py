# (C) 2026 GoodData Corporation
"""Read a folded task into an `Answer`: GoodData's artifacts, which no A2A library knows."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from typing import Any

from pydantic import BaseModel, JsonValue

from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.answer import (
    Answer,
    Chart,
    ClarifyingQuestion,
    Column,
    FoundObject,
    ReaderResult,
    Suggestion,
    UnhandledArtifact,
    to_state,
)
from gooddata_a2a_client.enrich import normalize_rows
from gooddata_a2a_client.errors import ConfigError

_logger = get_logger(__name__)

Reader = Callable[[tuple[JsonValue, ...]], BaseModel | None]
"""A reader gets the parts of every artifact with its name and returns a model, or None."""

BUILT_IN = frozenset({"visualization", "visualization-data", "clarifying-questions", "suggestions", "search-results"})
INPUT_REQUIRED_FALLBACK = "(The agent needs more information. Please clarify or provide additional context.)"
ROWS_NOT_SHARED = (
    "GoodData did not send the chart's rows. If this happens every time, the workspace may not share "
    "data with the AI (enableAiOnData is off)."
)


class ReaderRegistry:
    """Readers for artifact names the package does not read itself."""

    def __init__(self, readers: Mapping[str, Reader] | None = None) -> None:
        """Create a registry, optionally with readers to start from."""
        self._readers: dict[str, Reader] = {}
        for name, reader in (readers or {}).items():
            self.register(name, reader)

    def register(self, name: str, reader: Reader) -> None:
        """Read the artifacts called `name` with `reader`; its result lands in `Answer.extras`.

        Args:
            name: The artifact name, such as `key-driver-analysis`.
            reader: Gets the parts of every artifact with that name; returns a model or None.

        Raises:
            ConfigError: The name is empty or one the package reads itself.
        """
        if not name.strip():
            raise ConfigError(detail="A reader needs an artifact name.")
        if name in BUILT_IN:
            raise ConfigError(detail=f"The artifact {name!r} is read by the package itself.")
        self._readers[name] = reader

    def unregister(self, name: str) -> None:
        """Remove the reader for `name`, if any."""
        self._readers.pop(name, None)

    def get(self, name: str) -> Reader | None:
        """Return the reader for `name`, if any."""
        return self._readers.get(name)

    def copy(self) -> ReaderRegistry:
        """Return an independent registry with the same readers."""
        return ReaderRegistry(self._readers)

    def __contains__(self, name: object) -> bool:
        return name in self._readers


default_registry = ReaderRegistry()
"""The registry every agent starts from."""


def register_reader(name: str, reader: Reader) -> None:
    """Register `reader` for artifacts called `name` in the default registry.

    Agents created afterwards use it; an agent's own `register_reader()` affects only that agent.

    Args:
        name: The artifact name, such as `key-driver-analysis`.
        reader: Gets the parts of every artifact with that name; returns a model or None.
    """
    default_registry.register(name, reader)


def read_task(task: Mapping[str, Any], *, registry: ReaderRegistry | None = None, keep_raw: bool = False) -> Answer:
    """Read a folded task into an `Answer`, with references still as the agent wrote them.

    Args:
        task: The task from `TaskFolder.task`, in the canonical shape.
        registry: Readers for other artifact names; the default registry when None.
        keep_raw: Put the task itself in `Answer.raw`.

    Returns:
        The answer. `text` and `raw_text` are equal until titles are resolved.
    """
    registry = default_registry if registry is None else registry
    raw_status = task.get("status")
    status: dict[str, Any] = raw_status if isinstance(raw_status, dict) else {}
    state = to_state(status.get("state"))
    artifacts = [a for a in task.get("artifacts") or [] if isinstance(a, dict)]
    by_name: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        by_name.setdefault(artifact.get("name") or "", []).append(artifact)

    text = _text(task, status, artifacts, state)
    extras, unhandled = _others(by_name, registry)
    return Answer(
        text=text,
        raw_text=text,
        state=state,
        context_id=task.get("contextId") or None,
        task_id=task.get("id") or None,
        charts=_charts(by_name),
        questions=_questions(by_name),
        suggestions=_suggestions(by_name),
        objects=_objects(by_name),
        extras=extras,
        unhandled=unhandled,
        raw=dict(task) if keep_raw else None,
    )


def _text(task: Mapping[str, Any], status: Mapping[str, Any], artifacts: list[dict[str, Any]], state: str) -> str:
    # The final status message carries the answer; artifact text and agent history are fallbacks.
    message = status.get("message")
    texts = _texts(message.get("parts")) if isinstance(message, dict) else []
    if not texts:
        texts = next((t for a in reversed(artifacts) if (t := _texts(a.get("parts")))), [])
    if not texts:
        agent_messages = [
            m for m in task.get("history") or [] if isinstance(m, dict) and str(m.get("role")).lower() == "agent"
        ]
        texts = next((t for m in reversed(agent_messages) if (t := _texts(m.get("parts")))), [])
    text = "\n\n".join(texts).strip() or _proposal_text(artifacts)
    if not text and state == "input-required":
        return INPUT_REQUIRED_FALLBACK
    return text


def _proposal_text(artifacts: list[dict[str, Any]]) -> str:
    # A proposal (such as `alert-proposal`) may arrive with no message: its title and its question
    # ("Should I create this alert?") are what the user is asked.
    for artifact in reversed(artifacts):
        if not str(artifact.get("name") or "").lower().endswith("proposal"):
            continue
        for part in artifact.get("parts") or []:
            data = part.get("data") if isinstance(part, dict) else None
            if isinstance(data, dict):
                lines = [_str(data.get("title")).strip(), _str(data.get("cta")).strip()]
                if any(lines):
                    return "\n\n".join(line for line in lines if line)
    return ""


def _texts(parts: Any) -> list[str]:
    if not isinstance(parts, list):
        return []
    return [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip()]


def _data(by_name: Mapping[str, list[dict[str, Any]]], name: str) -> Iterator[dict[str, Any]]:
    for artifact in by_name.get(name, []):
        for part in artifact.get("parts") or []:
            if isinstance(part, dict) and isinstance(part.get("data"), dict):
                yield part["data"]


def _str(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _charts(by_name: Mapping[str, list[dict[str, Any]]]) -> tuple[Chart, ...]:
    inlined: dict[str, dict[str, Any]] = {}
    for data in _data(by_name, "visualization-data"):
        inlined[_str(data.get("visualizationId"))] = data
    charts = []
    for spec in _data(by_name, "visualization"):
        chart_id = _str(spec.get("id"))
        rows = inlined.pop(chart_id, None)
        base: dict[str, Any] = {
            "id": chart_id,
            "type": _str(spec.get("type")) or "table",
            "title": _str(spec.get("title")),
            "spec": spec,
        }
        charts.append(Chart(**base, **_rows(rows)) if rows is not None else Chart(**base, rows_error=ROWS_NOT_SHARED))
    # Rows whose visualization never arrived are still the agent's answer: keep them as a table.
    charts += [Chart(id=chart_id, **_rows(rows)) for chart_id, rows in inlined.items()]
    return tuple(charts)


def _rows(data: Mapping[str, Any]) -> dict[str, Any]:
    normalized = normalize_rows(data)
    normalized["columns"] = tuple(
        Column(
            name=c["name"],
            type=_str(c.get("type")) or "metric",
            format=c.get("format") if isinstance(c.get("format"), str) else None,
        )
        for c in normalized["columns"]
    )
    return normalized


def _questions(by_name: Mapping[str, list[dict[str, Any]]]) -> tuple[ClarifyingQuestion, ...]:
    out = []
    for data in _data(by_name, "clarifying-questions"):
        for question in data.get("questions") or []:
            if not isinstance(question, dict):
                continue
            control = question.get("control")
            if not isinstance(control, dict):
                control = {}
            options = tuple(
                o["text"]
                for o in control.get("options") or []
                if isinstance(o, dict) and isinstance(o.get("text"), str)
            )
            out.append(
                ClarifyingQuestion(
                    text=_str(question.get("text")), control_type=_str(control.get("type")) or "text", options=options
                )
            )
    return tuple(out)


def _suggestions(by_name: Mapping[str, list[dict[str, Any]]]) -> tuple[Suggestion, ...]:
    # The artifact is not documented: read the shapes seen so far and skip anything else.
    out: list[Suggestion] = []
    for data in _data(by_name, "suggestions"):
        follow_up = data.get("follow_up_question")
        if isinstance(follow_up, str) and follow_up.strip():
            out.append(Suggestion(text=follow_up, kind="follow_up"))
        actions = [item for item in data.get("actions") or [] if isinstance(item, dict)]
        out.extend(
            Suggestion(text=label, query=_str(item.get("query")) or None, kind="action")
            for item in actions
            if (label := _str(item.get("label")) or _str(item.get("query")))
        )
        for item in data.get("suggestions") or []:
            if isinstance(item, str) and item.strip():
                out.append(Suggestion(text=item))
            elif isinstance(item, dict):
                text = _str(item.get("text")) or _str(item.get("title")) or _str(item.get("query"))
                if text:
                    query = _str(item.get("query")) or None
                    out.append(Suggestion(text=text, query=query, kind=_str(item.get("type")) or None))
    return tuple(dict.fromkeys(out))


def _objects(by_name: Mapping[str, list[dict[str, Any]]]) -> tuple[FoundObject, ...]:
    # One turn can search more than once and find the same object again.
    found: dict[tuple[str, str], FoundObject] = {}
    for data in _data(by_name, "search-results"):
        for obj in data.get("objects") or []:
            if not isinstance(obj, dict):
                continue
            key = (_str(obj.get("type")), _str(obj.get("id")))
            if key not in found:
                found[key] = FoundObject(
                    id=key[1],
                    type=key[0],
                    title=_str(obj.get("title")) or key[1],
                    description=_str(obj.get("description")),
                )
    return tuple(found.values())


def _others(
    by_name: Mapping[str, list[dict[str, Any]]], registry: ReaderRegistry
) -> tuple[tuple[ReaderResult, ...], tuple[UnhandledArtifact, ...]]:
    extras: list[ReaderResult] = []
    unhandled: list[UnhandledArtifact] = []
    for name, artifacts in by_name.items():
        if name in BUILT_IN:
            continue
        reader = registry.get(name) if name else None
        if reader is not None:
            parts = tuple(p for a in artifacts for p in a.get("parts") or [])
            try:
                value = reader(parts)
            except Exception as error:
                # A broken reader must not lose the answer: its artifact stays visible as unhandled.
                # The type only: the error's message can quote the artifact, which holds the answer.
                _logger.warning("The reader for %r failed: %s", name, type(error).__name__)
            else:
                if value is None:
                    continue
                if isinstance(value, BaseModel):
                    extras.append(ReaderResult(name=name, value=value))
                    continue
                _logger.warning("The reader for %r returned %s, not a model.", name, type(value).__name__)
        for artifact in artifacts:
            parts = tuple(artifact.get("parts") or [])
            if not name and all(isinstance(p, dict) and set(p) <= {"text", "metadata"} for p in parts):
                continue  # an unnamed text artifact is already in the answer text
            unhandled.append(UnhandledArtifact(name=name, artifact_id=artifact.get("artifactId"), parts=parts))
    return tuple(extras), tuple(unhandled)
