# (C) 2026 GoodData Corporation
"""Full agentic visualization evaluation loop — multi-turn, K-runs, simulated user.

Ported from gdc-nas tavern-e2e app/vis_agentic.py.
Langfuse logging and VisAssertionError remain in the Tavern shim.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field, replace
from typing import Any

from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import FailedCheck, failed_check_records
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._outcome import (
    CHAT_FAILURE_EXITS,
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
from gooddata_eval.core.chat.failed_attempts import recover_failed_attempts
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient, ChatError
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.evaluators.visualization import (
    EvaluationResult,
    ExpectationOptions,
    _check_visualization_skill_activated,
    _evaluate_against_candidates,
    answer_chart,
    check_context_date_filter,
    check_every_part_is_read,
    evaluation_result_detail,
    expectation_options,
    with_execution,
    with_options,
)
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    CreatedVisualization,
    DatasetItem,
    LoopExit,
    ReasoningStepEvent,
    ToolCallEvent,
    shift_and_index_events,
    timeline_detail,
)
from gooddata_eval.core.scoring import get_dimension_uri_set, get_metric_uri_set, uri_to_display_name

_DEFAULT_K = 2
_DEFAULT_MAX_ITERATIONS = 4


@dataclass
class RunResult:
    """Outcome of one K-run conversation."""

    conversation_id: str
    actual_output: CreatedVisualization | None
    eval_result: EvaluationResult
    # None for an item that expects no chart.
    best_expected: CreatedVisualization | None
    total_turns: int
    total_steps: int
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # Why the simulated-user loop stopped. visualization_created=False alone cannot separate
    # a refusal from a run that hit max_iterations while still on track -- see LoopExit.
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED
    # This run's own wall time, across all its turns -- mirrors the single-shot
    # path's best_run_latency_s (see core/runner.py's _run_one_item).
    run_latency_s: float = 0.0
    # Everything the final turn said, which the answer patterns are matched against.
    answer_text: str = ""


@dataclass
class AgenticRunSummary:
    """Aggregated outcome of all K runs for one dataset item."""

    run_results: list[RunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: RunResult


def generate_simulated_response(agent_message: str, expected_output: CreatedVisualization) -> str:
    """Generate a simulated user reply to an agent clarification question.

    Uses OpenAI gpt-5.2 to produce a realistic reply that guides the agent toward the
    expected visualization without revealing the answer directly. Objects are named in words
    made from their ids (`uri_to_display_name`: `metric/total_returns` -> "total returns"), not
    by their titles, which are not available here, and never as `{type/id}` references: a goal
    of references makes the simulated user volunteer them, handing the agent objects it should
    resolve itself. A date filter names its date dataset the same way, without which the
    simulated user cannot say which date "2024" means.
    Requires the [llm-judge] extra: pip install gooddata-eval[llm-judge]
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "openai is required for multi-turn agentic evaluation. "
            "Install the [llm-judge] extra: pip install 'gooddata-eval[llm-judge]'"
        ) from exc

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise OSError("OPENAI_API_KEY environment variable is required for multi-turn agentic evaluation.")
    client = OpenAI(api_key=api_key)

    metric_uris = sorted(get_metric_uri_set(expected_output))
    dim_uris = sorted(get_dimension_uri_set(expected_output))
    viz_type_str = expected_output.type or "not specified"
    metrics_str = ", ".join(uri_to_display_name(u) for u in metric_uris) or "not specified"
    dimensions_str = ", ".join(uri_to_display_name(u) for u in dim_uris) or "not specified"

    filter_parts: list[str] = []
    for filter_dict in expected_output.query.filter_by.values():
        ft = filter_dict.get("type", "")
        if ft == "date_filter":
            granularity = filter_dict.get("granularity", "")
            from_val = filter_dict.get("from", "")
            to_val = filter_dict.get("to", "")
            dataset = filter_dict.get("using")
            on_dataset = f" on the {uri_to_display_name(dataset)}" if isinstance(dataset, str) and dataset else ""
            filter_parts.append(
                f"date filter{on_dataset}: {granularity} from {from_val} to {to_val}"
                if granularity
                else f"date filter{on_dataset}: {from_val} to {to_val}"
            )
        elif ft == "ranking_filter":
            n = filter_dict.get("top") or filter_dict.get("bottom")
            direction = "top" if "top" in filter_dict else "bottom"
            filter_parts.append(f"{direction} {n}")
        elif ft == "attribute_filter":
            state = filter_dict.get("state", {})
            include = state.get("include")
            exclude = state.get("exclude")
            field_uri = filter_dict.get("using", "")
            field_name = uri_to_display_name(field_uri)
            if include is not None:
                filter_parts.append(f"{field_name} include {include}")
            elif exclude is not None:
                filter_parts.append(f"{field_name} exclude {exclude}")
    filters_str = ", ".join(filter_parts) or "not specified"

    has_date_filter = any(f.get("type") == "date_filter" for f in expected_output.query.filter_by.values())
    has_attribute_filter = any(f.get("type") == "attribute_filter" for f in expected_output.query.filter_by.values())
    no_filter_hints: list[str] = []
    if not has_date_filter:
        no_filter_hints.append(
            "If the agent asks about a time period or date filter, say you want all-time data with no date filter."
        )
    if not has_attribute_filter:
        no_filter_hints.append(
            "If the agent asks about filtering by any attribute (e.g. order status, category, region), "
            "say you do not need any attribute filter — show data for all values."
        )
    no_filter_hint = (" " + " ".join(no_filter_hints)) if no_filter_hints else ""

    response = client.chat.completions.create(
        model="gpt-5.2",
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a user requesting data visualization from an AI agent. "
                    "The agent may ask clarifying questions to better understand your request. "
                    "Respond naturally and helpfully to their questions."
                ),
            },
            {
                "role": "user",
                "content": (
                    f'The agent asked: "{agent_message}"\n\n'
                    f"Your goal is to get a visualization with:\n"
                    f"- Metrics: {metrics_str}\n"
                    f"- Dimensions: {dimensions_str}\n"
                    f"- Filters: {filters_str}\n"
                    f"- Visualization type: {viz_type_str}\n\n"
                    f"Respond naturally to the agent's question. Be helpful and answer what they're asking about.\n"
                    f"If the agent asks specifically about items from your goal (like which metrics or dimensions "
                    f"you want), you should mention them. Keep your response concise and natural, as a real user would."
                    f"{no_filter_hint}\n"
                    f"If the agent offers alternatives, choose the one that matches your goal and repeat it as the "
                    f"agent wrote it."
                ),
            },
        ],
        temperature=0,
    )
    content = response.choices[0].message.content
    return content.strip() if content else ""


def _execute_single_run(
    client: ChatClient,
    conversation_id: str,
    question: str,
    expected_outputs: list[CreatedVisualization],
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    requires_execution: bool = False,
    options: ExpectationOptions | None = None,
    user_context: dict | None = None,
) -> RunResult:
    """Drive one full multi-turn conversation and evaluate the result."""
    options = _effective_options(options, requires_execution)
    one_turn = not options.expects_visualization or options.visualization_optional
    if one_turn:
        max_iterations = min(max_iterations, 1)
    run_started = time.monotonic()
    total_turns = 0
    total_steps = 0
    all_tool_call_events: list[ToolCallEvent] = []
    all_reasoning_step_events: list[ReasoningStepEvent] = []
    reasoning_steps: list[str] = []
    response_id: str | None = None
    turn_offset = 0.0  # each turn's call_ts/ts restarts near 0 -- shift by prior turns' wall time
    reasoning_index_offset = 0  # ditto for ReasoningStepEvent.index, which also restarts per turn
    tool_index_offset = 0  # ditto for ToolCallEvent.index
    # The primary candidate guides the simulated user. An item with no chart never replies.
    simulated_response_guide = expected_outputs[0] if expected_outputs else None

    # Defaults to BUDGET_EXHAUSTED: every other exit assigns explicitly, so a loop that
    # simply runs out of range() is labelled correctly with no trailing else.
    exit_reason = LoopExit.BUDGET_EXHAUSTED

    # The tool calls of attempts that failed and were sent again, for the skill check only, and the
    # time spent reading them back, which is the harness's.
    failed_attempt_skill_calls: list[ToolCallEvent] = []
    harness_read_s = 0.0

    def read_failed_attempts(result: ChatResult) -> None:
        nonlocal harness_read_s
        recovered = recover_failed_attempts(client, conversation_id, result)
        failed_attempt_skill_calls.extend(recovered.routing_calls(result))
        harness_read_s += recovered.read_s

    run_started = time.monotonic()
    try:
        current_result = client.send_message(conversation_id, question)
        read_failed_attempts(current_result)
    except ChatError as exc:
        # The opening request, so there is no partial conversation to evaluate: fall through
        # to the empty-result path with its exit recorded. Raising here would discard every
        # K-run already completed along with any exit_reason.
        print(f"[CHAT] send_message failed for conversation {conversation_id}: {exc}")
        current_result = getattr(exc, "partial_result", None) or ChatResult()
        read_failed_attempts(current_result)
        # The loop that collects events does not run after a failed opening request, so a partial result's
        # chart executions are added here.
        all_tool_call_events.extend(current_result.tool_call_events)
        exit_reason = chat_failure_exit(exc)
    # Counted here, not at the top of the loop: this request is sent unconditionally, so
    # with max_iterations=0 the loop body never runs and total_turns would report 0 turns
    # for a conversation the agent did receive. The loop's own increment is skipped on its
    # first pass to compensate, keeping total_turns == number of send_message calls.
    total_turns += 1

    for iteration in range(max_iterations if exit_reason not in CHAT_FAILURE_EXITS else 0):
        if iteration:
            total_turns += 1
        total_steps += current_result.reasoning_step_count
        turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
            current_result,
            turn_offset=turn_offset,
            tool_index_offset=tool_index_offset,
            reasoning_index_offset=reasoning_index_offset,
        )
        all_tool_call_events.extend(current_result.tool_call_events)
        all_reasoning_step_events.extend(current_result.reasoning_step_events)
        reasoning_steps.extend(current_result.reasoning_steps or [])
        response_id = current_result.response_id or response_id

        # Read through the item's options: a turn whose only chart the backend rejected has none
        # under `rejected_definition_is_no_chart`, so the run goes on to a simulated reply.
        viz_produced = answer_chart(current_result, options) is not None
        if viz_produced:
            exit_reason = LoopExit.SUCCESS
            break
        # render_answer_text (QA-29230) is the broader emptiness test: a turn carrying
        # search results but no plain text is not silent. Keeping it means AGENT_SILENT
        # labels only genuinely empty turns.
        response_text = render_answer_text(current_result)
        if not response_text:
            exit_reason = LoopExit.AGENT_SILENT
            break
        if one_turn:
            # Answering without a chart is an outcome this item accepts.
            exit_reason = LoopExit.SUCCESS
            break
        if iteration >= max_iterations - 1 or simulated_response_guide is None:
            break

        try:
            follow_up = generate_simulated_response(response_text, simulated_response_guide)
        except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
            print(f"[SIM-USER] Simulated reply failed for conversation {conversation_id}: {exc}")
            exit_reason = LoopExit.SIMULATED_USER_FAILED
            break
        try:
            current_result = client.send_message(conversation_id, follow_up)
            read_failed_attempts(current_result)
        except ChatError as exc:
            # Unlike the opening request there IS a conversation to evaluate here, so the
            # last good result stands and whatever the agent had produced is still scored.
            print(f"[CHAT] send_message failed for conversation {conversation_id}: {exc}")
            partial = getattr(exc, "partial_result", None)
            if partial is not None:
                current_result = partial
                read_failed_attempts(partial)
                # The loop adds a turn's events at its next pass, which a break skips. The
                # partial result is scored, so its chart executions count too.
                all_tool_call_events.extend(partial.tool_call_events)
            exit_reason = chat_failure_exit(exc)
            break

    skill_activated = _check_visualization_skill_activated([*failed_attempt_skill_calls, *all_tool_call_events])
    actual_output: CreatedVisualization | None = answer_chart(current_result, options)

    eval_result, best_expected = _evaluate_against_candidates(
        expected_outputs,
        actual_output,
        skill_activated,
        user_context=user_context,
        context_date_filter=options.date_filter_from_context,
    )
    eval_result = with_execution(
        eval_result, all_tool_call_events, current_result.text_response, options.requires_execution
    )
    answer_text = render_answer_text(current_result)
    eval_result = with_options(
        eval_result,
        options,
        actual_output,
        all_tool_call_events,
        answer_text,
        interrupted=exit_reason in CHAT_FAILURE_EXITS,
    )

    return RunResult(
        conversation_id=conversation_id,
        actual_output=actual_output,
        eval_result=eval_result,
        best_expected=best_expected,
        total_turns=total_turns,
        total_steps=total_steps,
        reasoning_steps=reasoning_steps,
        response_id=response_id,
        tool_call_events=all_tool_call_events,
        reasoning_step_events=all_reasoning_step_events,
        exit_reason=exit_reason,
        run_latency_s=time.monotonic() - run_started - harness_read_s,
        answer_text=answer_text,
    )


def _effective_options(options: ExpectationOptions | None, requires_execution: bool) -> ExpectationOptions:
    """``options`` with the separate ``requires_execution`` argument folded in."""
    options = options or ExpectationOptions()
    return replace(options, requires_execution=True) if requires_execution else options


def _parse_visualization_expected(expected_output: Any) -> list[CreatedVisualization]:
    """Parse expected_output into a list of CreatedVisualization candidates.

    Accepts:
      {"expected_outputs": [{"visualization": {...}}, ...]}  <- agentic fixture format
      {"visualization": {...}} or {"visualization": [{...}]}  <- single/multi candidate
      [{"visualization": {...}}, ...]                          <- bare list
    """
    if isinstance(expected_output, dict) and expected_output.get("expects_visualization") is False:
        return []
    if isinstance(expected_output, dict):
        raw_list = expected_output.get("expected_outputs")
        if raw_list is not None:
            return [
                CreatedVisualization.model_validate(v.get("visualization", v) if isinstance(v, dict) else v)
                for v in raw_list
            ]
        raw_viz = expected_output.get("visualization")
        if raw_viz is not None:
            if isinstance(raw_viz, list):
                return [CreatedVisualization.model_validate(v) for v in raw_viz]
            return [CreatedVisualization.model_validate(raw_viz)]
    if isinstance(expected_output, list):
        return [
            CreatedVisualization.model_validate(v.get("visualization", v) if isinstance(v, dict) else v)
            for v in expected_output
        ]
    raise ValueError(
        f"Cannot parse agentic_visualization expected_output: {type(expected_output).__name__}. "
        'Expected {"expected_outputs": [...]} or {"visualization": {...}}.'
    )


def _check_candidates(
    candidates: list[CreatedVisualization], options: ExpectationOptions, user_context: object
) -> None:
    """Refuse candidates that contradict the options, and a context date filter the context does not have."""
    if options.expects_visualization != bool(candidates):
        raise ValueError(
            "expected_outputs must list the candidate charts unless options.expects_visualization is false, "
            f"got {len(candidates)} candidate(s) with expects_visualization={options.expects_visualization}"
        )
    check_context_date_filter(options, user_context)


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    options = expectation_options(item.expected_output)
    check_every_part_is_read(item.expected_output)
    _check_candidates(_parse_visualization_expected(item.expected_output), options, item.user_context)


def run_agentic_visualization(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_outputs: list[CreatedVisualization],
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    agent_id: str | None = None,
    user_context: dict | None = None,
    requires_execution: bool = False,
    options: ExpectationOptions | None = None,
) -> AgenticRunSummary:
    """Run K independent conversations and return evaluation results.

    If initial_conversation_id is provided, Run 0 reuses that conversation
    (e.g. one created by a Tavern YAML POST). Subsequent runs always create
    fresh conversations. Caller-supplied conversations are not deleted; all
    conversations created by this function are deleted on completion.

    ``requires_execution`` fails a run whose agent built the chart but never ran it.

    Raises:
        ValueError: ``expected_outputs`` and ``options.expects_visualization`` disagree. An
            empty candidate list is only right for an item that expects no chart, and the
            scorer would otherwise read the default ``expects_visualization`` and fail it.
            Also raised, before any request, for ``date_filter_from_context`` on an item whose
            ``user_context`` has no dashboard date filter (``check_context_date_filter``).
    """
    _check_candidates(expected_outputs, options or ExpectationOptions(), user_context)
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )
    run_results: list[RunResult] = []

    try:
        conv_id_0 = initial_conversation_id if initial_conversation_id is not None else client.create_conversation()
        try:
            run_results.append(
                _execute_single_run(
                    client,
                    conv_id_0,
                    question,
                    expected_outputs,
                    max_iterations,
                    requires_execution,
                    options,
                    user_context=user_context,
                )
            )
        finally:
            if initial_conversation_id is None:
                client.delete_conversation(conv_id_0)

        for _ in range(1, k):
            conv_id = client.create_conversation()
            try:
                run_results.append(
                    _execute_single_run(
                        client,
                        conv_id,
                        question,
                        expected_outputs,
                        max_iterations,
                        requires_execution,
                        options,
                        user_context=user_context,
                    )
                )
            finally:
                client.delete_conversation(conv_id)
    finally:
        client.close()

    pass_at_k = any(r.eval_result.strict_pass for r in run_results)
    pass_power_k = all(r.eval_result.strict_pass for r in run_results)
    best = max(run_results, key=lambda r: (r.eval_result.strict_pass, r.eval_result.strict_checks_passed_count))

    return AgenticRunSummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class VisualizationAssertionError(AgenticAssertionError):
    """Raised when a visualization evaluation fails."""


def _run_detail(run: RunResult) -> dict:
    """The diagnostic fields for ONE run, shared by the best run and every failing one.

    Extracted so a failing run is described by exactly the same keys as the winning run --
    for this kind that means the full per-check breakdown, including the expected/actual
    filter pairs, which is what tells a wrong filter apart from a wrong metric.
    """
    return {
        **evaluation_result_detail(run.eval_result),
        # Why the loop stopped -- see LoopExit. total_turns is already the turn count for
        # this run, so it doubles as turns_used.
        "exit_reason": run.exit_reason.value,
        "turns_used": int(run.total_turns),
        **timeline_detail(run.tool_call_events, run.reasoning_step_events),
    }


def _failed_checks(run: RunResult) -> list[dict]:
    """The checks this run failed, by their ``detail`` names, with expected/actual where known.

    Follows ``EvaluationResult.strict_pass`` term by term, so the list is empty exactly when
    the run passed.
    """
    ev = run.eval_result
    checks: list[FailedCheck] = []
    if ev.scored_without_chart:
        if ev.visualization_created:
            actual_type = run.actual_output.type if run.actual_output else None
            checks.append(FailedCheck("no_chart", expected="no chart", actual=actual_type))
        if ev.answer_correct is False:
            checks.append(FailedCheck("answer_correct", actual=ev.answer_problems))
        return failed_check_records(checks)
    if not ev.visualization_created:
        # Every chart check reads False without a chart; listing them would name content
        # failures for work the agent never did. The answer checks still read the text.
        checks.append(FailedCheck("visualization_created", expected=True, actual=False))
        if ev.answer_correct is False:
            checks.append(FailedCheck("answer_correct", actual=ev.answer_problems))
        if ev.format_correct is False:
            checks.append(FailedCheck("format_correct", actual=ev.format_problems))
        return failed_check_records(checks)
    if not ev.cross_ref_valid:
        checks.append(FailedCheck("cross_ref_valid", actual=ev.cross_ref_errors))
    if not ev.metrics_correct:
        if ev.expected_metric_uris == ev.actual_metric_uris and ev.metric_layout_problems:
            # The metric set matched; the order or axis did not, and only these say which.
            checks.append(FailedCheck("metrics_correct", part="layout", actual=ev.metric_layout_problems))
        else:
            checks.append(
                FailedCheck(
                    "metrics_correct", expected=sorted(ev.expected_metric_uris), actual=sorted(ev.actual_metric_uris)
                )
            )
    if not ev.dimensions_correct:
        checks.append(
            FailedCheck("dimensions_correct", expected=sorted(ev.expected_dim_uris), actual=sorted(ev.actual_dim_uris))
        )
    if not ev.filters_correct:
        differing = [
            FailedCheck(
                "filters_correct",
                part=category,
                expected=ev.expected_filters.get(category, []),
                actual=ev.actual_filters.get(category, []),
            )
            for category in sorted(set(ev.expected_filters) | set(ev.actual_filters))
            if ev.expected_filters.get(category, []) != ev.actual_filters.get(category, [])
        ]
        checks.extend(differing or [FailedCheck("filters_correct")])
    if not ev.sorts_correct:
        checks.append(FailedCheck("sorts_correct", expected=ev.expected_sorts, actual=ev.actual_sorts))
    if not ev.viz_type_hard:
        checks.append(
            FailedCheck(
                "viz_type_hard",
                expected=run.best_expected.type if run.best_expected else None,
                actual=run.actual_output.type if run.actual_output else None,
            )
        )
    if ev.requires_execution and not ev.executed:
        checks.append(FailedCheck("executed", expected=True, actual=False))
    if ev.buckets_correct is False:
        checks.append(FailedCheck("buckets_correct", expected=ev.expected_buckets, actual=ev.actual_buckets))
    if ev.answer_correct is False:
        checks.append(FailedCheck("answer_correct", actual=ev.answer_problems))
    if ev.format_correct is False:
        checks.append(FailedCheck("format_correct", actual=ev.format_problems))
    if ev.part_present is False:
        checks.append(FailedCheck("part_present", expected=True, actual=False))
    return failed_check_records(checks)


def _strict_checks(ev: EvaluationResult) -> dict[str, bool]:
    """The scores one run is gated on, by their Langfuse names.

    An item that expects no chart is scored on that and on its answer only: the chart checks
    would all read False and say nothing about it.
    """
    if ev.scored_without_chart:
        checks = {"assertion-vis-no-chart": not ev.visualization_created}
    else:
        checks = {
            "assertion-cross-ref-valid": ev.cross_ref_valid,
            "assertion-vis-metric": ev.metrics_correct,
            "assertion-vis-dimensions": ev.dimensions_correct,
            "assertion-vis-filters": ev.filters_correct,
            "assertion-vis-type": ev.viz_type_hard,
        }
        if ev.requires_execution:
            checks["assertion-vis-executed"] = ev.executed
        # Only when the expectation sorts: an item without a sort accepts any order, so the check
        # would always read True and only dilute the quality score.
        if ev.expected_sorts:
            checks["assertion-vis-sort"] = ev.sorts_correct
        if ev.buckets_correct is not None:
            checks["assertion-vis-buckets"] = ev.buckets_correct
        if ev.format_correct is not None:
            checks["assertion-vis-format"] = ev.format_correct
        if ev.part_present is not None:
            checks["assertion-vis-part-present"] = ev.part_present
    if ev.answer_correct is not None:
        checks["assertion-vis-answer"] = ev.answer_correct
    return checks


def _options_lines(ev: EvaluationResult, answer_text: str) -> str:
    """The item-level verdicts for the failure summary; only the ones the item asks for."""
    lines = ""
    if ev.scored_without_chart:
        lines += f"  No Chart              : {not ev.visualization_created}\n"
    if ev.answer_correct is not None:
        lines += f"  Answer Correct        : {ev.answer_correct}\n"
        lines += "".join(f"    {problem}\n" for problem in ev.answer_problems)
        if ev.answer_problems:
            lines += f"    answer   : {answer_text[:500]!r}\n"
    if ev.format_correct is not None:
        lines += f"  Format Correct        : {ev.format_correct}\n"
        lines += "".join(f"    {problem}\n" for problem in ev.format_problems)
    if ev.part_present is not None:
        lines += f"  Part Present          : {ev.part_present}\n"
    return lines


def _buckets_line(ev: EvaluationResult) -> str:
    """The bucket-by-bucket verdict for the failure summary, or "" when the item does not ask for it."""
    lines = "".join(f"    {problem}\n" for problem in ev.metric_layout_problems)
    if ev.buckets_correct is None:
        return lines
    lines += f"  Buckets Correct       : {ev.buckets_correct}\n"
    if not ev.buckets_correct:
        lines += f"    expected : {ev.expected_buckets}\n    actual   : {ev.actual_buckets}\n"
    return lines


def _filter_diff(category: str, ev: EvaluationResult) -> str:
    """Expected-vs-actual lines for one filter category, or "" when they matched.

    Filters compare by exact equality on their canonical form, so "False" alone leaves
    the reader guessing which part differed — the period, the granularity or the dataset.
    """
    expected, actual = ev.expected_filters.get(category, []), ev.actual_filters.get(category, [])
    if expected == actual:
        return ""
    return f"      expected : {expected or 'none'}\n      actual   : {actual or 'none'}\n"


def evaluate_agentic_visualization(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_outputs: list[CreatedVisualization],
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "visualization",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    record_output_path: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
    requires_execution: bool = False,
    options: ExpectationOptions | None = None,
    gate: EvalGate = DEFAULT_GATE,
) -> AgenticEvalOutcome:
    """Run visualization evaluation, log to Langfuse, and raise VisualizationAssertionError on failure.

    Returns the best run's outcome (reasoning_steps, conversation_id, response_id) as an
    AgenticEvalOutcome on success; on failure the same three values are attached to the
    raised exception as ``.reasoning_steps``/``.conversation_id``/``.response_id``.
    """
    import json as _json  # noqa: PLC0415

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
    langfuse, window_start, scope = open_item_trace(langfuse, identity, dataset_item_id, suffix_runs=True)
    with item_scope(scope):
        summary = run_agentic_visualization(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=question,
            expected_outputs=expected_outputs,
            k=k,
            max_iterations=max_iterations,
            initial_conversation_id=initial_conversation_id,
            reasoning_effort=reasoning_effort,
            agent_id=agent_id,
            user_context=user_context,
            requires_execution=requires_execution,
            options=options,
        )

    # Before the Langfuse scores, so an ERROR run gets its marker beside its usual scores.
    run_labels = label_runs(summary.run_results, passed=lambda r: r.eval_result.strict_pass)

    if langfuse is not None and dataset_item_id:
        # Pinned on the calling thread: a deferred poll must not widen its query window.
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(summary.run_results), gate=gate)

            K = len(summary.run_results)
            for run_idx, run in enumerate(summary.run_results):
                pt = ctx.trace(run.conversation_id)
                ev = run.eval_result
                strict_checks = _strict_checks(ev)
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id, output=strict_checks) as tid:
                    if (run_error := run_labels.error_label(run_idx)) is not None:
                        log_eval_error_score(ctx, tid, run_error)
                    for score_name, value in strict_checks.items():
                        # Scored below on every item, gating or not.
                        if score_name != "assertion-vis-executed":
                            ctx.score(tid, name=score_name, value=value, data_type="BOOLEAN")
                    ctx.score(tid, name="skill_selection", value=ev.skill_activated, data_type="BOOLEAN")
                    # Scored on every item, gating or not, so the run rate is visible per model.
                    ctx.score(tid, name="assertion-vis-executed", value=ev.executed, data_type="BOOLEAN")
                    if ev.stated_value_matches is not None:
                        ctx.score(tid, name="stated-value-matches", value=ev.stated_value_matches, data_type="BOOLEAN")
                    # Superseded by log_gate_scores' K-stable names, kept until the readers
                    # migrate: gdc-nas combo_report.py matches on the literal "pass_at_2".
                    ctx.score(tid, name=f"pass_at_{K}", value=summary.pass_at_k, data_type="BOOLEAN")
                    ctx.score(tid, name=f"pass_power_{K}", value=summary.pass_power_k, data_type="BOOLEAN")
                    ctx.score(tid, name="turns", value=run.total_turns, data_type="NUMERIC")
                    ctx.score(tid, name="steps", value=run.total_steps, data_type="NUMERIC")
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks=strict_checks,
                        latency_sec=pt.latency if pt else None,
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
            # Unlike the other runners, this one suffixes every run, K=1 included.
            suffix_runs=True,
            write_scores=_write_scores,
            scope=scope,
            item_input=question,
        )

    if record_output_path and summary.best.actual_output is not None:
        import json as _j  # noqa: PLC0415

        with open(record_output_path) as _f:
            _fixture = _j.load(_f)
        _fixture["actual_output"] = {"visualization": summary.best.actual_output.model_dump(exclude_none=True)}
        with open(record_output_path, "w") as _f:
            _j.dump(_fixture, _f, indent=2)

    runs_passed = sum(1 for r in summary.run_results if r.eval_result.strict_pass)
    runs_effective = len(summary.run_results)
    run_latencies_s = [r.run_latency_s for r in summary.run_results]

    best = summary.best
    ev = best.eval_result
    detail = agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        **evaluation_result_detail(ev),
        # Why the loop stopped -- see LoopExit. total_turns is already the turn count for
        # this run, so it doubles as turns_used.
        exit_reason=best.exit_reason.value,
        turns_used=int(best.total_turns),
        max_iterations=max_iterations,
    )
    # Same predicate runs_passed is taken over, so an item's failed_runs and its counts
    # cannot disagree about which runs failed. Every failing run keeps its own
    # expected/actual check breakdown -- for this kind that is the whole diagnosis, and
    # until now only the winning run's survived.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_run_detail,
        failed_checks=_failed_checks,
    )

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        n = len(expected_outputs)
        candidate_note = f" (closest of {n} candidates)" if n > 1 else ""
        cross_ref_detail = (" → " + "; ".join(ev.cross_ref_errors)) if ev.cross_ref_errors else ""
        expected_dump = (
            best.best_expected.model_dump(exclude_none=True)
            if best.best_expected is not None
            else {"expects_visualization": False}
        )
        actual_dump = best.actual_output.model_dump(exclude_none=True) if best.actual_output else None
        raise_agentic_failure(
            VisualizationAssertionError,
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Agentic Visualization Assertion Failed! (Critical Mode)\n"
            f"{gate_note}\n"
            "------------------------------------------\n"
            f"Question:\n{question}\n"
            "------------------------------------------\n"
            f"Expected Output{candidate_note}:\n{_json.dumps(expected_dump, indent=2)}\n"
            "------------------------------------------\n"
            f"Actual Output:\n{_json.dumps(actual_dump, indent=2)}\n"
            "------------------------------------------\n"
            "Strict Check Summary:\n"
            f"  Visualization Created : {ev.visualization_created}\n"
            f"  Cross-Ref Valid       : {ev.cross_ref_valid}{cross_ref_detail}\n"
            f"  Metrics Correct       : {ev.metrics_correct}\n"
            f"    expected : {sorted(ev.expected_metric_uris)}\n"
            f"    actual   : {sorted(ev.actual_metric_uris)}\n"
            f"  Dimensions Correct    : {ev.dimensions_correct}\n"
            f"    expected : {sorted(ev.expected_dim_uris)}\n"
            f"    actual   : {sorted(ev.actual_dim_uris)}\n"
            f"  Filters Correct       : {ev.filters_correct}\n"
            f"    date      : {ev.filter_date_score}"
            f"{' (matches the dashboard date filter in user_context)' if ev.filter_date_inherited else ''}\n"
            f"{_filter_diff('date', ev)}"
            f"    ranking   : {ev.filter_ranking_score}\n"
            f"{_filter_diff('ranking', ev)}"
            f"    attribute : {ev.filter_attribute_score}\n"
            f"{_filter_diff('attribute', ev)}"
            f"  Viz Type Hard         : {ev.viz_type_hard}\n"
            f"{_buckets_line(ev)}"
            f"  Executed              : {ev.executed}{' (required)' if ev.requires_execution else ''}\n"
            f"{_options_lines(ev, best.answer_text)}"
            f"  Stated Value Matches  : {ev.stated_value_matches} (reported only)\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n",
            harness_error=run_labels.harness_error_record,
            shadow=run_labels.shadow(gate),
            reasoning_steps=best.reasoning_steps,
            conversation_id=best.conversation_id,
            response_id=best.response_id,
            detail=detail,
            runs_passed=runs_passed,
            runs_effective=runs_effective,
            failed_runs=failed_runs,
            run_latencies_s=run_latencies_s,
            best_run_latency_s=best.run_latency_s,
        )
    return agentic_success(
        shadow=run_labels.shadow(gate),
        reasoning_steps=best.reasoning_steps,
        conversation_id=best.conversation_id,
        response_id=best.response_id,
        detail=detail,
        runs_passed=runs_passed,
        runs_effective=runs_effective,
        failed_runs=failed_runs,
        run_latencies_s=run_latencies_s,
        best_run_latency_s=best.run_latency_s,
    )
