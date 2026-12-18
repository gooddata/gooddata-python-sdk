# (C) 2026 GoodData Corporation
"""SSE chat client for the agentic AI conversations API.

Ported from gdc-nas tavern-e2e app/sse_client.py (httpx instead of requests).

Why not gooddata_sdk.compute.ai_chat / ai_chat_stream? Those target the legacy
``/api/v1/actions/workspaces/{ws}/ai/chat[Stream]`` endpoint and expose a different
visualization shape (``metrics``/``dimensionality``). This evaluator scores the
*agentic* visualization (AAC ``query.fields`` shape) returned by the newer
``/api/v1/ai/workspaces/{ws}/chat/conversations`` endpoint, which is not yet
present in the generated api-client. When that endpoint lands in the SDK, this
module is the single place to swap — the runner only depends on the ChatBackend
protocol, not on this class.
"""

import contextlib
import contextvars
import functools
import json
import logging
import os
import re
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, Iterable, ParamSpec, TypeVar
from urllib.parse import quote

import httpx

from gooddata_eval.core._retry import RETRYABLE_STATUS_CODES, float_env, int_env, retry_transient
from gooddata_eval.core.chat.failed_attempts import recover_failed_attempts
from gooddata_eval.core.config import (
    DocumentFormat,
    ReasoningEffort,
    env_flag,
    normalize_document_format,
    normalize_reasoning_effort,
)
from gooddata_eval.core.langfuse.item_scope import JoinedRun, baggage_entries, current_scope, mark_joined, trace_ids_for
from gooddata_eval.core.models import ChatResult, DatasetItem
from gooddata_eval.core.timing import note_trace_latency

_log = logging.getLogger(__name__)

_P = ParamSpec("_P")
_R = TypeVar("_R")

# The retry helpers live in core/_retry.py, shared with the takeaway client. The private
# names stay importable from here: gdc-nas tavern-e2e imports them from this module.
_int_env = int_env
_float_env = float_env
_RETRYABLE_STATUS_CODES = RETRYABLE_STATUS_CODES
_retry_transient = retry_transient

SSE_DATA_PREFIX = "data: "
SSE_EVENT_PREFIX = "event: "
# gen-ai's last event, only if at least one item was already emitted (conversations_controller.py).
_RESPONSE_ENDED_EVENT = "response_ended"
# gen-ai's first event of a turn; its data carries the turn's responseId and traceId.
_RESPONSE_STARTED_EVENT = "response_started"

_METADATA_SYNC_MARKER = "METADATA_SYNC_IN_PROGRESS"
# `reason` values gen-ai puts on the error event of a turn that finished without an answer.
_TURN_INCOMPLETE_REASONS: frozenset[str] = frozenset({"max_iterations", "max_tokens", "content_filter"})
# Stands in for the `id` a persisted visualization would carry, on the fallback path
# where the agent's create_adhoc_visualization call failed and only its arguments survive.
ADHOC_VIZ_ID = "adhoc-visualization-not-persisted"

# Called with a tool-call event (camelCase, as in ``ChatResult.tool_call_events``) as soon as its result arrives,
# while the turn still streams. It runs in the read loop, so it must return at once and must not raise.
ToolResultHook = Callable[[dict[str, Any]], None]

_KNOWN_PART_TYPES: frozenset[str] = frozenset(
    {
        "text",
        "visualization",
        "dashboard",
        "dashboardPatch",
        "document",
        "report",
        "kda",
        "whatIf",
        "searchResults",
        "alertProposal",
        "clarifyingQuestions",
    }
)

# The part types ``_handle_multipart`` leaves in ``unhandled_parts``: every known type but the four it routes.
UNHANDLED_PART_TYPES: frozenset[str] = _KNOWN_PART_TYPES - {"text", "visualization", "alertProposal", "searchResults"}


class ChatError(RuntimeError):
    """Non-retryable error reported by the chat SSE stream.

    ``partial_result`` carries whatever the accumulator captured before the error fired
    (tool calls included). Callers must not assume it's complete -- fields like
    ``stream_ended`` reflect the state at the moment of the error, not a finished turn.
    ``reason`` is the error event's machine-readable code, when gen-ai sent one.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: str | None = None,
        partial_result: ChatResult | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.partial_result = partial_result
        self.reason = reason


class TransientChatError(ChatError):
    """Retryable transient error: gen-ai temporarily unavailable or still syncing metadata."""


class TurnIncompleteError(ChatError):
    """The agent ended its turn without a final answer, e.g. at its iteration limit.

    gen-ai reports this as a 502 carrying a ``reason``, which the status code alone would
    route to the transient retry. It is not transient: resending the question repeats the
    same work, and on a conversation it also puts the question into the history twice.
    Callers see it as the agent's own failure to answer.
    """


class TurnTimeoutError(ChatError):
    """The agent exceeded a wall-clock budget -- either the per-turn one or the per-item
    one spanning every turn of a conversation. Not retryable: a slow turn stays slow, and
    retrying it spends the budget again."""


# Wall-clock cap on a single agent turn, 0 = uncapped. httpx's `timeout` is per-read,
# so an agent that keeps emitting reasoning events can stream for many minutes without
# ever tripping it -- this is what bounds a runaway item and lets the run move on.
_TURN_TIMEOUT_S = _float_env("GOODDATA_EVAL_CHAT_TURN_TIMEOUT_S", 0.0)

# Wall-clock cap on one whole item, 0 = uncapped. Anchored at conversation creation, so
# for a multi-turn agentic item it bounds every turn together -- a turn cap alone lets a
# 4-turn conversation run to 4x the budget, which is not what a user would sit through.
_ITEM_TIMEOUT_S = _float_env("GOODDATA_EVAL_CHAT_ITEM_TIMEOUT_S", 0.0)

# Comma-separated `key=value` labels, e.g. `model_version=gpt-5.2,github_run_id=42`, sent as
# W3C baggage on every chat request. gen-ai's Langfuse span processor copies `langfuse_*`
# baggage onto each span it starts, so every observation of the conversation -- the cost-bearing
# generations, retries and the title trace included -- carries them from creation. Langfuse v4
# cannot add them to an observation afterwards. A value cannot contain a comma, and a key must be
# a plain token (letters, digits, `_`, `-`); any other key is skipped with a warning, because httpx
# refuses a non-ASCII header and gen-ai's OTel propagator drops or rewrites the rest.
_TRACE_LABELS_ENV = "GOODDATA_EVAL_TRACE_LABELS"
_TRACE_LABEL_KEY = re.compile(r"[A-Za-z0-9_-]+")

# When set, no conversation is deleted -- pass or fail, single-turn or agentic. The
# server-side record is what the Interaction Intelligence endpoints read, so a run meant to
# be inspected afterwards has to leave it behind. Enforced inside delete_conversation rather
# than at each call site: thirteen agentic evaluators call it twenty times between them, and
# a fourteenth kind would have been one more place to remember.
_KEEP_CONVERSATIONS = env_flag("GOODDATA_EVAL_KEEP_CONVERSATIONS")

# A run's --keep-conversations, kept apart from the process default above. A ContextVar so
# that runs overlapping in one process cannot see or undo each other's override. It reaches a
# pool worker only through the context the runner copies into each task it submits.
_RUN_KEEP_CONVERSATIONS: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "gd_eval_run_keep_conversations", default=False
)


def _retention_on() -> bool:
    """Whether a conversation ending now should be kept: the run asked to, or the process does."""
    return _RUN_KEEP_CONVERSATIONS.get() or _KEEP_CONVERSATIONS


def bind_run_retention(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Wrap ``fn`` so it runs under the calling run's ``keep_conversations`` in any thread.

    A pool worker does not inherit the submitting thread's ContextVars. Only this one is
    carried, not the whole context: the runners' other per-item ContextVars rely on each
    worker starting from its own defaults. Set and reset per call, so a pooled thread that
    later serves another run does not keep this one's override.
    """
    keep = _RUN_KEEP_CONVERSATIONS.get()

    @functools.wraps(fn)
    def _bound(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        token = _RUN_KEEP_CONVERSATIONS.set(keep)
        try:
            return fn(*args, **kwargs)
        finally:
            _RUN_KEEP_CONVERSATIONS.reset(token)

    return _bound


@functools.cache
def _warn_skipped_trace_label(key: str) -> None:
    """Warn once per key per process: every ChatClient re-reads the labels."""
    _log.warning("%s: skipping label with key %r, keys must match [A-Za-z0-9_-]+", _TRACE_LABELS_ENV, key)


def _trace_baggage() -> dict[str, str]:
    """The `baggage` header for the labels in ``GOODDATA_EVAL_TRACE_LABELS``, or none.

    Each label becomes trace metadata, and ``model_version`` -- the combo the report groups
    on -- also becomes the observation ``version``, the dimension Langfuse groups cost by.
    Values are percent-encoded: a space or comma would otherwise end the baggage entry.
    """
    labels: dict[str, str] = {}
    for pair in os.getenv(_TRACE_LABELS_ENV, "").split(","):
        key, sep, value = pair.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        if _TRACE_LABEL_KEY.fullmatch(key):
            labels[key] = value.strip()
        else:
            _warn_skipped_trace_label(key)
    entries = [f"langfuse_metadata_{k}={quote(v, safe='')}" for k, v in labels.items()]
    if labels.get("model_version"):
        entries.insert(0, f"langfuse_version={quote(labels['model_version'], safe='')}")
    return {"baggage": ",".join(entries)} if entries else {}


def set_default_turn_timeout(seconds: float | None) -> None:
    """Set the per-turn budget every ChatClient built afterwards inherits.

    The agentic evaluators construct their own clients deep in the call tree, so a CLI
    flag has to land here rather than being threaded through eight signatures.
    """
    global _TURN_TIMEOUT_S
    _TURN_TIMEOUT_S = seconds or 0.0


def set_default_item_timeout(seconds: float | None) -> None:
    """Set the per-item budget every ChatClient built afterwards inherits."""
    global _ITEM_TIMEOUT_S
    _ITEM_TIMEOUT_S = seconds or 0.0


@contextlib.contextmanager
def keep_conversations(keep: bool) -> Generator[None, None, None]:
    """Turn conversation retention on for one run, without touching the process default.

    The override lives in a ContextVar, so it applies to this context and to the contexts
    the runners copy into their pool workers, and to nothing else. Runs overlapping in one
    process each see only their own override, and leaving the scope resets this context
    alone -- there is no shared setting to restore, so the last run to exit cannot leave
    retention on for the runs after it.

    A worker still running when the run exits -- one left behind by a Ctrl-C that cancelled
    only the queued items -- runs in its own copied context, and its client also holds the
    policy it was built under, so it cannot delete a conversation the run asked to keep.

    Args:
        keep: ``True`` turns retention on for the run. ``False`` is not "delete": it supplies
            no override, so an operator who exported ``GOODDATA_EVAL_KEEP_CONVERSATIONS``
            still gets retention on a run that passes no flag.
    """
    if not keep:
        yield
        return
    token = _RUN_KEEP_CONVERSATIONS.set(True)
    try:
        yield
    finally:
        _RUN_KEEP_CONVERSATIONS.reset(token)


def _attach_conversation_id(exc: BaseException, conversation_id: str) -> None:
    """Hang ``conversation_id`` on a raised exception, where the runner reads it for the report."""
    try:
        object.__setattr__(exc, "conversation_id", conversation_id)
    except TypeError:
        pass  # C-extension exception that rejects __setattr__


def _is_retryable_exc(exc: Exception) -> bool:
    if isinstance(exc, TransientChatError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS_CODES
    # Mid-stream disconnect ("peer closed connection without sending complete
    # message body") -- pure network flake, not a real agent/content failure.
    # Confirmed live: contaminated ~1-4% of visualization runs with a hard
    # fail and zero retry attempts.
    return isinstance(exc, httpx.RemoteProtocolError)


@dataclass
class _SseAccumulator:
    text_parts: list[str] = field(default_factory=list)
    viz_reasoning_parts: list[str] = field(default_factory=list)
    visualizations: list[dict[str, Any]] = field(default_factory=list)
    alert_proposals: list[dict[str, Any]] = field(default_factory=list)
    search_results: list[dict[str, Any]] = field(default_factory=list)
    unhandled_parts: list[dict[str, Any]] = field(default_factory=list)
    clarifying_questions_item_id: str | None = None
    suggestions: dict[str, Any] | None = None
    tool_call_events: list[dict[str, Any]] = field(default_factory=list)
    call_id_to_event_index: dict[str, int] = field(default_factory=dict)
    reasoning_steps: list[dict[str, Any]] = field(default_factory=list)
    adhoc_viz_args: list[dict[str, Any]] = field(default_factory=list)
    response_id: str | None = None
    trace_id: str | None = None
    stream_ended: bool = False
    # Reference point for call_ts/result_ts below -- client-observed receipt time, not a
    # server timestamp, so only meaningful as an offset within this one turn. Wrapped in a
    # lambda, not passed as `time.monotonic` directly -- a bare function reference binds at
    # class-body execution (import time), before tests can monkeypatch `sse_mod.time.monotonic`.
    t0: float = field(default_factory=lambda: time.monotonic())


def _handle_text(content: dict[str, Any], acc: _SseAccumulator) -> None:
    text = content.get("text", "")
    if text:
        acc.text_parts.append(text)


def _handle_multipart(content: dict[str, Any], acc: _SseAccumulator, item_id: str | None = None) -> None:
    """Sort the item's parts; a ``clarifyingQuestions`` part keeps ``item_id``, since answers number questions per item.

    gen-ai puts ``suggestions`` only on the terminal user-visible multipart of a turn, so each multipart replaces
    them: a later one without suggestions leaves none, rather than an earlier one's.
    """
    suggestions = content.get("suggestions")
    acc.suggestions = suggestions if isinstance(suggestions, dict) else None
    for part in content.get("parts", []):
        ptype = part.get("type")
        if ptype == "text":
            t = part.get("text", "")
            if t:
                acc.text_parts.append(t)
                acc.viz_reasoning_parts.append(t)
        elif ptype == "visualization":
            if part.get("visualization"):
                acc.visualizations.append(part["visualization"])
        elif ptype == "alertProposal":
            # Record the part even when the server could not resolve the proposal payload
            # (``alertProposal: null``) — its mere presence is the confirmation signal, and
            # the reader falls back to a default CTA.
            acc.alert_proposals.append(part.get("alertProposal") or {})
        elif ptype == "searchResults":
            acc.search_results.append(part)
        else:
            if ptype not in _KNOWN_PART_TYPES:
                _log.warning("unknown multipart part type %r; captured as an unhandled part", ptype)
            tagged = ptype == "clarifyingQuestions" and item_id
            acc.unhandled_parts.append({**part, "itemId": item_id} if tagged else part)


def _handle_reasoning(content: dict[str, Any], acc: _SseAccumulator) -> None:
    summary = content.get("summary", "")
    if summary:
        acc.reasoning_steps.append(
            {"summary": summary, "ts": round(time.monotonic() - acc.t0, 3), "index": len(acc.reasoning_steps)}
        )


def _handle_tool_call(content: dict[str, Any], acc: _SseAccumulator) -> None:
    call_id = content.get("callId", "")
    idx = len(acc.tool_call_events)
    acc.call_id_to_event_index[call_id] = idx
    acc.tool_call_events.append(
        {
            "functionName": content.get("name", ""),
            "functionArguments": json.dumps(content.get("arguments", {})),
            "result": None,
            "call_ts": round(time.monotonic() - acc.t0, 3),
            "index": idx,
        }
    )
    # Stash visualization definition from create_adhoc_visualization so we can
    # evaluate the agent's intended answer even when the data source call fails.
    if content.get("name") == "create_adhoc_visualization":
        viz = (content.get("arguments") or {}).get("visualization")
        if viz and isinstance(viz, dict):
            acc.adhoc_viz_args.append(viz)


def _handle_tool_result(content: dict[str, Any], acc: _SseAccumulator, on_tool_result: ToolResultHook | None) -> None:
    call_id = content.get("callId", "")
    idx = acc.call_id_to_event_index.get(call_id)
    if idx is not None:
        acc.tool_call_events[idx]["result"] = content.get("result", "")
        acc.tool_call_events[idx]["result_ts"] = round(time.monotonic() - acc.t0, 3)
        if on_tool_result is not None:
            on_tool_result(dict(acc.tool_call_events[idx]))


def _build_chat_result(acc: _SseAccumulator) -> ChatResult:
    if not acc.text_parts and (acc.search_results or acc.unhandled_parts):
        _log.warning(
            "assistant turn produced no text part; %d non-text part(s) captured (%d searchResults, %d unhandled)",
            len(acc.search_results) + len(acc.unhandled_parts),
            len(acc.search_results),
            len(acc.unhandled_parts),
        )
    payload: dict[str, Any] = {
        "textResponse": "\n".join(acc.text_parts) or None,
        "alertProposals": acc.alert_proposals,
        "searchResults": acc.search_results,
        "unhandledParts": acc.unhandled_parts,
        "clarifyingQuestionsItemId": acc.clarifying_questions_item_id,
        "suggestions": acc.suggestions,
        "toolCallEvents": acc.tool_call_events,
        "reasoningStepCount": len(acc.reasoning_steps),
        "reasoningSteps": [step["summary"] for step in acc.reasoning_steps],
        "reasoningStepEvents": acc.reasoning_steps,
    }
    if acc.visualizations:
        payload["createdVisualizations"] = {
            "objects": acc.visualizations,
            "reasoning": "\n".join(acc.viz_reasoning_parts),
        }
    elif acc.adhoc_viz_args:
        # Fallback: the agent produced a correct visualization definition via
        # create_adhoc_visualization but the call failed (e.g. data source not
        # accessible). The last attempt is the agent's best answer.
        #
        # These are raw tool-call arguments, so they carry no `id` -- the server
        # mints it. The sentinel marks the chart as never persisted, and goes last so
        # that an `id` in the arguments cannot hide that. Logged because
        # a turn that called the tool and answered without a chart is otherwise
        # invisible: the user saw no chart either.
        _log.warning(
            "create_adhoc_visualization was called %d time(s) but the answer has no visualization part; "
            "scoring the last call's arguments",
            len(acc.adhoc_viz_args),
        )
        payload["createdVisualizations"] = {
            "objects": [{**acc.adhoc_viz_args[-1], "id": ADHOC_VIZ_ID}],
            "reasoning": "\n".join(acc.viz_reasoning_parts),
        }
    result = ChatResult.model_validate(payload)
    result.response_id = acc.response_id
    result.trace_id = acc.trace_id
    result.stream_ended = acc.stream_ended
    return result


def _budget_exceeded(budget: float, scope: str) -> TurnTimeoutError:
    return TurnTimeoutError(f"agent exceeded the {budget:.0f}s {scope} budget")


def _until_deadline(
    lines: Iterable[str], deadline: float | None, budget: float = 0.0, scope: str = "turn"
) -> Iterable[str]:
    """Yield `lines`, aborting once `deadline` (a monotonic timestamp) has passed.

    Checked between events rather than mid-read, so the effective cap is the budget plus
    the time of the event in flight; the client's read timeout bounds that tail.
    """
    if deadline is None:
        yield from lines
        return
    it = iter(lines)
    while True:
        try:
            line = next(it)
        except StopIteration:
            return
        except httpx.ReadTimeout as exc:
            # The read timeout is lowered to the caps, so an agent that goes silent past its
            # budget ends here rather than at the check below. Past the deadline it is the same
            # timeout; before it, a plain read timeout stays a transport failure.
            if time.monotonic() > deadline:
                raise _budget_exceeded(budget, scope) from exc
            raise
        if time.monotonic() > deadline:
            raise _budget_exceeded(budget, scope)
        yield line


def parse_sse_lines(lines: Iterable[str], on_tool_result: ToolResultHook | None = None) -> ChatResult:
    """Parse an SSE stream (iterable of decoded lines) into a ChatResult.

    ``on_tool_result`` is called with each tool call as soon as its result arrives; see ``ToolResultHook``.
    """
    acc = _SseAccumulator()
    current_event = "message"  # SSE default in the absence of an explicit "event: " line
    it = iter(lines)
    while True:
        try:
            raw_line = next(it)
        except StopIteration:
            break
        except Exception as exc:
            # Only a transport-level failure (e.g. connection drop mid-stream) is rescued
            # here -- a bug in the processing below must propagate uncaught, not get
            # mislabeled as a network error.
            partial = _build_chat_result(acc)
            if isinstance(exc, ChatError):
                # Already classified by the iterator (e.g. the turn-timeout guard):
                # re-wrapping would relabel it as a transport failure and, for
                # TransientChatError, silently flip it to non-retryable.
                if exc.partial_result is None:
                    exc.partial_result = partial
                raise
            if isinstance(exc, httpx.RemoteProtocolError):
                # Same mid-stream disconnect _is_retryable_exc already retries when it happens
                # at connect time -- here it surfaces from `next(it)` instead, so it must be
                # raised as TransientChatError or the wrapping below would mask it as
                # non-retryable and defeat the retry this class exists for.
                raise TransientChatError(f"SSE stream error: {exc}", partial_result=partial) from exc
            raise ChatError(f"SSE stream error: {exc}", partial_result=partial) from exc
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        if not line:
            current_event = "message"  # blank line ends one event block per the SSE spec
            continue
        if line.startswith(SSE_EVENT_PREFIX):
            current_event = line[len(SSE_EVENT_PREFIX) :].strip()
            if current_event == _RESPONSE_ENDED_EVENT:
                acc.stream_ended = True
            continue
        if not line.startswith(SSE_DATA_PREFIX):
            continue
        if current_event == _RESPONSE_ENDED_EVENT:
            continue
        data_str = line[len(SSE_DATA_PREFIX) :]
        if _METADATA_SYNC_MARKER in data_str:
            raise TransientChatError(
                f"SSE transient error: {_METADATA_SYNC_MARKER}",
                status_code=None,
                detail=None,
                partial_result=_build_chat_result(acc),
            )
        try:
            event_data = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if "statusCode" in event_data:
            code = event_data.get("statusCode")
            detail = event_data.get("detail")
            message = f"SSE error {code}: {detail}"
            reason = event_data.get("reason")
            if reason in _TURN_INCOMPLETE_REASONS:
                raise TurnIncompleteError(
                    message, status_code=code, detail=detail, partial_result=_build_chat_result(acc), reason=reason
                )
            if code in RETRYABLE_STATUS_CODES:
                raise TransientChatError(
                    message, status_code=code, detail=detail, partial_result=_build_chat_result(acc), reason=reason
                )
            raise ChatError(
                message, status_code=code, detail=detail, partial_result=_build_chat_result(acc), reason=reason
            )
        if event_data.get("responseId") and not acc.response_id:
            acc.response_id = event_data["responseId"]
        if current_event == _RESPONSE_STARTED_EVENT and event_data.get("traceId") and not acc.trace_id:
            acc.trace_id = event_data["traceId"]
        item = event_data.get("item")
        if not item:
            continue
        if item.get("responseId") and not acc.response_id:
            acc.response_id = item["responseId"]
        role = item.get("role")
        content: dict[str, Any] = item.get("content") or {}
        ctype = content.get("type")
        if role == "assistant":
            if ctype == "text":
                _handle_text(content, acc)
            elif ctype == "multipart":
                _handle_multipart(content, acc, item_id=item.get("itemId"))
                if any(p.get("type") == "clarifyingQuestions" for p in content.get("parts", [])):
                    acc.clarifying_questions_item_id = item.get("itemId") or acc.clarifying_questions_item_id
            elif ctype == "reasoning":
                _handle_reasoning(content, acc)
            elif ctype == "toolCall":
                _handle_tool_call(content, acc)
        elif role == "tool" and ctype == "toolResult":
            _handle_tool_result(content, acc, on_tool_result)
    return _build_chat_result(acc)


class ChatClient:
    """Single-turn AI chat client over the GoodData AI conversation endpoints."""

    def __init__(
        self,
        host: str,
        token: str,
        workspace_id: str,
        *,
        timeout: float = 300.0,
        turn_timeout_s: float | None = None,
        item_timeout_s: float | None = None,
        preserve_failed: bool = False,
        reasoning_effort: ReasoningEffort | None = None,
        agent_id: str | None = None,
        user_context: dict[str, Any] | None = None,
        document_format: DocumentFormat | None = None,
        search_options: dict[str, Any] | None = None,
    ):
        """Create a chat client bound to one workspace.

        ``reasoning_effort`` (``LOW``/``MEDIUM``/``HIGH``) is sent as
        ``options.reasoningEffort`` on every message; when None the key is omitted
        entirely and the server keeps its own default. The server honours it only
        while the ``enableGenAiReasoningEffort`` feature flag is on for the
        organization, so setting it is a request rather than a guarantee.

        ``user_context`` is sent as ``userContext`` on every message unless a call passes
        its own. gen-ai scopes each message by the context it carries and treats a message
        without one as cleared, so an agentic run's follow-up and clarification turns need
        it as much as the first question does. A call cannot clear it, since ``None`` falls
        back to it: a caller that changes or clears the context per message builds the
        client without one. The server grounds answers in it only while
        the ``enableAiContextSetup`` feature flag is on for the organization.

        ``document_format`` (``aac-v1``/``aac-v2``) is sent as ``options.documentFormat``
        on every message and selects the document content format gen-ai drafts in for
        that turn. gen-ai keeps a draft in the format of the turn that wrote it and a
        turn in the other format cannot continue it, so follow-up and clarification
        turns carry it too. When None the key is omitted and the server picks the format
        from the ``enablePublisherV2`` feature flag. Any other value raises ``ValueError``.

        ``search_options`` is sent as ``options.search`` on every message, clarifying answers
        included: the request's search scope, e.g. ``{"excludeTags": ["internal"]}`` (gen-ai's
        ``SendMessageSearchOptions``). gen-ai scopes every turn by the options it carries, so
        follow-up turns need it too. When None the key is omitted and nothing is scoped.
        """
        self._base = f"{host.rstrip('/')}/api/v1/ai/workspaces/{workspace_id}/chat/conversations"
        self._auth = {"Authorization": f"Bearer {token}", **_trace_baggage()}
        # 0/None disables the cap. Also lowered onto the read timeout: the wall-clock check
        # fires between events, so a turn that goes silent needs the transport to give up too.
        budget = _TURN_TIMEOUT_S if turn_timeout_s is None else turn_timeout_s
        self._turn_timeout_s = budget or None
        item_budget = _ITEM_TIMEOUT_S if item_timeout_s is None else item_timeout_s
        self._item_timeout_s = item_budget or None
        # Anchored when a conversation is created; spans every turn taken on it.
        self._conversation_started: float | None = None
        caps = [c for c in (self._turn_timeout_s, self._item_timeout_s) if c is not None]
        http_timeout: float | httpx.Timeout = timeout
        if caps:
            http_timeout = httpx.Timeout(timeout, read=min(timeout, *caps))
        self._client = httpx.Client(timeout=http_timeout)
        self._preserve_failed = preserve_failed
        # Captured so the policy of the run that built this client outlives that run's scope;
        # see keep_conversations.
        self._keep_conversations = _retention_on()
        self._reasoning_effort = normalize_reasoning_effort(reasoning_effort)
        self._document_format = normalize_document_format(document_format)
        self._agent_id = agent_id
        self._user_context = user_context
        self._search_options = search_options
        # Run index of each conversation this client has sent to, in first-send order: every
        # agentic kind sends run 0 first, then runs 1..K-1 each on a conversation of its own.
        # A caller whose runs can be skipped names them with name_run instead.
        self._run_index: dict[str, int] = {}

    @property
    def user_context(self) -> dict[str, Any] | None:
        """The ``userContext`` sent on every message whose call passes none."""
        return self._user_context

    def name_run(self, conversation_id: str, run_idx: int) -> None:
        """Join ``conversation_id`` to the item's run ``run_idx`` (0-based), whatever its first-send order.

        For a caller that can skip a run: after a run 2 that never started, run 3 is still run 3,
        under the name its scores are written to. Call it before the conversation's first send.
        """
        self._run_index[conversation_id] = run_idx

    def create_conversation(self) -> str:
        """Create a conversation in ``EVAL`` mode and return its id.

        ``EVAL`` marks the conversation as an evaluation run, which gen-ai treats exactly like
        a user's own thread. A gen-ai whose conversation mode lacks ``EVAL`` rejects the request
        with 422; one older than the mode field ignores it and stores a ``USER`` conversation.
        """

        def _do() -> str:
            body: dict[str, str] = {"mode": "EVAL"}
            if self._agent_id:
                body["agentId"] = self._agent_id
            resp = self._client.post(self._base, headers={**self._auth, "Content-Type": "application/json"}, json=body)
            resp.raise_for_status()
            created = resp.json()
            conversation_id = created.get("conversationId") if isinstance(created, dict) else None
            if not isinstance(conversation_id, str) or not conversation_id:
                raise ValueError(f"GoodData /chat/conversations response has no usable 'conversationId': {created}")
            return conversation_id

        # NOTE: retrying create is not idempotent — a created-then-503 can leak an
        # orphaned (ephemeral) conversation. Acceptable for eval; do not reuse blindly.
        conversation_id = retry_transient(_do, is_retryable=_is_retryable_exc)
        # Anchor the per-item clock here: for an agentic item this conversation carries
        # every turn, so the budget must run from its creation, not from each send.
        self._conversation_started = time.monotonic()
        return conversation_id

    def switch_agent(self, conversation_id: str, agent_id: str) -> dict[str, Any]:
        """Bind the conversation to another agent and return the conversation.

        gen-ai answers a switch to the agent already bound as a no-op, so a retry is safe.
        A 404 means the agent-switching flag is off or the agent is unknown; 403, no access.
        """

        def _do() -> dict[str, Any]:
            resp = self._client.post(
                f"{self._base}/{conversation_id}/switchAgent",
                headers={**self._auth, "Content-Type": "application/json"},
                json={"agentId": agent_id},
            )
            resp.raise_for_status()
            body = resp.json()
            if not isinstance(body, dict):
                raise ValueError(f"GoodData switchAgent response is not an object: {body}")
            return body

        return retry_transient(_do, is_retryable=_is_retryable_exc)

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        """The conversation as gen-ai returns it (camelCase), including the bound `agentId`."""

        def _do() -> dict[str, Any]:
            resp = self._client.get(f"{self._base}/{conversation_id}", headers=self._auth)
            resp.raise_for_status()
            body = resp.json()
            if not isinstance(body, dict):
                raise ValueError(f"GoodData conversation response is not an object: {body}")
            return body

        return retry_transient(_do, is_retryable=_is_retryable_exc)

    def list_items(self, conversation_id: str) -> list[dict[str, Any]]:
        """Every stored item of the conversation, in order, as gen-ai returns them (camelCase)."""

        def _do() -> list[dict[str, Any]]:
            resp = self._client.get(f"{self._base}/{conversation_id}/items", headers=self._auth)
            resp.raise_for_status()
            body = resp.json()
            items = body.get("items") if isinstance(body, dict) else None
            if not isinstance(items, list):
                raise ValueError(f"GoodData /items response missing 'items' list: {body}")
            bad = [i for i, item in enumerate(items) if not isinstance(item, dict)]
            if bad:
                raise ValueError(f"GoodData /items entries {bad} are not objects")
            return items

        return retry_transient(_do, is_retryable=_is_retryable_exc)

    def delete_conversation(self, conversation_id: str) -> None:
        if self._keep_conversations or _retention_on():
            return
        try:
            self._client.delete(f"{self._base}/{conversation_id}", headers=self._auth)
        except httpx.HTTPError:
            pass  # best-effort cleanup

    def send_message(
        self,
        conversation_id: str,
        question: str,
        *,
        user_context: dict[str, Any] | None = None,
        on_tool_result: ToolResultHook | None = None,
    ) -> ChatResult:
        """Send one user message and return the parsed turn.

        ``on_tool_result`` sees each tool call as soon as its result arrives, before the turn ends; a retried attempt
        calls it again for the calls it repeats. It runs in the read loop: work that takes time belongs elsewhere.
        """
        return self._send(
            conversation_id,
            {"type": "text", "text": question},
            user_context=user_context,
            on_tool_result=on_tool_result,
        )

    def send_clarifying_answers(
        self,
        conversation_id: str,
        questions_item_id: str,
        answers: list[dict[str, Any]],
        *,
        user_context: dict[str, Any] | None = None,
    ) -> ChatResult:
        """Answer a questionnaire the way the chat panel does: positions plus the texts shown.

        A question left out of ``answers`` is skipped; an empty list skips them all.
        """
        content = {"type": "clarifyingAnswers", "questionsItemId": questions_item_id, "answers": answers}
        return self._send(conversation_id, content, user_context=user_context)

    def _send(
        self,
        conversation_id: str,
        content: dict[str, Any],
        *,
        user_context: dict[str, Any] | None = None,
        on_tool_result: ToolResultHook | None = None,
    ) -> ChatResult:
        url = f"{self._base}/{conversation_id}/messages"
        join_headers, joined = self._join_item_trace(conversation_id)
        headers = {**self._auth, "Accept": "text/event-stream", "Content-Type": "application/json", **join_headers}
        body: dict[str, Any] = {"item": {"role": "user", "content": content}}
        options: dict[str, Any] = {}
        if self._reasoning_effort is not None:
            options["reasoningEffort"] = self._reasoning_effort
        if self._document_format is not None:
            options["documentFormat"] = self._document_format
        if self._search_options is not None:
            options["search"] = self._search_options
        if options:
            body["options"] = options
        # A per-call context overrides the client's. Only sent when there is one: gen-ai
        # accepts an explicit null, so assigning unconditionally would quietly change every
        # request that has no attachment.
        context = user_context if user_context is not None else self._user_context
        if context is not None:
            body["userContext"] = context

        attempts = 0

        def _do() -> ChatResult:
            nonlocal attempts
            attempts += 1
            # Set fresh on every retry attempt (before opening this attempt's stream, so its
            # own connection setup time counts) -- excludes not just the sleep backoff between
            # attempts, but the entire duration of any earlier failed attempt.
            t0 = time.monotonic()
            deadline, budget, scope = self._deadline(t0)
            try:
                with self._client.stream("POST", url, json=body, headers=headers) as resp:
                    resp.raise_for_status()
                    try:
                        result = parse_sse_lines(
                            _until_deadline(resp.iter_lines(), deadline, budget, scope), on_tool_result
                        )
                    except ChatError as exc:
                        if exc.partial_result is not None:
                            exc.partial_result.turn_wall_clock_sec = time.monotonic() - t0
                            exc.partial_result.failed_attempts = attempts - 1
                        raise
                    result.turn_wall_clock_sec = time.monotonic() - t0
                    result.failed_attempts = attempts - 1
                    return result
            except httpx.ReadTimeout as exc:
                # A read timeout in the stream body is a ChatError by now, so this one came while
                # the response headers were awaited. An agent silent past its budget can end here
                # too when the headers are held back until the first event. Such a turn has no
                # partial result to carry its time, so it is recorded here: it is one of the slowest.
                now = time.monotonic()
                if deadline is not None and now > deadline:
                    note_trace_latency(now - t0)
                    raise _budget_exceeded(budget, scope) from exc
                raise

        try:
            result = retry_transient(_do, is_retryable=_is_retryable_exc)
        except Exception as exc:
            # The runner reads it off the exception to fill the report's conversation_id: a
            # conversation kept by --keep-conversations or --preserve-failed is otherwise
            # unfindable once its turn has raised. An evaluator that set its own keeps it.
            if getattr(exc, "conversation_id", None) is None:
                _attach_conversation_id(exc, conversation_id)
            if not isinstance(exc, ChatError):
                raise
            if joined is not None and exc.partial_result is not None:
                self._record_join(conversation_id, exc.partial_result.trace_id, joined)
            # Only a turn the agent itself ran long or left unanswered has a response time worth
            # reporting: one that hit a turn or item deadline, or ended without a final answer.
            # Those are the slowest turns, and leaving them out would pull the tail down exactly
            # when the agent is slowest. Any other ChatError is a failed request, not a response:
            # when a 503 outlasts its retries, the figure on the partial result is the last
            # attempt's ~0s, and recording it would put a fast response into the percentiles for a
            # turn that never answered. Evaluators may still score that partial result as a run.
            if isinstance(exc, (TurnTimeoutError, TurnIncompleteError)) and exc.partial_result is not None:
                note_trace_latency(exc.partial_result.turn_wall_clock_sec)
            raise
        # One turn is one gen-ai trace. Recorded here, from the figure the turn already carries,
        # so every caller is covered and no extra clock is read. A turn that failed without a
        # ChatError carries no partial result, so there is no response to time and it is not
        # recorded; nor is one that ended in a ChatError other than a timeout or an incomplete turn.
        note_trace_latency(result.turn_wall_clock_sec)
        if joined is not None:
            self._record_join(conversation_id, result.trace_id, joined)
        return result

    def _join_item_trace(self, conversation_id: str) -> tuple[dict[str, str], JoinedRun | None]:
        """The baggage header carrying the current item's experiment scope, and the run it names.

        Empty and None when no item scope is set, so the request goes out unchanged.
        """
        scope = current_scope()
        if scope is None:
            return {}, None
        run_idx = self._run_index.get(conversation_id)
        if run_idx is None:
            # The next index in first-send order, past any a named run already holds: after
            # run 0 and a run named 2, an unnamed conversation is run 3, not a second run 2.
            taken = set(self._run_index.values())
            run_idx = len(self._run_index)
            while run_idx in taken:
                run_idx += 1
            self._run_index[conversation_id] = run_idx
        run_name = scope.run_name(run_idx)
        labels = [self._auth["baggage"]] if self._auth.get("baggage") else []
        baggage = ",".join([*labels, *baggage_entries(scope, run_name, conversation_id)])
        return {"baggage": baggage}, JoinedRun(run_name, scope.dataset_id)

    @staticmethod
    def _record_join(conversation_id: str, reported_trace_id: str | None, run: JoinedRun) -> None:
        """Remember the conversation as joined once gen-ai reports the trace it was asked for."""
        if reported_trace_id == trace_ids_for(conversation_id)[0]:
            mark_joined(conversation_id, run)

    def _deadline(self, t0: float) -> tuple[float | None, float, str]:
        """The earlier of the turn and item caps, as (deadline, budget, scope).

        The item cap runs from conversation creation, so on a multi-turn conversation the
        remaining budget shrinks with every turn already spent.
        """
        candidates = []
        if self._turn_timeout_s is not None:
            candidates.append((t0 + self._turn_timeout_s, self._turn_timeout_s, "turn"))
        if self._item_timeout_s is not None and self._conversation_started is not None:
            candidates.append((self._conversation_started + self._item_timeout_s, self._item_timeout_s, "item"))
        if not candidates:
            return None, 0.0, "turn"
        return min(candidates)

    def ask(self, item: DatasetItem) -> ChatResult:
        """Run one conversation: create, send, parse, clean up.

        The conversation_id is attached to the returned ChatResult for tracing.
        When ``preserve_failed`` is set, failed conversations are kept on the
        server so they can be inspected after the run; the conversation_id is
        attached to the raised exception as well.
        """
        conversation_id = self.create_conversation()
        success = False
        try:
            result = self.send_message(conversation_id, item.question, user_context=item.user_context)
            result.conversation_id = conversation_id
            recovered = recover_failed_attempts(self, conversation_id, result)
            result.failed_attempt_skill_calls = recovered.routing_calls(result)
            result.failed_attempts_read_s = recovered.read_s
            success = True
            return result
        except Exception as exc:
            _attach_conversation_id(exc, conversation_id)
            raise
        finally:
            if success or not self._preserve_failed:
                self.delete_conversation(conversation_id)

    def close(self) -> None:
        self._client.close()
