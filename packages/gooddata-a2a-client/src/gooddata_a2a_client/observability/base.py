# (C) 2026 GoodData Corporation
"""The hooks the agent reports spans and measurements through; doing nothing unless you install them."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol

AttributeValue = str | bool | int | float
"""A span or measurement attribute value."""


class Span(Protocol):
    """One timed step of a turn."""

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        """Attach `key` = `value` to the span."""
        ...

    def record_error(self, error: BaseException) -> None:
        """Mark the span failed with `error`; its message is redacted by the error class itself."""
        ...


class Instrumentation(Protocol):
    """Receives the agent's spans and measurements; `OtelInstrumentation` sends them to OpenTelemetry."""

    @property
    def record_prompts(self) -> bool:
        """Whether spans may carry the question text."""
        ...

    def span(self, name: str, attributes: Mapping[str, AttributeValue] | None = None) -> AbstractContextManager[Span]:
        """Open a span named `name` as a child of the current one, and make it current inside the block."""
        ...

    def trace_context(self) -> tuple[str, str] | None:
        """Return the current span's trace id and span id as hex, or None outside a real trace.

        The turn's `traceparent` and `Provenance.trace_id` use them, so the client and the tracing
        backend name the same trace.
        """
        ...

    def add(self, name: str, value: int = 1, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        """Add `value` to the counter `name`."""
        ...

    def observe(self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        """Record `value` in the histogram `name`."""
        ...


class _NoSpan:
    def set_attribute(self, key: str, value: AttributeValue) -> None:
        pass

    def record_error(self, error: BaseException) -> None:
        pass


_NO_SPAN = _NoSpan()


class NoInstrumentation:
    """The default: no spans, no measurements, no trace context."""

    record_prompts = False

    def span(self, name: str, attributes: Mapping[str, AttributeValue] | None = None) -> AbstractContextManager[Span]:
        """Return a block that records nothing."""
        return _no_span()

    def trace_context(self) -> tuple[str, str] | None:
        """Return None: there is no trace to join."""
        return None

    def add(self, name: str, value: int = 1, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        """Do nothing."""

    def observe(self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        """Do nothing."""


@contextmanager
def _no_span() -> Generator[Span]:
    yield _NO_SPAN


NO_INSTRUMENTATION = NoInstrumentation()
