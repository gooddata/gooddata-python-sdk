# (C) 2026 GoodData Corporation
"""Entry point for evaluating one semantic_search item K times, for the Tavern shim.

The CLI evaluates search items through the single-shot runner; CI goes through
``evaluate_semantic_search``, which owns the K-run loop, the gate and the Langfuse experiment
item the same way ``evaluate_catalog_metadata`` does, so the nightly report reads it unchanged.

The search endpoint returns no conversation id, so there is no gen-ai trace to link: every score
is written to gd-eval's own experiment span.

A run whose request still fails transiently once the client is done (5xx, 429 or a connection
failure after its retries, a read timeout, which it does not retry, an index that kept syncing or
whose sync failed), or whose 200 answer cannot be graded (not JSON, no ``results`` list), is
recorded as an errored run and left ungraded, with no score; the item raises it only when no run
completed. Once a run has outlasted the retries on an index that kept syncing, the item's
remaining runs are not sent: each would wait as long again. Any other 4xx (no AI entitlement,
invalid body) or an unsupported URL scheme is a setup problem and raises on the first run.

When the gate fails, the message and the error's `detail` describe the best graded run that failed
its checks. A gate failed only by errored runs lists the errors in the message and describes no
run there; its `detail` is then the best graded run's, every check of which passed.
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
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.evaluators.semantic_search import SemanticSearchEvaluator, result_ref
from gooddata_eval.core.models import AgenticAssertionError, AgenticEvalOutcome, ChatResult, DatasetItem
from gooddata_eval.core.semantic_search.http_client import (
    SYNC_IN_PROGRESS,
    SearchAnswerError,
    SearchBodyError,
    SemanticSearchClient,
    listed,
)
from gooddata_eval.core.timing import PhaseTimings, sum_timings

_TEST_KIND = "semantic_search"
_COUNT_SCORES = ("result_count",)


class SemanticSearchAssertionError(AgenticAssertionError):
    """Raised when a semantic_search evaluation fails its gate."""


@dataclass
class _SearchRun:
    chat_result: ChatResult
    evaluation: ItemEvaluation
    latency_s: float
    timings: PhaseTimings
    request_error: Exception | None = None

    @property
    def judge_error(self) -> str | None:
        """Why the run was not graded, read by `build_failed_runs` as the record's error and outcome."""
        return self.evaluation.error

    @property
    def checks(self) -> dict[str, bool]:
        return {k: v for k, v in self.evaluation.detail.items() if isinstance(v, bool)}


def _results(chat_result: ChatResult) -> list[Any]:
    results = (chat_result.raw_response or {}).get("results")
    return results if isinstance(results, list) else []


def _found_as(group: str, rank: int, results: list[Any]) -> str:
    """The group's best member as found: its ref and, when the result has one, its title."""
    result = results[rank - 1] if 0 < rank <= len(results) else None
    return listed(result) if isinstance(result, dict) else group


def _returned_note(label: str, refs: Any, chat_result: ChatResult) -> str:
    """The objects a check found in the results, each with its title when the result has one."""
    if not isinstance(refs, list) or not refs:
        return ""
    titled = {ref: listed(r) for r in _results(chat_result) if (ref := result_ref(r)) is not None}
    return f"{label}: {', '.join(titled.get(ref, str(ref)) for ref in refs)}."


def _run_notes(run: _SearchRun) -> list[str]:
    """What one graded run that failed found: its failed checks, expected ranks and results."""
    detail, chat_result = run.evaluation.detail, run.chat_result
    failed = [name for name, ok in run.checks.items() if not ok]
    return [
        *([f"Failed checks: {', '.join(failed)}."] if failed else []),
        _expected_note(detail, chat_result),
        _returned_note("Forbidden objects returned", detail.get("forbidden_returned"), chat_result),
        _returned_note("Hidden objects returned", detail.get("hidden_returned"), chat_result),
        f"Returned {detail.get('result_count', 0)} result(s): {chat_result.text_response or 'none'}.",
    ]


def _expected_note(detail: dict[str, Any], chat_result: ChatResult) -> str:
    """Where each expected group was found, against the top_k it had to be within."""
    ranks = detail.get("expected_ranks")
    if not isinstance(ranks, dict):
        return ""
    top_k = detail.get("top_k")
    results = _results(chat_result)
    parts = [
        f"{_found_as(group, rank, results)} at rank {rank}" if rank is not None else f"{group} not found"
        for group, rank in ranks.items()
    ]
    return f"Expected within the top {top_k}: {'; '.join(parts)}."


def _dataset_item(dataset_item: dict, dataset_name: str) -> DatasetItem:
    return DatasetItem.model_validate(
        {"id": "", "test_kind": _TEST_KIND, "expected_output": {}, **dataset_item, "dataset_name": dataset_name}
    )


def _errored_run(error: str, exc: Exception, elapsed: float) -> _SearchRun:
    evaluation = ItemEvaluation(passed=False, rank_key=(-2,), detail={"request_error": error}, error=error)
    return _SearchRun(ChatResult(), evaluation, elapsed, PhaseTimings(agent_s=elapsed), request_error=exc)


def _run_once(client: SemanticSearchClient, evaluator: SemanticSearchEvaluator, item: DatasetItem) -> _SearchRun:
    started = time.monotonic()
    try:
        chat_result = client.ask(item)
    except (httpx.HTTPError, SearchAnswerError) as exc:
        if isinstance(exc, httpx.HTTPError) and not is_transient(exc):
            raise
        return _errored_run(f"{type(exc).__name__}: {exc}", exc, time.monotonic() - started)
    elapsed = time.monotonic() - started
    return _SearchRun(chat_result, evaluator.evaluate(item, chat_result), elapsed, PhaseTimings(agent_s=elapsed))


def evaluate_semantic_search(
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
    client: SemanticSearchClient | None = None,
    evaluator: SemanticSearchEvaluator | None = None,
) -> AgenticEvalOutcome:
    """Run the item's search K times, grade each, log to Langfuse, and raise on a failed gate.

    Args:
        host: GoodData host URL.
        token: API token.
        workspace_id: Workspace to search.
        dataset_item: The item as stored: `id`, `question`, `expected_output`, `semantic_search_input`.
        dataset_name: Langfuse dataset name; prefixes the experiment run name.
        run_timestamp: Shared run timestamp for the run name.
        model_version_override: Model-version tag for the run; the workspace's active LLM provider
            otherwise.
        reasoning_effort: Only names the run: the search endpoint has no reasoning option.
        k: Runs per item.
        gate: `any` (pass@K) or `power` (pass^K).
        run_metadata_extra: Extra experiment-run metadata, e.g. `testing_framework`.
        langfuse: Langfuse client; built from the LANGFUSE_* environment when None.
        submit_trace_link: How the Langfuse block is run; inline by default.
        client: Search client to use instead of one built from host/token/workspace.
        evaluator: Evaluator to use instead of a default one.

    Raises:
        SemanticSearchAssertionError: the gate did not pass.
        ValueError: the item has no `semantic_search_input` or an `expected_output` the evaluator
            cannot read, raised before any request.
        httpx.HTTPError: the endpoint refused with a non-transient 4xx, or no run completed; the
            message carries status and body.
        SearchAnswerError: no run completed and the last one got a 200 answer that cannot be
            graded. It is a `ValueError` raised after requests were sent, not an invalid item.
    """
    item = _dataset_item(dataset_item, dataset_name)
    evaluator = evaluator or SemanticSearchEvaluator()
    evaluator.validate(item)
    own_client = client is None
    search_client = client or SemanticSearchClient(host=host, token=token, workspace_id=workspace_id)
    langfuse, window_start = open_trace_window(langfuse)
    try:
        runs: list[_SearchRun] = []
        for run_number in range(1, k + 1):
            run = _run_once(search_client, evaluator, item)
            runs.append(run)
            syncing = run.request_error
            if isinstance(syncing, SearchBodyError) and syncing.reason == SYNC_IN_PROGRESS:
                error = f"not sent: the index was still syncing after the retries of run {run_number}"
                runs.extend(_errored_run(error, syncing, 0.0) for _ in range(k - run_number))
                break
    finally:
        if own_client:
            search_client.close()

    completed = [r for r in runs if r.request_error is None]
    if not completed:
        raise runs[-1].request_error or RuntimeError("no semantic_search run completed")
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
                    for name, value in run.checks.items():
                        ctx.score(tid, name=name, value=float(value), data_type="BOOLEAN")
                    for name in _COUNT_SCORES:
                        if name in run.evaluation.detail:
                            ctx.score(tid, name=name, value=run.evaluation.detail[name], data_type="NUMERIC")
                    ctx.score(tid, name="semantic_search_pass", value=float(run.evaluation.passed), data_type="BOOLEAN")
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
    request_errors = [r.evaluation.error for r in runs if r.request_error is not None and r.evaluation.error]
    best = max(completed, key=lambda r: r.evaluation.rank_key)
    runs_passed = sum(1 for r in runs if r.evaluation.passed)
    errors_detail: dict[str, Any] = {"request_errors": request_errors} if request_errors else {}
    detail: dict[str, Any] = {**best.evaluation.detail, **errors_detail}
    failed_runs = build_failed_runs(runs, passed=lambda r: r.evaluation.passed, detail=lambda r: r.evaluation.detail)

    if not gate_passed(gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k):
        search_errors = [r.judge_error for r in completed if r.judge_error is not None]
        failing = [r for r in graded if not r.evaluation.passed]
        shown = max(failing, key=lambda r: r.evaluation.rank_key) if failing else None
        parts = [
            "Semantic search assertion failed.",
            gate_failure_note(gate, runs_passed, len(runs), len(runs) - len(graded)),
            *([f"Request errors: {' | '.join(request_errors)}."] if request_errors else []),
            *([f"Search errors: {' | '.join(search_errors)}."] if search_errors else []),
            *(_run_notes(shown) if shown is not None else []),
        ]
        exc = SemanticSearchAssertionError(" ".join(p for p in parts if p))
        exc.reasoning_steps = []
        exc.conversation_id = ""
        exc.response_id = None
        exc.timings = item_timings
        exc.detail = {**shown.evaluation.detail, **errors_detail} if shown is not None else detail
        exc.runs_passed = runs_passed
        exc.runs_effective = len(runs)
        exc.failed_runs = failed_runs
        raise exc
    return AgenticEvalOutcome(
        detail=detail,
        timings=item_timings,
        runs_passed=runs_passed,
        runs_effective=len(runs),
        failed_runs=failed_runs,
    )
