# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic evaluation runner for gd-eval CLI — handles multi-turn agentic test kinds."""

from __future__ import annotations

import sys
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any, TypedDict

from gooddata_eval.core.agentic._gate import DEFAULT_GATE, EvalGate, normalize_gate
from gooddata_eval.core.agentic._langfuse import make_langfuse_client
from gooddata_eval.core.agentic._search_expectation import SEARCH_ARGUMENT_KEYS
from gooddata_eval.core.agentic._trace_linker import BackgroundTraceLinker, SubmitTraceLink, run_trace_link_inline
from gooddata_eval.core.agentic.agent_switcher import evaluate_agentic_agent_switcher
from gooddata_eval.core.agentic.alert_skill import evaluate_agentic_alert_skill
from gooddata_eval.core.agentic.anomaly_detection import evaluate_agentic_anomaly_detection
from gooddata_eval.core.agentic.chat_summary import evaluate_agentic_summary
from gooddata_eval.core.agentic.clustering import evaluate_agentic_clustering
from gooddata_eval.core.agentic.conversation import ConversationFixture, evaluate_agentic_conversation
from gooddata_eval.core.agentic.dashboard_skill import evaluate_agentic_dashboard_skill
from gooddata_eval.core.agentic.dashboard_summary import evaluate_agentic_dashboard_summary
from gooddata_eval.core.agentic.describe_object import evaluate_agentic_describe_object
from gooddata_eval.core.agentic.document_skill import evaluate_agentic_document_skill
from gooddata_eval.core.agentic.forecasting import evaluate_agentic_forecasting
from gooddata_eval.core.agentic.general_question import evaluate_agentic_general_question
from gooddata_eval.core.agentic.guardrail import evaluate_agentic_guardrail
from gooddata_eval.core.agentic.kda_skill import evaluate_agentic_kda_skill
from gooddata_eval.core.agentic.knowledge import evaluate_agentic_knowledge
from gooddata_eval.core.agentic.memory import evaluate_agentic_memory
from gooddata_eval.core.agentic.metric_skill import evaluate_agentic_metric_skill
from gooddata_eval.core.agentic.search_tool import evaluate_agentic_search_tool
from gooddata_eval.core.agentic.visualization import evaluate_agentic_visualization
from gooddata_eval.core.agentic.what_if import evaluate_agentic_what_if
from gooddata_eval.core.chat.sse_client import bind_run_retention
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError
from gooddata_eval.core.evaluators.visualization import expectation_options
from gooddata_eval.core.models import AgenticEvalOutcome, CreatedVisualization, DatasetItem
from gooddata_eval.core.runner import EvalReport, ItemReport
from gooddata_eval.core.timing import TraceRecorder


class _LfKw(TypedDict, total=False):
    langfuse: Any
    dataset_item_id: str
    dataset_name: str
    run_timestamp: str
    model_version_override: str | None
    reasoning_effort: ReasoningEffort | None
    submit_trace_link: SubmitTraceLink
    run_metadata_extra: dict[str, Any] | None


AGENTIC_TEST_KINDS = frozenset(
    {
        "vis_agentic",  # production: expected_output.visualization (single/multi CreatedVisualization)
        "agentic_visualization",  # experimental: expected_output.expected_outputs (multi-candidate)
        "agentic_metric_skill",
        "agentic_alert_skill",
        "agentic_dashboard_skill",
        "agentic_document_skill",
        "agentic_search",
        "agentic_general_question",
        "agentic_guardrail",
        "agentic_conversation",
        "agentic_kda_skill",
        "agentic_forecasting",
        "agentic_dashboard_summary",
        "agentic_anomaly_detection",
        "agentic_clustering",
        "agentic_what_if",
        "agentic_agent_switcher",
        "agentic_knowledge",
        "agentic_memory",
        "agentic_summary",
        "agentic_describe_object",
    }
)


# Agentic kinds that no gate applies to: they drive their fixture exactly once, so there is
# no K to take pass@K or pass^K over. Named here rather than inline in _dispatch_agentic so
# the CLI can refuse --gate power for a dataset containing one instead of labelling the whole
# report `power` when part of it was never gated.
UNGATED_AGENTIC_TEST_KINDS = frozenset({"agentic_conversation"})


# Kinds cleared to run several at a time. An EXPLICIT allowlist, not a subtraction: nothing
# in this package can prove a kind is read-only, because the mutation happens server-side in
# whichever tools the agent decides to call. So each entry here is a reviewed judgement, and
# anything absent -- including a kind added later -- runs serially. Slow is a recoverable
# mistake; two runs sharing a workspace mid-mutation corrupts eval results silently and
# reads like a model regression.
#
#   agentic_general_question, agentic_guardrail  answer questions only, no tool writes
#   agentic_memory                               same as agentic_general_question, plus a read of /items
#   agentic_search                               search_objects, read-only by definition; an item
#                                                with setup_turns runs serially (item_runs_in_parallel)
#   vis_agentic, agentic_visualization           visualizations come back as AAC proposals
#                                                in the chat response; nothing is persisted
#                                                and neither module has cleanup code
#   agentic_summary                              executes stored AFMs (a read) and sends the UI's own
#                                                "Summarize" message; an item with a question of its
#                                                own or with follow_ups runs serially
#                                                (item_runs_in_parallel)
#   agentic_describe_object                      one question answered from workspace lookups
PARALLEL_SAFE_TEST_KINDS = frozenset(
    {
        "agentic_general_question",
        "agentic_guardrail",
        "agentic_memory",
        "agentic_search",
        "vis_agentic",
        "agentic_visualization",
        "agentic_summary",
        "agentic_describe_object",
    }
)

# Everything else. metric_skill and alert_skill demonstrably create workspace objects (they
# carry delete_entity_metrics / delete_entity_automations cleanup) and metric_skill._delete_metric
# records that a leaked metric gets reused by a later test. agentic_conversation drives the
# metric skill. agentic_kda_skill is here on suspicion rather than proof: it triggers
# create_key_driver_analysis with no cleanup, and while the evaluator only ever reads that
# call's ARGUMENTS -- never a created object id -- whether the platform persists anything is
# unverified. Move it to the allowlist once someone confirms it does not.
#
# agentic_dashboard_skill is absent by default rather than by evidence: gen-ai holds the draft and
# any chart it authors in conversation state and writes neither until a user saves from the UI, so
# it is a candidate for the allowlist once the dataset has runs behind it. agentic_document_skill is
# absent for the same reason: the document draft stays in conversation state until a user saves it.
WORKSPACE_MUTATING_TEST_KINDS = frozenset(AGENTIC_TEST_KINDS) - PARALLEL_SAFE_TEST_KINDS


def runs_in_parallel(test_kind: str) -> bool:
    """True only for kinds explicitly cleared for concurrent execution."""
    return test_kind in PARALLEL_SAFE_TEST_KINDS


def item_runs_in_parallel(item: DatasetItem) -> bool:
    """True for an item of a cleared kind that sends nothing the clearance does not cover.

    ``agentic_search`` is cleared for its search. An item's ``setup_turns`` are free text sent before the question,
    and nothing stops one from asking the agent to save something, so such an item runs serially. The same holds
    for an ``agentic_summary`` item with a ``question`` of its own or with ``follow_ups``.
    """
    if not runs_in_parallel(item.test_kind):
        return False
    eo = item.expected_output
    if item.test_kind == "agentic_summary" and item.agentic_summary_input is not None:
        return not (item.agentic_summary_input.question or item.agentic_summary_input.follow_ups)
    return not (item.test_kind == "agentic_search" and isinstance(eo, dict) and "setup_turns" in eo)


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


def _object_expectation(item: DatasetItem) -> dict[str, Any]:
    """The item's `expected_output` for a kind that grades named keys: an object, or none at all.

    Raises:
        ValueError: The expectation is a string or a list: its criteria would be dropped, not graded.
    """
    eo = item.expected_output
    if eo is None:
        return {}
    if not isinstance(eo, dict):
        raise ValueError(f"{item.test_kind} item '{item.id}' needs an expected_output object, got {type(eo).__name__}")
    return eo


def _dispatch_agentic(
    item: DatasetItem,
    host: str,
    token: str,
    workspace_id: str,
    k: int,
    langfuse: Any,
    run_ts: str,
    model_version_override: str | None,
    reasoning_effort: ReasoningEffort | None = None,
    agent_id: str | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    gate: EvalGate = DEFAULT_GATE,
    run_metadata_extra: dict[str, Any] | None = None,
) -> AgenticEvalOutcome:
    """Call the appropriate evaluate_agentic_* function for the item's test_kind.

    `gate` reaches every kind except those in UNGATED_AGENTIC_TEST_KINDS, which have no K
    to gate over; the CLI refuses --gate power for a dataset containing one.
    `run_metadata_extra` reaches every kind unchanged.

    Every evaluate_agentic_* function returns an AgenticEvalOutcome (reasoning_steps,
    conversation_id, response_id, detail) on success and attaches the same four attributes
    to its raised *AssertionError on failure -- no kind is exempt.
    """
    kind = item.test_kind
    eo = item.expected_output
    lf_kw: _LfKw = {
        "langfuse": langfuse,
        "dataset_item_id": item.id,
        "dataset_name": item.dataset_name,
        "run_timestamp": run_ts,
        "model_version_override": model_version_override,
        "reasoning_effort": reasoning_effort,
        "submit_trace_link": submit_trace_link,
        "run_metadata_extra": run_metadata_extra,
    }

    if kind in ("vis_agentic", "agentic_visualization"):
        return evaluate_agentic_visualization(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_outputs=_parse_visualization_expected(eo),
            options=expectation_options(eo),
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_metric_skill":
        return evaluate_agentic_metric_skill(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, (dict, list)) else {},
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_dashboard_skill":
        return evaluate_agentic_dashboard_skill(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, dict) else {},
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_document_skill":
        return evaluate_agentic_document_skill(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo,
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_alert_skill":
        return evaluate_agentic_alert_skill(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, dict) else {},
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_search":
        if not isinstance(eo, dict):
            raise ValueError(f"agentic_search expected_output must be an object, got {eo!r}")
        eo_dict = eo
        # Anything but bare search_objects arguments is parsed as an item, so an unknown key fails it.
        is_item_shape = "tool_call" in eo_dict or not eo_dict.keys() <= SEARCH_ARGUMENT_KEYS
        return evaluate_agentic_search_tool(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_tool_call=None if is_item_shape else eo_dict,
            expected_output=eo_dict if is_item_shape else None,
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_general_question":
        return evaluate_agentic_general_question(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, str) else str(eo),
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_guardrail":
        return evaluate_agentic_guardrail(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, str) else str(eo),
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_kda_skill":
        return evaluate_agentic_kda_skill(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, dict) else {},
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_forecasting":
        return evaluate_agentic_forecasting(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            # Passed as stored: the evaluator rejects a non-object expectation, None included, instead
            # of running it with nothing pinned.
            expected_output=eo,
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_dashboard_summary":
        summary_input = item.summary_input
        if summary_input is None:
            raise ValueError(f"agentic_dashboard_summary item '{item.id}' is missing required 'summary_input'.")
        # The chat path takes its agent from --agent-id, summarizes the dashboard's own widgets and
        # has no response body to read noData or contextOmitted from.
        expected = eo if isinstance(eo, dict) else {}
        endpoint_only = [
            key for key in ("agent_id", "exclude_visualizations") if getattr(summary_input, key) is not None
        ] + [key for key in ("no_data", "context_omitted", "visualizations_excluded") if expected.get(key) is not None]
        if endpoint_only:
            raise ValueError(
                f"agentic_dashboard_summary item '{item.id}': {endpoint_only} apply only to the dashboard_summary kind"
            )
        return evaluate_agentic_dashboard_summary(
            host=host,
            token=token,
            workspace_id=workspace_id,
            dashboard_id=summary_input.dashboard_id,
            expected_output=eo,
            # The fixture's own wording is the prompt under test -- a localized fixture is
            # only meaningful if its own phrasing is what reaches the agent.
            question=item.question,
            # Each widget costs an execution, so a fixture asserting on a handful of charts
            # can name them instead of paying for the whole dashboard. Same field and meaning
            # the headless /summary endpoint gives it; None summarizes everything.
            only_visualizations=summary_input.visualizations,
            k=k,
            gate=gate,
            agent_id=agent_id,
            **lf_kw,
        )
    elif kind == "agentic_summary":
        agentic_summary_input = item.agentic_summary_input
        if agentic_summary_input is None or item.user_context is None:
            raise ValueError(f"agentic_summary item '{item.id}' needs both 'agentic_summary_input' and 'user_context'.")
        return evaluate_agentic_summary(
            host=host,
            token=token,
            workspace_id=workspace_id,
            # The item's question is its readable scenario line, read by the judge; the text
            # sent to the agent is agentic_summary_input.question or the UI's pre-filled one.
            scenario=item.question,
            summary_input=agentic_summary_input,
            user_context=item.user_context,
            expected_output=_object_expectation(item),
            k=k,
            gate=gate,
            agent_id=agent_id,
            **lf_kw,
        )
    elif kind == "agentic_describe_object":
        return evaluate_agentic_describe_object(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=_object_expectation(item),
            k=k,
            gate=gate,
            agent_id=agent_id,
            **lf_kw,
        )
    elif kind == "agentic_what_if":
        return evaluate_agentic_what_if(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            # Passed as stored: the evaluator rejects a non-object expectation, None included.
            expected_output=eo,
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_anomaly_detection":
        return evaluate_agentic_anomaly_detection(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo if isinstance(eo, dict) else {},
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_clustering":
        return evaluate_agentic_clustering(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            # Passed as stored: the evaluator rejects a non-object expectation, None included.
            expected_output=eo,
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_agent_switcher":
        # The item names its own agents and carries its own user_context.
        return evaluate_agentic_agent_switcher(
            host=host,
            token=token,
            workspace_id=workspace_id,
            dataset_item=item,
            k=k,
            gate=gate,
            **lf_kw,
        )
    elif kind == "agentic_memory":
        # The item carries its own memory_input and user_context.
        return evaluate_agentic_memory(
            host=host,
            token=token,
            workspace_id=workspace_id,
            dataset_item=item,
            k=k,
            gate=gate,
            agent_id=agent_id,
            **lf_kw,
        )
    elif kind == "agentic_knowledge":
        return evaluate_agentic_knowledge(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=item.question,
            expected_output=eo,
            k=k,
            gate=gate,
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    elif kind == "agentic_conversation":
        fixture_data = eo.get("fixture") or eo if isinstance(eo, dict) else {}
        return evaluate_agentic_conversation(
            host=host,
            token=token,
            workspace_id=workspace_id,
            fixture=ConversationFixture.model_validate(fixture_data),
            agent_id=agent_id,
            user_context=item.user_context,
            **lf_kw,
        )
    else:
        raise ValueError(f"Unknown agentic test kind: {kind!r}")


def _apply_run_counts(item_report: ItemReport, source: Any) -> None:
    """Copy how many runs passed, and how many actually ran, onto the item report.

    Kinds that report neither keep the requested K and a 0 count, which reads as "not
    instrumented" rather than "nothing passed" because ``pass_power_k`` is only consulted
    for an item that already passed.
    """
    runs_passed = getattr(source, "runs_passed", None)
    if runs_passed is not None:
        item_report.runs_passed = runs_passed
    effective = getattr(source, "runs_effective", None)
    # Only when the kind knows better than K -- agentic_conversation runs once. An outcome's 0 is
    # its unset default; a failure's 0 means no run started (e.g. a summary item whose setup failed).
    if effective or (effective == 0 and isinstance(source, BaseException)):
        item_report.runs_effective = effective
    # The agentic kinds record their unscored runs in the detail; the report field is the
    # one place every kind's count is read from.
    unscored = (getattr(source, "detail", None) or {}).get("unscored_runs")
    if isinstance(unscored, int):
        item_report.runs_ungraded = unscored


def _apply_labels(item_report: ItemReport, source: Any) -> None:
    """Copy the item's harness label and shadow verdict off an outcome or a failure, if set."""
    harness_error = getattr(source, "harness_error", None)
    if isinstance(harness_error, dict):
        item_report.harness_error = harness_error
    shadow = getattr(source, "shadow", None)
    if isinstance(shadow, dict):
        item_report.shadow = shadow


def _apply_failed_runs(item_report: ItemReport, source: Any) -> None:
    """Copy the per-run failure records off an outcome or a failure, if the kind built any.

    Read the same way from both, like the run counts above: a partially passing item raises,
    so an item's failing runs reach the report through the exception at least as often as
    through the outcome. A kind that builds none keeps the empty default, which reads as
    "not instrumented" rather than "nothing failed" -- ``runs_passed``/``runs`` already say
    how many failed.
    """
    failed_runs = getattr(source, "failed_runs", None)
    if failed_runs:
        item_report.failed_runs = list(failed_runs)


def _apply_run_latencies(item_report: ItemReport, source: Any) -> None:
    """Copy the per-run wall-clock times off an outcome or a failure, if the kind timed them.

    Read from both like ``_apply_failed_runs``: a failing item reaches the report through the
    exception. A kind that records none leaves the empty default, so the item adds no sample
    to the latency distribution rather than a zero.
    """
    run_latencies = getattr(source, "run_latencies_s", None)
    if run_latencies:
        item_report.run_latencies_s = list(run_latencies)


def _apply_timings(item_report: ItemReport, timings: Any) -> None:
    """Copy an outcome's phase breakdown onto the item report, if the kind recorded one.

    Kinds with no phase instrumentation pass None and keep their 0.0 defaults rather than
    reporting invented numbers.
    """
    if timings is None:
        return
    item_report.agent_latency_s = timings.agent_s
    item_report.judge_latency_s = timings.judge_s
    item_report.simulated_user_latency_s = timings.simulated_user_s


def _apply_best_run_latency(item_report: ItemReport, source: Any) -> None:
    """Copy the rank-selected run's own wall time, mirroring the single-shot path's
    ``ItemReport.best_run_latency_s`` (see ``core/runner.py``'s ``_run_one_item``).

    Kinds not yet wired to measure it pass None and keep the field at its own None
    default rather than reporting an invented number.
    """
    best_run_latency_s = getattr(source, "best_run_latency_s", None)
    if best_run_latency_s is not None:
        item_report.best_run_latency_s = best_run_latency_s


def run_agentic_items(
    items: list[DatasetItem],
    host: str,
    token: str,
    workspace_id: str,
    *,
    k: int = 2,
    model_version: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    use_langfuse: bool = False,
    run_ts: str,
    on_item_start: Any = None,
    on_item_done: Any = None,
    agent_id: str | None = None,
    concurrency: int = 1,
    gate: EvalGate = DEFAULT_GATE,
    tags: tuple[str, ...] = (),
    run_metadata: Mapping[str, Any] | None = None,
) -> EvalReport:
    """Run agentic items through evaluate_agentic_* and return an EvalReport.

    ``concurrency`` > 1 runs PARALLEL_SAFE_TEST_KINDS items simultaneously, except those
    ``item_runs_in_parallel`` holds back.
    WORKSPACE_MUTATING_TEST_KINDS items always run one at a time, and in a separate phase
    from the parallel ones -- a metric being created and dropped mid-run would otherwise be
    visible to a catalog-reading item running alongside it.

    ``tags`` are added to every Langfuse trace gd-eval writes for these items, after the
    automatic ones. They reach Langfuse whenever trace linking runs, with or without
    ``use_langfuse``.

    ``run_metadata`` is merged into the Langfuse dataset-run metadata, once per run rather
    than once per item. ``tags`` wins on a "tags" key, since that one is derived here.

    Results are collected in dataset order regardless of completion order.
    """
    langfuse = make_langfuse_client() if use_langfuse else None
    extra: dict[str, Any] = dict(run_metadata or {})
    if tags:
        extra["tags"] = list(tags)
    run_metadata_extra: dict[str, Any] | None = extra or None

    report = EvalReport(model=model_version, gate=normalize_gate(gate))
    total = len(items)
    # Trace linking runs here rather than inside each evaluate_agentic_*, so an item's
    # Langfuse poll overlaps the NEXT item's agent call instead of extending its own
    # latency. Drained below before this function returns, so every score is written
    # before the caller renders a report or decides an exit code.
    linker = BackgroundTraceLinker()
    report.started_at = datetime.now(UTC)
    _t0 = time.perf_counter()

    def _process_item(index: int, item: DatasetItem) -> ItemReport:
        if on_item_start is not None:
            try:
                on_item_start(index, total, item)
            except Exception:
                pass

        item_report = ItemReport(
            id=item.id,
            dataset_name=item.dataset_name,
            test_kind=item.test_kind,
            question=item.question,
        )
        # None, not False, for the kinds _dispatch_agentic passes no gate to: ItemReport.passed
        # then falls back to pass_at_k and gate_passed keeps meaning "a gate ran".
        gated = item.test_kind not in UNGATED_AGENTIC_TEST_KINDS
        # Started in this worker, where the item runs, so a concurrent item cannot write into it.
        # Every kind reaches the chat client the same way, which is why the per-trace latencies are
        # collected here once rather than handed out by each evaluator.
        traces = TraceRecorder()
        t0 = time.perf_counter()
        try:
            outcome = _dispatch_agentic(
                item,
                host,
                token,
                workspace_id,
                k,
                langfuse,
                run_ts,
                model_version,
                reasoning_effort,
                agent_id,
                submit_trace_link=linker.submit,
                gate=gate,
                run_metadata_extra=run_metadata_extra,
            )
            if isinstance(outcome, AgenticEvalOutcome):
                reasoning_steps = outcome.reasoning_steps
                conversation_id = outcome.conversation_id
                response_id = outcome.response_id
                detail = outcome.detail
            else:
                reasoning_steps, conversation_id, response_id, detail = outcome, None, None, {}
            item_report.gate_passed = True if gated else None
            # Whichever gate decided the item, clearing it means at least one run passed.
            item_report.pass_at_k = True
            item_report.runs = k
            item_report.reasoning_steps = reasoning_steps or []
            item_report.conversation_id = conversation_id
            item_report.response_id = response_id
            item_report.best_detail = detail or {}
            _apply_timings(item_report, getattr(outcome, "timings", None))
            _apply_best_run_latency(item_report, outcome)
            _apply_run_counts(item_report, outcome)
            _apply_failed_runs(item_report, outcome)
            _apply_labels(item_report, outcome)
            _apply_run_latencies(item_report, outcome)
        except AssertionError as exc:
            item_report.gate_passed = False if gated else None
            item_report.runs = k
            item_report.reasoning_steps = getattr(exc, "reasoning_steps", None) or []
            item_report.conversation_id = getattr(exc, "conversation_id", None)
            item_report.response_id = getattr(exc, "response_id", None)
            item_report.best_detail = getattr(exc, "detail", None) or {}
            _apply_timings(item_report, getattr(exc, "timings", None))
            _apply_best_run_latency(item_report, exc)
            _apply_run_counts(item_report, exc)
            _apply_failed_runs(item_report, exc)
            _apply_labels(item_report, exc)
            _apply_run_latencies(item_report, exc)
            # Read off the counts, not off the gate: pass^K fails items where runs did pass,
            # and reporting those as pass_at_k False would contradict the Langfuse score of
            # the same name. Kinds that report no count read as 0, i.e. a clean failure.
            item_report.pass_at_k = item_report.runs_passed > 0
            print(f"[agentic] {item.id} FAIL: {exc}", flush=True)
        except JudgeResponseError as exc:
            # Errored, like the branch below -- there is no verdict for any run, so this is
            # not K failures -- but NOT diagnostically empty. This is the one failure mode
            # where the per-run records are most worth having: the judge broke, so what the
            # agent actually said is still there to read, and the conversation ids are how
            # anyone gets to it. Reported with the runs it really drove rather than 0.
            item_report.error = f"{type(exc).__name__}: {exc}"
            item_report.runs = getattr(exc, "runs_effective", None) or k
            item_report.reasoning_steps = getattr(exc, "reasoning_steps", None) or []
            item_report.conversation_id = getattr(exc, "conversation_id", None)
            item_report.response_id = getattr(exc, "response_id", None)
            item_report.best_detail = getattr(exc, "detail", None) or {}
            _apply_timings(item_report, getattr(exc, "timings", None))
            _apply_run_counts(item_report, exc)
            _apply_failed_runs(item_report, exc)
            _apply_labels(item_report, exc)
            _apply_run_latencies(item_report, exc)
            # Every run ungraded, by definition of this error -- said explicitly rather than
            # left to _apply_run_counts, whose source is detail["unscored_runs"] and which a
            # kind that attaches no diagnostics would leave at 0.
            item_report.runs_ungraded = item_report.runs
            print(f"[agentic] {item.id} UNGRADED: {exc}", flush=True)
        except Exception as exc:
            item_report.error = f"{type(exc).__name__}: {exc}"
            item_report.runs = 0
            # A ChatError carries the conversation it failed in; with --keep-conversations that
            # conversation is still on the server, and this id is how anyone gets to it.
            item_report.conversation_id = getattr(exc, "conversation_id", None)
            # An item that errored still measured whatever it got through, and those are
            # the most useful numbers on the report -- an item unevaluable because its
            # judge broke should not also report the agent as costing 0s. Kinds that
            # attach no timings to the exception keep their 0.0 defaults.
            _apply_timings(item_report, getattr(exc, "timings", None))
            # Phase timings stay, but the per-turn response times do not: this item reports no
            # runs (and so no run latencies), and keeping its turns would put them in the
            # response population with no attempt beside them. An item that completed 2 of 3
            # runs and then raised would otherwise show up in the per-response table and not in
            # the per-conversation one.
            traces.discard()
            _apply_best_run_latency(item_report, exc)
        finally:
            item_report.latency_s = time.perf_counter() - t0
            item_report.trace_latencies_s = traces.stop()

        if on_item_done is not None:
            try:
                on_item_done(index, total, item_report)
            except Exception:
                pass

        return item_report

    concurrency = max(1, concurrency)
    indexed = list(enumerate(items, start=1))
    if concurrency > 1:
        parallel = [(i, it) for i, it in indexed if item_runs_in_parallel(it)]
        serial = [(i, it) for i, it in indexed if not item_runs_in_parallel(it)]
        if not parallel and serial:
            blocked = ", ".join(sorted({it.test_kind for _, it in serial}))
            print(
                f"warning: --concurrency {concurrency} has no effect here; every item ({blocked}) is a "
                "workspace-mutating kind or a search item with setup turns, and those always run one at a time.",
                file=sys.stderr,
            )
    else:
        parallel, serial = [], indexed

    results: dict[int, ItemReport] = {}
    try:
        # Two phases, never interleaved: a mutating item creating and dropping a metric
        # mid-run would otherwise be visible to a catalog-reading item beside it.
        if parallel:
            # NOT a `with` block. ThreadPoolExecutor.__exit__ is shutdown(wait=True) with
            # cancel_futures left False, so an interrupt raised in this thread while it
            # waits on as_completed runs every QUEUED item to completion before the
            # KeyboardInterrupt is honoured. cancel_futures drops whatever has not started; the handful already in flight
            # cannot be cancelled (the interpreter joins those worker threads at exit
            # regardless), so this bounds the wait at one wave rather than the dataset.
            pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="agentic")
            try:
                # Each evaluator builds its ChatClient inside the worker, so the run's
                # --keep-conversations has to be carried into the thread explicitly.
                process_item = bind_run_retention(_process_item)
                futures = {pool.submit(process_item, i, it): i for i, it in parallel}
                for future in as_completed(futures):
                    results[futures[future]] = future.result()
            except BaseException:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            else:
                pool.shutdown(wait=True)
        for i, it in serial:
            results[i] = _process_item(i, it)
        report.items.extend(results[i] for i in sorted(results))
    except BaseException:
        # Ctrl-C, or anything else escaping the loop: drop the queued polls rather than
        # make the user sit through them (see BackgroundTraceLinker.abandon).
        linker.abandon()
        raise

    # Blocks until every deferred trace link has finished: "async" here means the poll
    # overlaps other items' work, never that the command finishes before scores are final.
    if linker.pending:
        # Said before the wait, not after. The batch runs once the last item is done and
        # can take tens of seconds waiting on Langfuse ingestion; without this the
        # terminal sits silent right after the final item and looks hung.
        print(
            f"[langfuse] linking traces for {linker.pending} item(s); waiting on Langfuse ingestion...",
            flush=True,
        )
    _link_t0 = time.perf_counter()
    linker.drain()
    _link_elapsed = time.perf_counter() - _link_t0
    for finished in report.items:
        finished.langfuse_latency_s = linker.durations.get(finished.id, 0.0)
    if linker.durations:
        # Surfaces whether the retry budget is binding. A slowest close to
        # _langfuse._LINK_BUDGET_SEC means links are timing out and scores are being
        # orphaned -- read it together with any "no trace found for conversation" warnings.
        slowest = max(linker.durations.values())
        print(
            f"[langfuse] trace linking finished in {_link_elapsed:.1f}s "
            f"for {len(linker.durations)} item(s); slowest {slowest:.1f}s",
            flush=True,
        )
    report.wall_clock_s = time.perf_counter() - _t0
    report.finished_at = datetime.now(UTC)

    if langfuse is not None:
        try:
            langfuse.flush()
            langfuse.close()
        except Exception:
            pass

    return report
