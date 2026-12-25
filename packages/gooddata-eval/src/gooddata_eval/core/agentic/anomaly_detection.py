# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic anomaly-detection skill evaluation runner.

The skill is a single tool over a chart the agent builds first:

    create_adhoc_visualization(...)                     a measure over a time dimension
    execute_anomaly_detection(visualization_ref, max_points)

Its parameters say nothing about *what* to look for -- there is no threshold, no
sensitivity, no expected anomaly -- so unlike forecasting and what-if, the tool call itself
carries almost no assertable intent. What is assertable is the chart the detection ran on:
the measure and the time granularity are the whole of the question "did it look at the
right series", and getting either wrong makes the result meaningless however well the
detection itself performed.

Granularity is resolved with the tool's own token map and in its own order -- field tokens
first, then a relative date filter's granularity -- so the evaluation reads the chart the
way the service does. It differs only in which token wins inside a single reference, and
only where the service itself is not deterministic: see ``_granularity_from``.

The count of flagged points is reported but never asserted: whether a real series contains
anomalies is a property of the data, not of the agent, and a fixture that demanded some
would start failing the day the warehouse refreshed.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from gooddata_eval.core._expectation import require_object
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import failed_checks_from
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._outcome import (
    agentic_detail,
    agentic_success,
    chat_failure_exit,
    failure_message_head,
    label_runs,
    log_eval_error_score,
    raise_agentic_failure,
)
from gooddata_eval.core.agentic._trace_linker import (
    RunIdentity,
    RunTraceContext,
    SubmitTraceLink,
    open_item_trace,
    run_trace_link_inline,
    submit_trace_scoring,
    utc_now,
)
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    DatasetItem,
    LoopExit,
    ReasoningStepEvent,
    ToolCallEvent,
    shift_and_index_events,
)

_log = logging.getLogger(__name__)

_DEFAULT_K = 1
# Observed live, the agent completes this in one turn (search, build, detect). The budget
# is disambiguation headroom for questions that name an ambiguous measure.
_DEFAULT_MAX_ITERATIONS = 4

# Copied verbatim from gen-ai's own token map, so a chart this scores as monthly is the one
# the tool analysed monthly. Note there is deliberately no "date" key: `label/process_date`
# with no granularity suffix matches nothing, and the tool then refuses the call rather than
# guessing daily -- an evaluator that guessed instead would score a granularity the service
# never used. "week_us" is unreachable through tokenization (it splits into "week" and "us")
# but is kept so this stays a copy rather than an edit.
_TOKEN_TO_GRANULARITY = {
    "hour": "HOUR",
    "day": "DAY",
    "week": "WEEK",
    "week_us": "WEEK",
    "month": "MONTH",
    "quarter": "QUARTER",
    "year": "YEAR",
}


def _build_clarification_prompt(agent_message: str, expected_output: dict) -> str:
    """The simulated-user reply, mentioning only the hints the fixture actually supplies."""
    hints: list[str] = []
    metric = expected_output.get("metric")
    if metric:
        hints.append(f"the measure to analyse is {metric}")
    granularity = expected_output.get("granularity")
    if granularity:
        hints.append(f"the time granularity is {granularity}")
    period = expected_output.get("period")
    if period:
        hints.append(f"the period to cover is {period}")
    reference = "; ".join(hints)
    return (
        f"You are simulating a user in a conversation with a BI assistant that detects anomalies "
        f"in a metric over time. The assistant asked: '{agent_message}'. "
        + (f"For reference, {reference}. " if reference else "")
        + "Reply briefly as the user, answering whichever of those the assistant actually asked about."
    )


def generate_simulated_anomaly_response(agent_message: str, expected_output: dict) -> str:
    """Generate a user reply to keep the anomaly conversation going (gpt-4o-mini).

    Always OpenAI regardless of the workspace's own model: harness plumbing, not the system
    under test.
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("openai package is required for generate_simulated_anomaly_response") from exc

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise OSError("OPENAI_API_KEY environment variable is not set")

    client = OpenAI(api_key=api_key)
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": _build_clarification_prompt(agent_message, expected_output)}],
        max_tokens=150,
        temperature=0,
        timeout=30,
    )
    return response.choices[0].message.content or "Please proceed with the most complete option."


def _extract_anomaly_calls(tool_call_events: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """Return (visualization_args, execute_result) for the LAST create/execute pair.

    A new chart clears any earlier detection result: that result described the chart it
    followed. Taking the last of each independently would score a fresh series against a
    detection that never ran on it.
    """
    viz_args: dict | None = None
    execute_result: dict | None = None
    for tc in tool_call_events:
        if tc.function_name == "create_adhoc_visualization":
            args = tc.parsed_arguments() or {}
            viz = args.get("visualization")
            viz_args = viz if isinstance(viz, dict) else args
            execute_result = None
        elif tc.function_name == "execute_anomaly_detection" and tc.result:
            execute_result = tc.parsed_result()
    return viz_args, execute_result


def _granularity_from(value: str) -> str | None:
    """The granularity a field reference names, taking the LAST recognised token.

    gen-ai tokenizes the same string into a *set* and returns the first match it iterates,
    which is stable for a reference naming one granularity -- the normal case, including
    every date label in the eval workspace. It is not stable for a reference naming two,
    e.g. a snake_case ``first_day_quarter.month`` whose tokens contain "day", "quarter" and
    "month": there the service's answer depends on set iteration order. Reading the last
    token instead takes the suffix, which is what a dotted label means, and is
    deterministic either way -- a scorer must not be a coin flip even where the thing it
    scores is one.
    """
    parts = [part for part in re.split(r"[^a-zA-Z0-9]+", value.lower()) if part]
    for part in reversed(parts):
        if part in _TOKEN_TO_GRANULARITY:
            return _TOKEN_TO_GRANULARITY[part]
    return None


def _metric_uris(viz_args: dict | None) -> set[str]:
    """The metric URIs the chart measures, resolved through its field aliases.

    Reads raw tool-call arguments rather than a parsed CreatedVisualization, so a field may
    be a bare URI string as well as an object.
    """
    query = (viz_args or {}).get("query")
    fields = query.get("fields") if isinstance(query, dict) else None
    if not isinstance(fields, dict):
        return set()
    uris: set[str] = set()
    for alias in (viz_args or {}).get("metrics") or list(fields):
        name = alias.get("field") if isinstance(alias, dict) else alias
        field_def = fields.get(name)
        if isinstance(field_def, dict) and field_def.get("using"):
            uris.add(str(field_def["using"]))
        elif isinstance(field_def, str):
            uris.add(field_def)
    return {u for u in uris if u.startswith(("metric/", "fact/"))}


def _inferred_granularity(viz_args: dict | None) -> str | None:
    """The granularity the detection tool would read off this chart.

    Follows gen-ai's own resolution ORDER -- field ``using``/``title`` tokens first, then a
    relative date filter's ``granularity`` -- so a chart scored here as monthly is the one
    the service analysed monthly. Within a single reference it differs on purpose; see
    ``_granularity_from``.
    """
    query = (viz_args or {}).get("query")
    if not isinstance(query, dict):
        return None

    fields = query.get("fields")
    if isinstance(fields, dict):
        for field_def in fields.values():
            if isinstance(field_def, dict):
                reference = f"{field_def.get('using') or ''} {field_def.get('title') or ''}"
            elif isinstance(field_def, str):
                reference = field_def
            else:
                continue
            granularity = _granularity_from(reference)
            if granularity is not None:
                return granularity

    filter_by = query.get("filter_by")
    if isinstance(filter_by, dict):
        for filter_def in filter_by.values():
            if not isinstance(filter_def, dict) or filter_def.get("type") != "date_filter":
                continue
            granularity = _granularity_from(str(filter_def.get("granularity", "")))
            if granularity is not None:
                return granularity
    return None


def _point_count(execute_result: dict | None) -> int | None:
    data = (execute_result or {}).get("data")
    if not isinstance(data, dict):
        return None
    count = data.get("point_count")
    return count if isinstance(count, int) else None


@dataclass
class AnomalyEvaluation:
    """Scores for a single anomaly-detection run.

    ``triggered``/``executed``/``success``/``turn_completed`` are the shared process checks.
    ``metric_correct`` and ``granularity_correct`` ask whether the detection ran on the
    right series at all; each is True when the fixture did not pin it, and ``asserted``
    records which ones it did.
    """

    triggered: bool
    executed: bool
    success: bool
    turn_completed: bool
    metric_correct: bool
    granularity_correct: bool
    asserted: list[str] = field(default_factory=list)
    disambiguated: bool = False

    @property
    def strict_checks(self) -> dict[str, bool]:
        """Every check strict_pass requires, by name."""
        return {
            "triggered": self.triggered,
            "executed": self.executed,
            "success": self.success,
            "turn_completed": self.turn_completed,
            "metric_correct": self.metric_correct,
            "granularity_correct": self.granularity_correct,
        }

    @property
    def strict_pass(self) -> bool:
        return all(self.strict_checks.values())


@dataclass
class AnomalyRunResult:
    """Outcome of one run (one conversation, up to max_iterations messages)."""

    conversation_id: str
    evaluation: AnomalyEvaluation
    actual_visualization: dict | None
    actual_execute_result: dict | None
    turn_wall_clock_sec: float | None = None
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # This run's own wall time, across all its turns -- mirrors the single-shot
    # path's best_run_latency_s (see core/runner.py's _run_one_item). Distinct from
    # turn_wall_clock_sec above, which is only the final triggering turn.
    run_latency_s: float = 0.0
    # Why the simulated-user loop stopped -- see LoopExit. `triggered=False` alone cannot
    # separate a refusal from a run that hit max_iterations while still on track (matches
    # kda_skill.py/alert_skill.py).
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED


@dataclass
class AgenticAnomalySummary:
    """Aggregated outcome of K runs for one anomaly-detection item."""

    run_results: list[AnomalyRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: AnomalyRunResult


def _evaluate_run(
    viz_args: dict | None,
    execute_result: dict | None,
    expected_output: dict,
    turn_completed: bool,
    disambiguated: bool = False,
) -> AnomalyEvaluation:
    triggered = execute_result is not None or viz_args is not None
    executed = execute_result is not None
    success = executed and execute_result.get("success") is True
    asserted: list[str] = []

    expected_metric = expected_output.get("metric")
    if not expected_metric:
        metric_correct = True
    else:
        asserted.append("metric")
        wanted = {expected_metric} if isinstance(expected_metric, str) else set(expected_metric)
        metric_correct = bool(_metric_uris(viz_args) & wanted)

    expected_granularity = expected_output.get("granularity")
    if not expected_granularity:
        granularity_correct = True
    else:
        asserted.append("granularity")
        granularity_correct = _inferred_granularity(viz_args) == str(expected_granularity).upper()

    return AnomalyEvaluation(
        triggered=triggered,
        executed=executed,
        success=success,
        turn_completed=turn_completed,
        metric_correct=metric_correct,
        granularity_correct=granularity_correct,
        asserted=asserted,
        disambiguated=disambiguated,
    )


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    expected = require_object(item)
    metric, granularity = expected.get("metric"), expected.get("granularity")
    if not metric and not granularity:
        raise ValueError("expected_output states no metric and no granularity, so nothing the agent chose is checked")
    uris = [metric] if metric and isinstance(metric, str) else metric or []
    if not isinstance(uris, list) or not all(
        isinstance(uri, str) and re.match(r"(metric|fact)/\S", uri) for uri in uris
    ):
        raise ValueError(f"metric must be a metric/ or fact/ uri or a list of them, got {metric!r}")
    if granularity and not (isinstance(granularity, str) and granularity.strip()):
        raise ValueError(f"granularity must be a string, got {granularity!r}")
    known = sorted(set(_TOKEN_TO_GRANULARITY.values()))
    if granularity and granularity.upper() not in known:
        raise ValueError(f"granularity must be one of {known}, got {granularity!r}")


def run_agentic_anomaly_detection(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: dict,
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    agent_id: str | None = None,
    user_context: dict | None = None,
) -> AgenticAnomalySummary:
    """Run the anomaly-detection agentic evaluation K times and return a summary.

    A run ends when execute_anomaly_detection returns. Short of that it keeps sending
    simulated replies up to ``max_iterations``, without classifying whether the agent's
    text was a question: missing a genuine one hard-fails the run, while answering a final
    answer costs one harmless extra turn.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    run_results: list[AnomalyRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )

    def _run_once(conv_id: str) -> AnomalyRunResult:
        run_started = time.monotonic()
        viz_args: dict | None = None
        execute_result: dict | None = None
        turn_wall_clock_sec: float | None = None
        turn_completed = False
        disambiguated = False
        current_question = question
        reasoning_steps: list[str] = []
        response_id: str | None = None
        all_tool_call_events: list[ToolCallEvent] = []
        all_reasoning_step_events: list[ReasoningStepEvent] = []
        turn_offset = 0.0  # each turn's call_ts/ts restarts near 0 -- shift by prior turns' wall time
        tool_index_offset = 0
        reasoning_index_offset = 0

        def _accumulate(result: ChatResult) -> None:
            nonlocal turn_offset, tool_index_offset, reasoning_index_offset
            turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
                result,
                turn_offset=turn_offset,
                tool_index_offset=tool_index_offset,
                reasoning_index_offset=reasoning_index_offset,
            )
            all_tool_call_events.extend(result.tool_call_events or [])
            all_reasoning_step_events.extend(result.reasoning_step_events or [])

        run_started = time.monotonic()
        # Defaults to BUDGET_EXHAUSTED: every other exit assigns explicitly, so a loop that
        # simply runs out of range() is labelled correctly with no trailing else.
        exit_reason = LoopExit.BUDGET_EXHAUSTED

        for iteration in range(max_iterations):
            try:
                chat_result = client.send_message(conv_id, current_question)
            except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                _log.warning("Anomaly send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                    viz_args, execute_result = _extract_anomaly_calls(all_tool_call_events)
                turn_completed = False
                exit_reason = chat_failure_exit(exc)
                break
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            _accumulate(chat_result)
            # Over every turn so far, not just this one: the agent may build the chart on
            # one turn and detect on the next, and reading a single turn would drop the
            # series the detection actually ran on.
            viz_args, execute_result = _extract_anomaly_calls(all_tool_call_events)
            response_text = render_answer_text(chat_result)
            turn_completed = chat_result.stream_ended and bool(response_text)
            if execute_result is not None:
                # The turn that ran the detection, not an earlier disambiguation turn.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if not response_text:
                exit_reason = LoopExit.AGENT_SILENT
                break
            if iteration >= max_iterations - 1:
                break
            try:
                current_question = generate_simulated_anomaly_response(response_text, expected_output)
                disambiguated = True
            except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                _log.warning("Simulated anomaly user reply failed for conversation %s: %s", conv_id, exc)
                exit_reason = LoopExit.SIMULATED_USER_FAILED
                break

        return AnomalyRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(viz_args, execute_result, expected_output, turn_completed, disambiguated),
            actual_visualization=viz_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            exit_reason=exit_reason,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=time.monotonic() - run_started,
        )

    try:
        conv_id_0 = initial_conversation_id if initial_conversation_id is not None else client.create_conversation()
        try:
            run_results.append(_run_once(conv_id_0))
        finally:
            if initial_conversation_id is None:  # only delete conversations we created
                client.delete_conversation(conv_id_0)

        for _ in range(1, k):
            conv_id = client.create_conversation()
            try:
                run_results.append(_run_once(conv_id))
            finally:
                client.delete_conversation(conv_id)
    finally:
        client.close()

    pass_at_k = any(r.evaluation.strict_pass for r in run_results)
    pass_power_k = all(r.evaluation.strict_pass for r in run_results)
    best = max(
        run_results,
        key=lambda r: sum(
            [
                r.evaluation.triggered,
                r.evaluation.executed,
                r.evaluation.success,
                r.evaluation.turn_completed,
                r.evaluation.metric_correct,
                r.evaluation.granularity_correct,
            ]
        ),
    )
    return AgenticAnomalySummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class AnomalyDetectionAssertionError(AgenticAssertionError):
    """Raised when an anomaly-detection evaluation fails."""


def _detail(best: AnomalyRunResult) -> dict[str, Any]:
    ev = best.evaluation
    return agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        triggered=ev.triggered,
        executed=ev.executed,
        success=ev.success,
        turn_completed=ev.turn_completed,
        metric_correct=ev.metric_correct,
        granularity_correct=ev.granularity_correct,
        # Which content checks the fixture pinned -- without it a run that verified nothing
        # reads the same as one where everything matched.
        asserted=ev.asserted,
        disambiguated=ev.disambiguated,
        actual_metrics=sorted(_metric_uris(best.actual_visualization)),
        actual_granularity=_inferred_granularity(best.actual_visualization),
        # Reported, never asserted: whether a real series contains anomalies is a property
        # of the data, so a fixture demanding some would fail on the next warehouse refresh.
        anomaly_point_count=_point_count(best.actual_execute_result),
        actual_execute_result=best.actual_execute_result,
        # Why the loop stopped. triggered=False alone cannot tell a refusal from a run
        # that hit max_iterations while still on track -- see LoopExit.
        exit_reason=best.exit_reason.value,
    )


def _failed_checks(run: AnomalyRunResult) -> list[dict]:
    """The checks this run failed, by name. What the agent sent is in the run's detail."""
    return failed_checks_from(run.evaluation.strict_checks)


def evaluate_agentic_anomaly_detection(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: dict,
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    gate: EvalGate = DEFAULT_GATE,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "anomaly_detection",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
) -> AgenticEvalOutcome:
    """Run anomaly-detection evaluation, log to Langfuse, and raise on failure."""
    identity = RunIdentity(
        host,
        token,
        workspace_id,
        dataset_name,
        run_timestamp,
        model_version_override,
        run_metadata_extra,
        reasoning_effort,
    )
    langfuse, window_start, scope = open_item_trace(langfuse, identity, dataset_item_id, suffix_runs=k > 1)
    with item_scope(scope):
        summary = run_agentic_anomaly_detection(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=question,
            expected_output=expected_output,
            k=k,
            max_iterations=max_iterations,
            initial_conversation_id=initial_conversation_id,
            reasoning_effort=reasoning_effort,
            agent_id=agent_id,
            user_context=user_context,
        )

    # Before the Langfuse scores, so an ERROR run gets its marker beside its usual scores.
    run_labels = label_runs(summary.run_results, passed=lambda r: r.evaluation.strict_pass)

    if langfuse is not None and dataset_item_id:
        # Pinned on the calling thread: a deferred poll must not widen its query window.
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(summary.run_results), gate=gate)

            for run_idx, run in enumerate(summary.run_results):
                pt = ctx.trace(run.conversation_id)
                ev = run.evaluation
                strict_checks = {
                    "anomaly_triggered": ev.triggered,
                    "anomaly_executed": ev.executed,
                    "anomaly_success": ev.success,
                    "anomaly_turn_completed": ev.turn_completed,
                }
                # Only the content checks the fixture actually pinned. An unasserted check
                # is True internally so it cannot fail a run, but publishing that as a
                # BOOLEAN 1 would claim the evaluator verified something it never looked at.
                strict_checks.update(
                    {
                        key: value
                        for name, key, value in (
                            ("metric", "anomaly_metric_correct", ev.metric_correct),
                            ("granularity", "anomaly_granularity_correct", ev.granularity_correct),
                        )
                        if name in ev.asserted
                    }
                )
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id) as tid:
                    if (run_error := run_labels.error_label(run_idx)) is not None:
                        log_eval_error_score(ctx, tid, run_error)
                    for score_name, value in strict_checks.items():
                        ctx.score(tid, name=score_name, value=float(value), data_type="BOOLEAN")
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks=strict_checks,
                        # pt.latency covers the whole conversation, which is the item's real
                        # elapsed cost when the agent needed clarification turns to get
                        # there; turn_wall_clock_sec (the goal turn alone) is the fallback.
                        # This is what 7 of the 8 existing kinds do -- kda_skill is the
                        # outlier and documents its own reason. Cost is not gated on
                        # ev.triggered: a run that answered without ever reaching the tool
                        # still spent tokens, and hiding that understates what the item cost.
                        latency_sec=pt.latency if pt else run.turn_wall_clock_sec,
                        cost_usd=pt.total_cost if pt else None,
                    )

        # Before the pass@K raise: a failing item's scores are the ones worth having.
        submit_trace_scoring(
            submit_trace_link,
            identity,
            langfuse=langfuse,
            dataset_item_id=dataset_item_id,
            conversation_ids=[r.conversation_id for r in summary.run_results],
            window_start=window_start,
            window_end=window_end,
            suffix_runs=k > 1,
            write_scores=_write_scores,
            scope=scope,
            # The question this run answered, so a score is readable without resolving the
            # conversation back to its item.
            item_input=question,
        )

    best = summary.best
    ev = best.evaluation
    detail = _detail(best)
    # Same predicate runs_passed is taken over, so an item's failed_runs and its counts
    # cannot disagree about which runs failed.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_detail,
        failed_checks=_failed_checks,
    )
    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        message = (
            f"Anomaly detection assertion failed. {gate_note} strict_pass={ev.strict_pass} "
            f"(triggered={ev.triggered}, executed={ev.executed}, success={ev.success}, "
            f"turn_completed={ev.turn_completed}, metric_correct={ev.metric_correct}, "
            f"granularity_correct={ev.granularity_correct}). "
            f"Analysed {detail['actual_metrics']} at {detail['actual_granularity']}. "
            f"Actual execute result: {best.actual_execute_result}."
        )
        raise_agentic_failure(
            AnomalyDetectionAssertionError,
            message,
            harness_error=run_labels.harness_error_record,
            shadow=run_labels.shadow(gate),
            reasoning_steps=best.reasoning_steps,
            conversation_id=best.conversation_id,
            response_id=best.response_id,
            detail=detail,
            runs_passed=runs_passed,
            runs_effective=len(summary.run_results),
            failed_runs=failed_runs,
            run_latencies_s=[r.run_latency_s for r in summary.run_results],
            best_run_latency_s=best.run_latency_s,
        )

    return agentic_success(
        shadow=run_labels.shadow(gate),
        reasoning_steps=best.reasoning_steps,
        conversation_id=best.conversation_id,
        response_id=best.response_id,
        detail=detail,
        runs_passed=runs_passed,
        runs_effective=len(summary.run_results),
        failed_runs=failed_runs,
        run_latencies_s=[r.run_latency_s for r in summary.run_results],
        best_run_latency_s=best.run_latency_s,
    )
