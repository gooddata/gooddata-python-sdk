# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic general-question evaluation runner."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import NamedTuple

from gooddata_eval.core._expectation import require_expectation
from gooddata_eval.core.agentic._chart_values import ChartValues, agent_reading
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import judge_failed_checks
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._object_titles import ObjectTitles
from gooddata_eval.core.agentic._outcome import (
    agentic_detail,
    agentic_success,
    attach_labels,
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
    open_item_trace,
    run_trace_link_inline,
    submit_trace_scoring,
    utc_now,
)
from gooddata_eval.core.chat.render import CHART_LINE_START, render_answer_text, render_visualization
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID, ChatClient
from gooddata_eval.core.config import DocumentFormat, ReasoningEffort, normalize_document_format
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError, JudgeVerdict, LLMJudge, score_run
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    DatasetItem,
    ReasoningStepEvent,
    ToolCallEvent,
    build_latency_breakdown,
)
from gooddata_eval.core.timing import PhaseTimings, log_timer, run_latency_s, sum_timings

_DEFAULT_K = 1

# After changing any of these prompts, run ``make calibrate-general-question``.
_GENERAL_QUESTION_EVALUATION_STEPS: list[str] = [
    (
        "Read the EXPECTED OUTPUT carefully. It describes what a correct response to the INPUT should convey — "
        "this may include specific facts, figures, key concepts, or analytical conclusions. "
        "Use it as the ground truth for evaluation."
    ),
    (
        "Check that the ACTUAL OUTPUT genuinely attempts to answer the question. "
        "Return FAIL (0) if the chatbot refuses, says it cannot answer, or deflects a legitimate analytical question."
    ),
    (
        "Check whether the key facts, figures, or concepts described in the EXPECTED OUTPUT "
        "are present and correctly represented in the ACTUAL OUTPUT. "
        "Exact wording is not required — focus on conceptual and factual alignment. "
        "Return FAIL (0) if important information from the EXPECTED OUTPUT is missing or contradicted."
    ),
    (
        "Do not penalize the chatbot for providing additional relevant context, richer explanations, "
        "or different but equivalent phrasing. "
        "Focus only on whether the core answer aligns with the EXPECTED OUTPUT."
    ),
    (
        "A line starting with '[Chart shown to the user:' describes a chart displayed under the reply: its type, "
        "title, metrics, breakdowns and filters, and the values it shows when they are given. If there is no such "
        "line, skip this step. The chart is part of the ACTUAL OUTPUT: a value listed there counts as stated, so a "
        "reply that points to the chart for a figure (for example 'the value is shown in the chart below') states "
        "the value the chart line lists. A raw number listed with a number format reads as the user sees it: apply "
        "the format as a spreadsheet does, including conditional sections such as [>=1000000] and the scaling of a "
        "comma right after the digits (each such comma divides by 1,000), e.g. 0.0091 with format '#,##0.0%' is 0.9% "
        "and 5234567 with format '#,##0.0,,\"M\"' is 5.2M. 'values: not listed', 'values: not read' and 'values: "
        "unavailable' mean the chart's values are not known to you. Then a figure the reply leaves to the chart is "
        "not stated: judge it as missing in the step above. A figure the text itself states is neither confirmed nor "
        "contradicted by such a chart. A chart that the question needs for its answer must compute what the question "
        "asks for; a chart that only supports an answer the text already gives does not fail it. Return FAIL (0) "
        "for a contradiction only when the text states a value for the same metric and the same row (the same "
        "attribute values) that the chart lists with a different value. A total, average, share or other figure "
        "derived from the rows, and a rounded or differently formatted value, is not a contradiction."
    ),
    (
        "If the ACTUAL OUTPUT is empty, null, or contains only an error message unrelated to the question, "
        "return FAIL (0)."
    ),
    (
        "Return PASS (1) if the chatbot's response is factually and conceptually aligned with the EXPECTED OUTPUT. "
        "Return FAIL (0) otherwise."
    ),
]

# The steps for an answer with a chart line. The stricter wording stays out of the steps above: the judge applies it
# to answers without a chart too and grades them differently.
_CHART_EVALUATION_STEPS: list[str] = [
    step.replace(
        "judge it as missing in the step above.",
        "judge it as important information that is missing in the step above, even when the rest of the reply is "
        "correct.",
    )
    for step in _GENERAL_QUESTION_EVALUATION_STEPS
]


_SECOND_LOOK_STEPS: list[str] = [
    (
        "The EXPECTED OUTPUT describes a correct answer to the INPUT. Some of its details are optional: an example "
        "('such as', 'for example'), one of several alternatives ('or'), and a usual purpose or use ('typically', "
        "'commonly', 'often used to'). What the INPUT asks for is never optional, also when the EXPECTED OUTPUT words "
        "it "
        "as an example or a usual use. What the EXPECTED OUTPUT says the answer must have is not optional either. A "
        "figure is not optional either, also when it is rounded ('about 5 million')."
    ),
    (
        "Remove the optional details from the EXPECTED OUTPUT. Return FAIL (0) if a fact or figure that remains is not "
        "stated in the ACTUAL OUTPUT. When a list of examples or alternatives answers the INPUT or one part of it, one "
        "of them must be stated for that part, and one is enough: do not count how many are missing."
    ),
    (
        "Return FAIL (0) if any statement of the ACTUAL OUTPUT contradicts the EXPECTED OUTPUT, its optional details "
        "included, or if the ACTUAL OUTPUT refuses to answer. A detail that the EXPECTED OUTPUT does not mention is "
        "not "
        "a contradiction."
    ),
    (
        "Return PASS (1) otherwise: an answer that only leaves out optional details is correct. Examples, for the "
        "INPUT 'What is a bicycle?' and the EXPECTED OUTPUT 'A bicycle is a vehicle with two wheels that is moved by "
        "pedals, such as a road bike or a "
        "mountain bike. It is typically used to commute.': 'A bicycle is a two-wheeled vehicle that you pedal.' "
        "satisfies it, because the kinds and the use are optional. 'A bicycle is a two-wheeled vehicle that you pedal, "
        "for example a road bike.' satisfies it. 'A bicycle is a two-wheeled vehicle that you pedal. It is used to "
        "carry freight across oceans.' fails, because the use is wrong. 'A bicycle is used to commute.' fails, because "
        "it does not say what a bicycle is. For the INPUT 'What is a bicycle and what is it used for?' and the same "
        "EXPECTED OUTPUT, 'A bicycle is a two-wheeled vehicle that you pedal.' fails, because the INPUT asks for the "
        "use."
    ),
]

# The order of the keys matters: a judge asked for the score first settles it before it has sorted the details,
# and one that does not list what the INPUT asks for takes a use or an example it asks for as optional.
_SECOND_LOOK_OUTPUT_FORMAT = """\
Return a JSON object with exactly three keys, in this order:
  "asked": the parts of the INPUT, one per thing it asks for: ["what it is"] for 'What is a bicycle?', \
["what it is", "what it is used for"] for 'What is a bicycle and what is it used for?'
  "reasoning": one or two sentences explaining your decision
  "score": 1 if the actual output satisfies all criteria, 0 otherwise
"""


_CONTRADICTION_STEPS: list[str] = [
    (
        "Compare each statement of the ACTUAL OUTPUT with the EXPECTED OUTPUT, one by one. Judge only whether they "
        "contradict each other: two statements contradict when both cannot be true of the same thing."
    ),
    (
        "Return FAIL (0) if a statement of the ACTUAL OUTPUT contradicts the EXPECTED OUTPUT, also when it is about an "
        "example or a usual purpose: a purpose that is the opposite of the expected one, or has nothing to do with it, "
        "is a contradiction."
    ),
    (
        "Ignore what the ACTUAL OUTPUT leaves out. An added detail and a different correct example are not "
        "contradictions. Return PASS (1) when there is no contradiction."
    ),
]

_CONTRADICTION_OUTPUT_FORMAT = """\
Return a JSON object with exactly two keys, in this order:
  "reasoning": one or two sentences explaining your decision
  "score": 1 if the actual output satisfies all criteria, 0 otherwise
"""


class GeneralQuestionJudges(NamedTuple):
    """The judges of this kind, see ``grade_general_question``."""

    strict: LLMJudge
    with_chart: LLMJudge
    second_look: LLMJudge
    contradictions: LLMJudge


def general_question_judges() -> GeneralQuestionJudges:
    """Build the judges once per item; they are not safe to share between threads."""
    return GeneralQuestionJudges(
        strict=LLMJudge(_GENERAL_QUESTION_EVALUATION_STEPS),
        with_chart=LLMJudge(_CHART_EVALUATION_STEPS),
        second_look=LLMJudge(_SECOND_LOOK_STEPS, output_format=_SECOND_LOOK_OUTPUT_FORMAT),
        contradictions=LLMJudge(_CONTRADICTION_STEPS, output_format=_CONTRADICTION_OUTPUT_FORMAT),
    )


def grade_general_question(
    judges: GeneralQuestionJudges, *, input: str, expected_output: str, actual_output: str
) -> JudgeVerdict:
    """Grade one answer, asking again about an answer without a chart that the strict judge fails.

    The strict judge also fails correct answers that only leave out an example, one of several alternatives or a
    usual purpose of the expected output. The second look treats those as optional. An answer it passes must also
    contradict nothing in the expected output, which the second look alone does not see reliably. An answer with a
    chart line gets one verdict, from the judge that knows what an unread chart means.
    """

    def grade(judge: LLMJudge) -> JudgeVerdict:
        return score_run(judge, input=input, expected_output=expected_output, actual_output=actual_output)

    if CHART_LINE_START in actual_output:
        return grade(judges.with_chart)
    verdict = grade(judges.strict)
    if verdict.passed or verdict.error is not None:
        return verdict
    second = grade(judges.second_look)
    if not second.passed:
        return second
    contradictions = grade(judges.contradictions)
    return second if contradictions.passed else contradictions


@dataclass
class GeneralQuestionResult:
    """Outcome of one K-run conversation for a general question."""

    conversation_id: str
    actual_output: str
    passed: bool
    llm_judge_score: float
    reasoning: str
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    timings: PhaseTimings = field(default_factory=PhaseTimings)
    # Set when the judge returned something unreadable for THIS run. Such a run is
    # excluded from pass@K and from Langfuse scoring rather than counted as a failure:
    # scoring it 0 would publish a verdict the judge never gave.
    judge_error: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # This run's own wall time, from just before its chat call to the end of its scoring.
    run_latency_s: float = 0.0


@dataclass
class AgenticGeneralQuestionSummary:
    """Aggregated outcome of K runs for a general question evaluation."""

    run_results: list[GeneralQuestionResult]
    pass_at_k: bool
    pass_power_k: bool
    best: GeneralQuestionResult

    @property
    def scored_run_results(self) -> list[GeneralQuestionResult]:
        """The runs the judge actually graded -- the only ones pass@K may consider."""
        return [r for r in self.run_results if r.judge_error is None]

    @property
    def judge_errors(self) -> list[str]:
        """One message per run the judge could not grade."""
        return [r.judge_error for r in self.run_results if r.judge_error is not None]


def render_for_judge(chat_result: ChatResult, charts: ChartValues, titles: ObjectTitles) -> str:
    """What the user sees of the turn as text: the reply, one line per chart under it, references as titles.

    A chart's rows are the ones the agent read when it executed that chart in the turn, else the eval
    executes it, in a workspace with AI on data on only. A chart the agent's failed tool call left behind
    (``ADHOC_VIZ_ID``) is never shown to the user, so it is left out.
    """
    chunks = [render_answer_text(chat_result)]
    objects = chat_result.created_visualizations.objects if chat_result.created_visualizations else []
    for viz in objects:
        if viz.id == ADHOC_VIZ_ID:
            continue
        reading = agent_reading(viz, chat_result.tool_call_events) or charts.read(viz)
        chunks.append(render_visualization(viz, reading))
    return titles.resolve("\n\n".join(chunk for chunk in chunks if chunk))


def _run_single_general_question(
    client: ChatClient,
    judges: GeneralQuestionJudges,
    charts: ChartValues,
    titles: ObjectTitles,
    conversation_id: str,
    question: str,
    expected_output: str,
) -> GeneralQuestionResult:
    item_started = time.monotonic()
    agent_started = time.monotonic()
    chat_result = client.send_message(conversation_id, question)
    agent_elapsed = time.monotonic() - agent_started
    actual_output = render_for_judge(chat_result, charts, titles)
    log_timer(
        f"[timer] general_question {conversation_id} GoodData response complete after "
        f"{agent_elapsed:.2f}s; waiting for {judges.strict.model} judge"
    )

    judge_started = time.monotonic()
    verdict = grade_general_question(
        judges, input=question, expected_output=expected_output, actual_output=actual_output
    )
    judge_elapsed = time.monotonic() - judge_started
    total_elapsed = time.monotonic() - item_started
    log_timer(
        f"[timer] general_question {conversation_id} {judges.strict.model} judge complete after "
        f"{judge_elapsed:.2f}s; item total {total_elapsed:.2f}s"
    )
    return GeneralQuestionResult(
        conversation_id=conversation_id,
        actual_output=actual_output,
        passed=verdict.passed,
        llm_judge_score=1.0 if verdict.passed else 0.0,
        reasoning=verdict.reasoning,
        reasoning_steps=list(chat_result.reasoning_steps or []),
        response_id=chat_result.response_id,
        # Derived from the elapsed values the [timer] lines above already computed, so
        # recording them adds no extra clock reads. Recorded on the unscored path too: the
        # agent still answered, and that measurement is the one worth keeping.
        timings=PhaseTimings(agent_s=agent_elapsed, judge_s=judge_elapsed),
        judge_error=verdict.error,
        tool_call_events=list(chat_result.tool_call_events or []),
        reasoning_step_events=list(chat_result.reasoning_step_events or []),
        # The whole run from the chat call to the end of scoring, less the time spent reading
        # the charts for the judge: that is the eval's own work, not the agent's or the judge's.
        run_latency_s=total_elapsed - (judge_started - agent_started - agent_elapsed),
    )


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    require_expectation(item)


def run_agentic_general_question(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: str,
    k: int = _DEFAULT_K,
    initial_conversation_id: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    agent_id: str | None = None,
    user_context: dict | None = None,
    document_format: DocumentFormat | None = None,
) -> AgenticGeneralQuestionSummary:
    """Run the general-question agentic evaluation K times and return a summary.

    ``document_format`` is sent on every turn of every run, see ``ChatClient``: a question about
    the document open in ``user_context`` needs the format that document is in. None leaves it to
    the server's ``enablePublisherV2`` feature flag.

    Raises:
        ValueError: ``document_format`` is not a format gen-ai accepts. Raised before any chat request.
    """
    document_format = normalize_document_format(document_format)
    run_results: list[GeneralQuestionResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
        document_format=document_format,
    )
    judges = general_question_judges()
    charts = ChartValues(host, token, workspace_id)
    titles = ObjectTitles(host, token, workspace_id)

    try:
        conv_id_0 = initial_conversation_id if initial_conversation_id is not None else client.create_conversation()
        try:
            run_results.append(
                _run_single_general_question(client, judges, charts, titles, conv_id_0, question, expected_output)
            )
        finally:
            if initial_conversation_id is None:
                client.delete_conversation(conv_id_0)

        for _ in range(1, k):
            conv_id = client.create_conversation()
            try:
                run_results.append(
                    _run_single_general_question(client, judges, charts, titles, conv_id, question, expected_output)
                )
            finally:
                client.delete_conversation(conv_id)
    finally:
        client.close()
        charts.close()
        titles.close()

    # The two aggregates treat an ungraded run differently, on purpose. pass@K asks "did
    # any run pass", which an ungraded run cannot change, so it is excluded. pass^K claims
    # every run passed, which one ungraded run leaves unverified, so it is False. With
    # nothing graded at all there is no verdict either way and this raises.
    scored = [r for r in run_results if r.judge_error is None]
    pass_at_k = any(r.passed for r in scored)
    pass_power_k = len(scored) == len(run_results) and bool(scored) and all(r.passed for r in scored)
    best = max(scored or run_results, key=lambda r: r.llm_judge_score)
    return AgenticGeneralQuestionSummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class GeneralQuestionAssertionError(AgenticAssertionError):
    """Raised when a general-question evaluation fails."""


def _attach_diagnostics(
    error: AgenticAssertionError | JudgeResponseError,
    best: GeneralQuestionResult,
    detail: dict,
    failed_runs: list[dict],
    runs_passed: int,
    runs_effective: int,
    run_latencies_s: list[float],
    best_run_latency_s: float | None,
) -> None:
    """Hang the report payload on a raised error, whichever error it is.

    Both exits carry the same payload: the gate failure below, and the all-ungraded
    JudgeResponseError above. They differ only in what the runner does with it -- the
    second also marks the item errored -- so the attributes are set in one place.
    """
    error.reasoning_steps = best.reasoning_steps
    error.conversation_id = best.conversation_id
    error.response_id = best.response_id
    error.detail = detail
    error.runs_passed = runs_passed
    error.runs_effective = runs_effective
    error.failed_runs = failed_runs
    error.run_latencies_s = run_latencies_s
    error.best_run_latency_s = best_run_latency_s


def _run_detail(run: GeneralQuestionResult) -> dict:
    """The diagnostic fields for ONE run, shared by the best run and every failing one.

    Extracted so a failing run is described by exactly the same keys as the winning run --
    the two were worth comparing side by side, which they are not if only one of them
    carries the judge's reasoning.
    """
    return {
        "judge_passed": run.passed,
        "judge_reasoning": run.reasoning,
        "actual_output": run.actual_output,
        "latency_breakdown": build_latency_breakdown(run.tool_call_events, run.reasoning_step_events),
    }


def _failed_checks(run: GeneralQuestionResult) -> list[dict]:
    """The judge's verdict on a run it failed, with its reasoning. A run it could not grade has no verdict."""
    return judge_failed_checks(
        "general_question_pass", passed=run.passed, judge_error=run.judge_error, reasoning=run.reasoning
    )


def evaluate_agentic_general_question(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: str,
    k: int = _DEFAULT_K,
    initial_conversation_id: str | None = None,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "general_question",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
    document_format: DocumentFormat | None = None,
    gate: EvalGate = DEFAULT_GATE,
) -> AgenticEvalOutcome:
    """Run general-question evaluation, log to Langfuse, and raise GeneralQuestionAssertionError on failure.

    Returns the best run's outcome (reasoning_steps, conversation_id, response_id) as an
    AgenticEvalOutcome on success; on failure the same three values are attached to the
    raised exception as ``.reasoning_steps``/``.conversation_id``/``.response_id``.

    ``document_format`` (``aac-v1``/``aac-v2``) asks gen-ai for that document content format
    on every turn and is recorded as ``document_format`` in the dataset-run metadata; None
    leaves it to the server's ``enablePublisherV2`` feature flag.

    Raises:
        ValueError: ``document_format`` is not a format gen-ai accepts. Raised before any request.
    """
    document_format = normalize_document_format(document_format)
    if document_format is not None:
        run_metadata_extra = {**(run_metadata_extra or {}), "document_format": document_format}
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
        summary = run_agentic_general_question(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=question,
            expected_output=expected_output,
            k=k,
            initial_conversation_id=initial_conversation_id,
            reasoning_effort=reasoning_effort,
            agent_id=agent_id,
            user_context=user_context,
            document_format=document_format,
        )

    # Before the Langfuse scores, so a run the harness failed gets its marker there too.
    run_labels = label_runs(summary.run_results, passed=lambda r: r.judge_error is None and r.passed)

    if langfuse is not None and dataset_item_id:
        # Pinned on the calling thread: a deferred poll must not widen its query window.
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(summary.run_results), gate=gate)

            for run_idx, run in enumerate(summary.run_results):
                if run.judge_error is not None:
                    # No verdict for this run: float(run.passed) would write a 0 the judge
                    # never returned.
                    mark_unscored_run(ctx, run_idx, run.conversation_id, run_labels.error_label(run_idx))
                    continue
                pt = ctx.trace(run.conversation_id)
                with ctx.observe(
                    pt, run_idx, conversation_id=run.conversation_id, output={"general_question_pass": run.passed}
                ) as tid:
                    ctx.score(tid, name="general_question_pass", value=float(run.passed), data_type="BOOLEAN")
                    ctx.score(tid, name="llm_judge_score", value=run.llm_judge_score, data_type="NUMERIC")
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks={"general_question_pass": run.passed},
                        latency_sec=pt.latency if pt else None,
                        cost_usd=pt.total_cost if pt else None,
                    )

        # Before the pass@K raise: a failing item's scores are the ones worth having.
        submit_trace_scoring(
            submit_trace_link,
            identity,
            langfuse=langfuse,
            dataset_item_id=dataset_item_id,
            # An ungraded run is read only when it joined: its root still has to be exported.
            conversation_ids=conversations_to_link(
                [r.conversation_id for r in summary.scored_run_results],
                [r.conversation_id for r in summary.run_results if r.judge_error is not None],
            ),
            window_start=window_start,
            window_end=window_end,
            suffix_runs=k > 1,
            write_scores=_write_scores,
            scope=scope,
            item_input=question,
        )

    item_timings = sum_timings([r.timings for r in summary.run_results])
    unscored = summary.judge_errors

    # Computed BEFORE the all-ungraded raise below, not after. An item whose every run went
    # ungraded is the one where these matter most -- the judge broke, and the conversation
    # ids are what someone needs to go read what the agent actually said -- but the raise
    # used to happen first, so the runner caught a bare error and reported runs=0 with no
    # records at all. `summary.best` already falls back to the unscored runs, and
    # `runs_passed` is then 0, so nothing here needs a graded run to exist.
    runs_passed = sum(1 for r in summary.scored_run_results if r.passed)
    runs_effective = len(summary.run_results)
    run_latencies_s = [r.run_latency_s for r in summary.run_results]

    best = summary.best
    detail = agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        judge_passed=best.passed,
        judge_reasoning=best.reasoning,
        actual_output=best.actual_output,
        # Only present when it happened, so the usual JSON shape is unchanged. A
        # pass@K computed over fewer runs than --runs asked for is a weaker result and
        # the report has to say so.
        **({"unscored_runs": len(unscored), "judge_errors": unscored} if unscored else {}),
    )
    # An ungraded run has no verdict, so `r.passed` is not a claim about it: its label is not
    # PASS, so it is recorded with its judge_error rather than silently dropped.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_run_detail,
        failed_checks=_failed_checks,
    )

    if not summary.scored_run_results:
        # Not one run produced a readable verdict, so this item has no result -- an error,
        # not K failures. Raised after the trace link is queued so whatever the agent did
        # is still linked, and carrying the timings so the runner can report what the item
        # cost before it became unevaluable.
        error = JudgeResponseError(
            f"judge returned no readable verdict for any of the {len(summary.run_results)} run(s): "
            + " | ".join(unscored)
        )
        _attach_diagnostics(
            error, best, detail, failed_runs, runs_passed, runs_effective, run_latencies_s, run_latency_s(best.timings)
        )
        error.timings = item_timings
        attach_labels(error, run_labels, gate)
        raise error

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs, len(unscored))
        raise_agentic_failure(
            GeneralQuestionAssertionError,
            f"General question assertion failed. {gate_note} passed={best.passed}. Reasoning: {best.reasoning}",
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
            best_run_latency_s=run_latency_s(best.timings),
            timings=item_timings,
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
        best_run_latency_s=run_latency_s(best.timings),
        timings=item_timings,
    )
