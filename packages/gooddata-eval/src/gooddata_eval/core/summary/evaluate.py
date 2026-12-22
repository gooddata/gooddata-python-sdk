# (C) 2026 GoodData Corporation
"""Entry point for evaluating one dashboard_summary item K times, for the Tavern shim.

The CLI evaluates summary items through the single-shot runner; CI goes through
``evaluate_dashboard_summary``, which owns the K-run loop, the gate and the Langfuse
experiment item the same way the ``evaluate_agentic_*`` entry points do. The nightly report
decides the item from its ``gate_passed``; it has to group the runs by ``dashboard_summary_pass``,
and the ``dashboard_summary_*_correct`` checks are published for triage only.

The summary endpoint returns no conversation id, so there is no gen-ai trace to link:
every score is written to gd-eval's own experiment span.

A summary gen-ai reports as empty (``EMPTY_ANSWER``) is a failed run, graded like a wrong
summary: it is the answer a user would get. It carries the check ``dashboard_summary_answered``
false, so its ``quality_score`` is 0; an answered run does not publish that check, so its quality
stays the share of its own checks and criteria that hold. A gateway 504 (the first-byte limit)
and ``VISUALIZATIONS_FAILED`` (every chart failed to execute) are errored runs like any other
5xx: they come from the data source or the gateway, and gen-ai asks the caller to try again.

A run whose request still fails transiently after the client's retries (5xx, 429, a
connection failure or a read timeout) is recorded as an errored run and left ungraded,
a used-up AI quota (429 ``LIMIT_EXCEEDED``, not retried) included,
like a run the judge could not read; the item raises it only when no run completed. Any
other 4xx (headless summary off, unknown agent or dashboard, data sharing off, every chart
rejected, invalid body) or an unsupported URL scheme is a setup problem and raises on the
first run.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from gooddata_eval.core._retry import is_transient
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_failure_note,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._trace_linker import (
    RunIdentity,
    RunTraceContext,
    SubmitTraceLink,
    open_trace_window,
    run_trace_link_inline,
    submit_trace_scoring,
    utc_now,
)
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.evaluators.summary import DashboardSummaryEvaluator
from gooddata_eval.core.models import AgenticAssertionError, AgenticEvalOutcome, ChatResult, DatasetItem
from gooddata_eval.core.summary.http_client import SummaryClient, summary_failure_code
from gooddata_eval.core.timing import PhaseTimings, sum_timings

_TEST_KIND = "dashboard_summary"


class SummaryAssertionError(AgenticAssertionError):
    """Raised when a dashboard-summary evaluation fails its gate."""


@dataclass
class _SummaryRun:
    chat_result: ChatResult
    evaluation: ItemEvaluation
    latency_s: float
    timings: PhaseTimings
    request_error: httpx.HTTPError | None = None

    @property
    def judge_error(self) -> str | None:
        return self.evaluation.error

    @property
    def checks(self) -> dict[str, bool]:
        return {k: v for k, v in self.evaluation.detail.items() if isinstance(v, bool)}


def _dataset_item(dataset_item: dict, dataset_name: str) -> DatasetItem:
    item = DatasetItem.model_validate(
        {"id": "", "expected_output": {}, **dataset_item, "test_kind": _TEST_KIND, "dataset_name": dataset_name}
    )
    if item.summary_input is None:
        raise ValueError(f"dashboard_summary item '{item.id}' is missing required 'summary_input'.")
    return item


def _run_once(client: SummaryClient, evaluator: DashboardSummaryEvaluator, item: DatasetItem) -> _SummaryRun:
    started = time.monotonic()
    try:
        chat_result = client.ask(item)
    except httpx.HTTPError as exc:
        elapsed = time.monotonic() - started
        code = summary_failure_code(exc)
        if code is not None:
            evaluation = ItemEvaluation(
                passed=False,
                rank_key=(-1, 0.0),
                detail={"summary_failed": code, "dashboard_summary_answered": False},
            )
            return _SummaryRun(ChatResult(), evaluation, elapsed, PhaseTimings(agent_s=elapsed))
        if not is_transient(exc):
            raise
        error = f"{type(exc).__name__}: {exc}"
        evaluation = ItemEvaluation(passed=False, rank_key=(-2, 0.0), detail={"request_error": error}, error=error)
        return _SummaryRun(ChatResult(), evaluation, elapsed, PhaseTimings(agent_s=elapsed), request_error=exc)
    asked = time.monotonic()
    evaluation = evaluator.evaluate(item, chat_result)
    judged = time.monotonic()
    return _SummaryRun(
        chat_result, evaluation, asked - started, PhaseTimings(agent_s=asked - started, judge_s=judged - asked)
    )


def evaluate_dashboard_summary(
    *,
    host: str,
    token: str,
    workspace_id: str,
    dataset_item: dict,
    dataset_name: str,
    run_timestamp: str | None,
    model_version_override: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    k: int = 1,
    gate: EvalGate = DEFAULT_GATE,
    run_metadata_extra: dict | None = None,
    langfuse: object | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    client: SummaryClient | None = None,
    evaluator: DashboardSummaryEvaluator | None = None,
) -> AgenticEvalOutcome:
    """Request a summary K times, grade each, log to Langfuse, and raise on a failed gate.

    Args:
        host: GoodData host URL.
        token: API token.
        workspace_id: Workspace the dashboard lives in.
        dataset_item: The item as stored: `id`, `question`, `expected_output`, `summary_input`.
        dataset_name: Langfuse dataset name; prefixes the experiment run name.
        run_timestamp: Shared run timestamp for the run name.
        model_version_override: Model-version tag for the run; the workspace's active LLM
            provider otherwise.
        reasoning_effort: Only names the run: the summary endpoint has no reasoning option.
        k: Runs per item.
        gate: `any` (pass@K) or `power` (pass^K).
        run_metadata_extra: Extra experiment-run metadata, e.g. `testing_framework`.
        langfuse: Langfuse client; built from the LANGFUSE_* environment when None.
        submit_trace_link: How the Langfuse block is run; inline by default.
        client: Summary client to use instead of one built from host/token/workspace.
        evaluator: Evaluator to use instead of a default one.

    Raises:
        SummaryAssertionError: the gate did not pass.
        ValueError: the item has no `summary_input`, or a `summary_input` or `expected_output`
            the evaluator cannot read, raised before any request.
        OSError: the item needs the judge and `OPENAI_API_KEY` is not set, raised before any request.
        httpx.HTTPError: the endpoint refused with a non-transient 4xx, or no run completed;
            the message carries status and body.
        JudgeResponseError: the judge returned no readable verdict for any run.
    """
    item = _dataset_item(dataset_item, dataset_name)
    DashboardSummaryEvaluator.validate(item)
    evaluator = evaluator or DashboardSummaryEvaluator()
    evaluator.build_judges_for(item)
    own_client = client is None
    summary_client = client or SummaryClient(host=host, token=token, workspace_id=workspace_id)
    langfuse, window_start = open_trace_window(langfuse)
    try:
        runs = [_run_once(summary_client, evaluator, item) for _ in range(k)]
    finally:
        if own_client:
            summary_client.close()

    completed = [r for r in runs if r.request_error is None]
    if not completed:
        raise runs[-1].request_error or RuntimeError("no summary run completed")
    graded = [r for r in runs if r.judge_error is None]
    pass_at_k = any(r.evaluation.passed for r in graded)
    pass_power_k = all(r.evaluation.passed for r in runs)

    if langfuse is not None and item.id:
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(runs), gate=gate)
            for run_idx, run in enumerate(runs):
                if run.judge_error is not None:
                    continue
                with ctx.observe(None, run_idx, output=run.chat_result.raw_response) as tid:
                    for name, value in {**run.checks, **run.evaluation.detail.get("diagnostics", {})}.items():
                        ctx.score(tid, name=name, value=float(value), data_type="BOOLEAN")
                    ctx.score(
                        tid, name="dashboard_summary_pass", value=float(run.evaluation.passed), data_type="BOOLEAN"
                    )
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k)
                    ctx.quality(tid, strict_checks=run.checks, latency_sec=run.latency_s, cost_usd=None)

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
            dataset_item_id=item.id,
            conversation_ids=[],
            window_start=window_start,
            window_end=window_end,
            suffix_runs=len(runs) > 1,
            write_scores=_write_scores,
            item_input=item.question,
        )

    item_timings = sum_timings([r.timings for r in runs])
    unscored = [r.judge_error for r in runs if r.judge_error is not None]
    request_errors = [r.judge_error for r in runs if r.request_error is not None and r.judge_error is not None]
    judge_errors = [r.judge_error for r in completed if r.judge_error is not None]
    best = max(completed, key=lambda r: r.evaluation.rank_key)
    runs_passed = sum(1 for r in runs if r.evaluation.passed)
    detail: dict[str, Any] = {
        **best.evaluation.detail,
        **({"unscored_runs": len(unscored)} if unscored else {}),
        **({"judge_errors": judge_errors} if judge_errors else {}),
        **({"request_errors": request_errors} if request_errors else {}),
    }
    failed_runs = build_failed_runs(runs, passed=lambda r: r.evaluation.passed, detail=lambda r: r.evaluation.detail)

    def _attach(exc: SummaryAssertionError | JudgeResponseError) -> None:
        exc.reasoning_steps = []
        exc.conversation_id = ""
        exc.response_id = None
        exc.timings = item_timings
        exc.detail = detail
        exc.runs_passed = runs_passed
        exc.runs_effective = len(runs)
        exc.failed_runs = failed_runs

    if not graded:
        if request_errors:
            causes = [
                *([f"judge returned no readable verdict for {len(judge_errors)} run(s)"] if judge_errors else []),
                f"request failed for {len(request_errors)} run(s)",
            ]
            message = f"no run of {len(runs)} could be graded: {', '.join(causes)}: "
        else:
            message = f"judge returned no readable verdict for any of the {len(runs)} run(s): "
        exc_judge = JudgeResponseError(message + " | ".join(unscored))
        _attach(exc_judge)
        raise exc_judge

    if not gate_passed(gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k):
        failed = [name for name, ok in best.checks.items() if not ok]
        summary_failures = sorted(
            {str(r.evaluation.detail["summary_failed"]) for r in runs if "summary_failed" in r.evaluation.detail}
        )
        parts = [
            "Dashboard summary assertion failed.",
            gate_failure_note(gate, runs_passed, len(runs), len(unscored)),
            *([f"Failed checks: {', '.join(failed)}."] if failed else []),
            *([f"Summary failed: {', '.join(summary_failures)}."] if summary_failures else []),
            *([f"Request errors: {' | '.join(request_errors)}"] if request_errors else []),
            f"Summary: {best.chat_result.text_response!r}",
        ]
        exc = SummaryAssertionError(" ".join(parts))
        _attach(exc)
        raise exc
    return AgenticEvalOutcome(
        detail=detail,
        timings=item_timings,
        runs_passed=runs_passed,
        runs_effective=len(runs),
        failed_runs=failed_runs,
    )
