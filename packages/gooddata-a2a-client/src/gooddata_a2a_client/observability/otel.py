# (C) 2026 GoodData Corporation
"""Spans and measurements of turns sent to OpenTelemetry.

Needs the `otel` extra (`opentelemetry-api`). Choosing the SDK, exporters and sampling stays with
the application: configure them as usual, then pass `OtelInstrumentation()` to `GoodDataAgent`.

One trace per turn, or per federated ask: the turn's `traceparent`, its `Provenance.trace_id`, the
client's log line and the exported spans all carry the OpenTelemetry trace id, and GoodData's own
spans join the same trace.
"""

from __future__ import annotations

import importlib
from collections.abc import Generator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from gooddata_a2a_client._redact import redact
from gooddata_a2a_client._version import __version__
from gooddata_a2a_client.errors import ConfigError
from gooddata_a2a_client.observability.base import AttributeValue, Span

INSTRUMENTATION_NAME = "gooddata_a2a_client"
PREFIX = "gooddata.a2a."
_UNITS = {
    "gooddata.a2a.turn.duration": "s",
    "gooddata.a2a.turn.first_event": "s",
}


class _OtelSpan:
    def __init__(self, span: Any, status: Any) -> None:
        self._span = span
        self._status = status
        self._recorded: BaseException | None = None

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        self._span.set_attribute(key, value)

    def record_error(self, error: BaseException) -> None:
        # The turn records an error and the agent around it records it again on the same span.
        if error is self._recorded:
            return
        self._recorded = error
        # Only the error type and its redacted message: no stack trace, no exception chain.
        self._span.add_event(
            "exception", {"exception.type": type(error).__name__, "exception.message": redact(str(error))}
        )
        self._span.set_status(self._status.Status(self._status.StatusCode.ERROR, type(error).__name__))


class OtelInstrumentation:
    """Send the agent's spans and measurements to OpenTelemetry.

    Spans: `gooddata.a2a.turn` with children `gooddata.a2a.auth`, `.resolve`, `.stream` and
    `.enrich`; a federated ask is `gooddata.a2a.federated_ask` with `.route`, `.fanout` and
    `.synthesize`, and every workspace's turn under it. Attributes name the workspace, the agent,
    the user as a hash, and the A2A context, task and state; never the question text unless
    `record_prompts` is set. Measurements: turns, turn duration, time to first event, retries,
    timeouts, clarification rounds and federation fan-out, each with `gooddata.a2a.` names.
    """

    def __init__(
        self, *, tracer_provider: Any = None, meter_provider: Any = None, record_prompts: bool = False
    ) -> None:
        """Create the instrumentation.

        Args:
            tracer_provider: The OpenTelemetry tracer provider; the global one when None.
            meter_provider: The OpenTelemetry meter provider; the global one when None.
            record_prompts: Whether spans may carry the question text. Off by default: a question
                can hold personal or confidential data.

        Raises:
            ConfigError: OpenTelemetry is not installed.
        """
        try:
            trace = importlib.import_module("opentelemetry.trace")
            metrics = importlib.import_module("opentelemetry.metrics")
        except ImportError as error:
            raise ConfigError(
                detail="OtelInstrumentation needs the otel extra: pip install gooddata-a2a-client[otel]"
            ) from error
        self._trace = trace
        self._tracer = trace.get_tracer(INSTRUMENTATION_NAME, __version__, tracer_provider=tracer_provider)
        self._meter = metrics.get_meter(INSTRUMENTATION_NAME, __version__, meter_provider=meter_provider)
        self._record_prompts = record_prompts
        self._counters: dict[str, Any] = {}
        self._histograms: dict[str, Any] = {}

    @property
    def record_prompts(self) -> bool:
        """Whether spans may carry the question text."""
        return self._record_prompts

    def span(self, name: str, attributes: Mapping[str, AttributeValue] | None = None) -> AbstractContextManager[Span]:
        """Open a span as a child of the current one; short names get the `gooddata.a2a.` prefix."""
        return self._span(name if name.startswith(PREFIX) else PREFIX + name, dict(attributes or {}))

    @contextmanager
    def _span(self, name: str, attributes: dict[str, AttributeValue]) -> Generator[Span]:
        # Errors are recorded by the agent through record_error, redacted; OpenTelemetry's own
        # recording would add the raw message and the stack trace.
        with self._tracer.start_as_current_span(
            name, attributes=attributes, record_exception=False, set_status_on_exception=False
        ) as span:
            yield _OtelSpan(span, self._trace)

    def trace_context(self) -> tuple[str, str] | None:
        """Return the current span's trace id and span id as hex, or None outside a recorded trace."""
        context = self._trace.get_current_span().get_span_context()
        if not context.is_valid:
            return None
        return format(context.trace_id, "032x"), format(context.span_id, "016x")

    def add(self, name: str, value: int = 1, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        """Add `value` to the counter `name`."""
        counter = self._counters.get(name)
        if counter is None:
            counter = self._counters[name] = self._meter.create_counter(name)
        counter.add(value, dict(attributes or {}))

    def observe(self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None) -> None:
        """Record `value` in the histogram `name`."""
        histogram = self._histograms.get(name)
        if histogram is None:
            histogram = self._histograms[name] = self._meter.create_histogram(name, unit=_UNITS.get(name, ""))
        histogram.record(value, dict(attributes or {}))
