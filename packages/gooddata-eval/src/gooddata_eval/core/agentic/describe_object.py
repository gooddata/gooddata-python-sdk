# (C) 2026 GoodData Corporation. All rights reserved.
"""Describe or explain an analytics object in the chat, as a user asks on the Analyze page.

One question, no `userContext`: the agent has to find the object in the workspace itself.
Each of the K runs opens its own conversation; the gate decides the item.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from gooddata_eval.core._expectation import refuse_blank_criteria, require_object
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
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
    attach_labels,
    chat_failure_exit,
    failure_message_head,
    label_runs,
    mark_unscored_run,
    raise_agentic_failure,
)
from gooddata_eval.core.agentic._trace_linker import (
    RunIdentity,
    RunTraceContext,
    SubmitTraceLink,
    conversations_to_link,
    open_trace_window,
    run_trace_link_inline,
    submit_trace_scoring,
    utc_now,
)
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient, ChatError
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.evaluators._rubric import needs_judge
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.evaluators.describe_object import (
    LOOKUP_TOOLS,
    evaluate_answer,
    make_judges,
    validate_expected,
)
from gooddata_eval.core.models import AgenticAssertionError, AgenticEvalOutcome, ChatResult, DatasetItem, LoopExit
from gooddata_eval.core.timing import PhaseTimings, run_latency_s


@dataclass
class DescribeRun:
    conversation_id: str
    result: ChatResult | None = None
    error: str | None = None
    evaluation: ItemEvaluation | None = None
    agent_s: float = 0.0
    judge_s: float = 0.0
    tool_names: list[str] = field(default_factory=list)
    exit_reason: LoopExit | None = None  # set when a chat call raised
    partial: ChatResult | None = None  # what a failed answer streamed before it broke: reported, never graded

    # Read by `build_failed_runs`; empty when the chat failed before an answer.
    @property
    def response_id(self) -> str | None:
        streamed = self.result or self.partial
        return streamed.response_id if streamed else None

    @property
    def reasoning_steps(self) -> list[str]:
        streamed = self.result or self.partial
        return list(streamed.reasoning_steps) if streamed else []

    @property
    def tool_call_events(self) -> list[Any]:
        streamed = self.result or self.partial
        return list(streamed.tool_call_events) if streamed else []

    @property
    def passed(self) -> bool:
        """Answered, and every check passed."""
        return self.error is None and self.evaluation is not None and self.evaluation.passed

    @property
    def judge_error(self) -> str | None:
        """Why the judge left the run without a verdict, when the lookup check had not already failed it."""
        ev = self.evaluation
        if self.error is not None or ev is None or ev.passed or not ev.error or ev.error == "empty answer":
            return None
        return None if ev.detail.get("workspace_lookup") is False else ev.error


def lookup_returned(result: Any) -> bool:
    """Whether a lookup tool's result holds anything: not empty, not an error and not `success: false`."""
    if not result:
        return False
    try:
        body = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return True  # plain text: the tool answered
    if isinstance(body, dict):
        return body.get("success") is not False and not body.get("error")
    return bool(body)


def _run_once(client: ChatClient, question: str, expected: dict[str, Any], judge_model: str | None) -> DescribeRun:
    try:
        conversation_id = client.create_conversation()
    except (ChatError, httpx.HTTPError, ValueError) as exc:  # a lost conversation must not discard completed runs
        return DescribeRun("", error=f"conversation creation failed: {exc}", exit_reason=chat_failure_exit(exc))
    run = DescribeRun(conversation_id)
    started = time.monotonic()
    try:
        run.result = client.send_message(conversation_id, question)
    except (ChatError, httpx.HTTPError) as exc:  # a failed request ends this run, not the item
        run.error = f"chat failed: {exc}"
        run.partial = exc.partial_result if isinstance(exc, ChatError) else None
        run.exit_reason = chat_failure_exit(exc)
    finally:
        run.agent_s = time.monotonic() - started
        client.delete_conversation(conversation_id)
    if run.result is not None:
        # a lookup counts only when it returned something: a failed search reads no workspace
        run.tool_names = [
            e.function_name
            for e in run.result.tool_call_events
            if e.function_name not in LOOKUP_TOOLS or lookup_returned(e.result)
        ]
        positive, violation = make_judges(judge_model, needed=needs_judge(expected))
        judged = time.monotonic()
        run.evaluation = evaluate_answer(
            question=question,
            answer=render_answer_text(run.result),
            tool_names=run.tool_names,
            expected=expected,
            positive_judge=positive,
            violation_judge=violation,
        )
        run.judge_s = time.monotonic() - judged
    return run


def _run_detail(run: DescribeRun) -> dict[str, Any]:
    detail: dict[str, Any] = dict(run.evaluation.detail) if run.evaluation else {}
    detail["tools"] = run.tool_names
    if run.error:
        detail["chat_error"] = run.error
    streamed = run.result or run.partial
    if streamed is None:
        return detail
    return agentic_detail(streamed.tool_call_events, streamed.reasoning_step_events, **detail)


class DescribeObjectAssertionError(AgenticAssertionError):
    """Raised when an agentic describe-object evaluation fails."""


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    expected = require_object(item)
    validate_expected(expected)
    refuse_blank_criteria(expected)


def evaluate_agentic_describe_object(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: dict[str, Any],
    k: int = 1,
    gate: EvalGate = DEFAULT_GATE,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "describe_objects",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    judge_model: str | None = None,
) -> AgenticEvalOutcome:
    """Ask the question K times in new conversations, grade each answer, log to Langfuse.

    Args:
        question: The message sent to the agent; the judge reads it as INPUT.
        expected_output: `search` (false when the agent should ask back), `must_include`,
            `must_not_include`, `rubric`; an unknown key is rejected.
        k: Runs of the item; the gate decides from them.
        host: The org's URL.
        token: The org's API token.
        workspace_id: The workspace the agent (and any stored execution) runs in.
        agent_id: The agent to chat with; None is the default agent.
        gate: How the K runs decide the item.
        judge_model: The judge's model; None is the default.
        reasoning_effort: Sent on every chat message; None is the server's default.
        langfuse: The Langfuse client the runs are logged to. None resolves one from the ambient
            `LANGFUSE_*` credentials; the runs are logged when one is found and `dataset_item_id` is set.
        dataset_item_id: The Langfuse item the runs belong to.
        dataset_name: The Langfuse dataset of the item.
        run_timestamp: Names the experiment run.
        model_version_override: Stamped on the runs instead of the active model.
        run_metadata_extra: Extra metadata of the experiment run.
        submit_trace_link: Links each run's gen-ai trace (in the background, or inline).

    Returns:
        The outcome of the best run, when the gate passes.

    Raises:
        ValueError: `k` is below 1, or `expected_output` has an unknown key or a wrong type.
        DescribeObjectAssertionError: The gate failed on the graded runs.
        JudgeResponseError: Every run's verdict was left to a judge that gave none.
    """
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    validate_expected(expected_output)
    langfuse, window_start = open_trace_window(langfuse)
    client = ChatClient(
        host=host, token=token, workspace_id=workspace_id, reasoning_effort=reasoning_effort, agent_id=agent_id
    )
    try:
        runs = [_run_once(client, question, expected_output, judge_model) for _ in range(k)]
    finally:
        client.close()

    scored = [r for r in runs if r.error is None and r.judge_error is None]
    pass_at_k = any(r.passed for r in scored)
    pass_power_k = bool(runs) and all(r.passed for r in runs)
    run_labels = label_runs(runs, passed=lambda r: r.passed)

    if langfuse is not None and dataset_item_id:
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(runs), gate=gate)
            for run_idx, run in enumerate(runs):
                if run.error is not None or run.judge_error is not None:
                    mark_unscored_run(ctx, run_idx, run.conversation_id, run_labels.error_label(run_idx))
                    continue
                pt = ctx.trace(run.conversation_id)
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id) as tid:
                    ctx.score(tid, name="describe_pass", value=float(run.passed), data_type="BOOLEAN")
                    ctx.quality(
                        tid,
                        strict_checks={"describe_pass": run.passed},
                        latency_sec=pt.latency if pt else None,
                        cost_usd=pt.total_cost if pt else None,
                    )
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k)

        submit_trace_scoring(
            submit_trace_link,
            RunIdentity(
                host,
                token,
                workspace_id,
                dataset_name,
                run_timestamp,
                model_version_override,
                run_metadata_extra,
                reasoning_effort,
            ),
            langfuse=langfuse,
            dataset_item_id=dataset_item_id,
            conversation_ids=conversations_to_link(
                [r.conversation_id for r in scored],
                [r.conversation_id for r in runs if r not in scored and r.conversation_id],
            ),
            window_start=window_start,
            window_end=window_end,
            suffix_runs=len(runs) > 1,
            write_scores=_write_scores,
            item_input=question,
        )

    best = max(runs, key=lambda r: (r.passed, r.evaluation.rank_key if r.evaluation else (-2, 0.0)))
    timings = PhaseTimings()
    for run in runs:
        timings = timings + PhaseTimings(agent_s=run.agent_s, judge_s=run.judge_s)
    runs_passed = sum(1 for r in runs if r.passed)
    failed_runs = build_failed_runs(runs, labels=run_labels, detail=_run_detail)
    reasoning = list(best.result.reasoning_steps or []) if best.result else []
    response_id = best.result.response_id if best.result else None
    run_latencies_s = [r.agent_s + r.judge_s for r in runs]
    best_latency = run_latency_s(PhaseTimings(agent_s=best.agent_s, judge_s=best.judge_s))
    detail = _run_detail(best)
    unscored = [r.judge_error for r in runs if r.judge_error is not None]
    if unscored:
        detail["unscored_runs"] = len(unscored)
        detail["judge_errors"] = unscored

    if unscored and len(unscored) == len(runs):
        # Every run's verdict was left to a judge that gave none: a harness error, not K failures.
        error = JudgeResponseError(
            f"judge returned no readable verdict for any of the {len(unscored)} graded run(s): " + " | ".join(unscored)
        )
        error.reasoning_steps = reasoning
        error.conversation_id = best.conversation_id
        error.response_id = response_id
        error.detail = detail
        error.runs_passed = runs_passed
        error.runs_effective = len(runs)
        error.failed_runs = failed_runs
        error.run_latencies_s = run_latencies_s
        error.best_run_latency_s = best_latency
        error.timings = timings
        attach_labels(error, run_labels, gate)
        raise error

    if not gate_passed(gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k):
        reason = best.error or (best.evaluation.error if best.evaluation and best.evaluation.error else None)
        head = failure_message_head(gate, run_labels, runs_passed, failed_runs, len(unscored))
        raise_agentic_failure(
            DescribeObjectAssertionError,
            f"Describe object failed for {question!r}. {head} {reason or 'criteria not satisfied'}",
            harness_error=run_labels.harness_error_record,
            shadow=run_labels.shadow(gate),
            reasoning_steps=reasoning,
            conversation_id=best.conversation_id,
            response_id=response_id,
            detail=detail,
            runs_passed=runs_passed,
            runs_effective=len(runs),
            failed_runs=failed_runs,
            run_latencies_s=run_latencies_s,
            best_run_latency_s=best_latency,
            timings=timings,
        )
    return agentic_success(
        shadow=run_labels.shadow(gate),
        reasoning_steps=reasoning,
        conversation_id=best.conversation_id,
        response_id=response_id,
        detail=detail,
        runs_passed=runs_passed,
        runs_effective=len(runs),
        failed_runs=failed_runs,
        run_latencies_s=run_latencies_s,
        best_run_latency_s=best_latency,
        timings=timings,
    )
