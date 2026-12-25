# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic KDA (Key Driver Analysis)-skill evaluation runner."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from gooddata_eval.core._expectation import is_exact_string, require_object_type
from gooddata_eval.core.agentic._clarification import read_first_reply
from gooddata_eval.core.agentic._conversation_context import asks_in_text
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import FailedCheck, failed_check_records, failed_checks_from
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._kda_answer import (
    check_answer_grounded,
    render_actions,
    suggested_actions,
    suggestions_from_turn,
)
from gooddata_eval.core.agentic._kda_expectation import (
    KDA_BEHAVIOUR_SCORES,
    KDA_FIELD_SCORES,
    KdaExpectation,
    KdaFieldResult,
    check_kda_fields,
    parse_kda_expectation,
)
from gooddata_eval.core.agentic._object_titles import ObjectTitles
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
from gooddata_eval.core.agentic.metric_skill import _judge_provider_errors
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient, ChatError
from gooddata_eval.core.config import JUDGE_MODEL_ENV_VAR, ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict, LLMJudge, score_run
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    DatasetItem,
    LoopExit,
    ReasoningStepEvent,
    ToolCallEvent,
    build_latency_breakdown,
    shift_and_index_events,
)

_log = logging.getLogger(__name__)

__all__ = [
    "KDA_BEHAVIOUR_SCORES",
    "KDA_FIELD_SCORES",
    "AgenticKdaSummary",
    "KdaEvaluation",
    "KdaRunResult",
    "KdaSkillAssertionError",
    "evaluate_agentic_kda_skill",
    "run_agentic_kda_skill",
]

_DEFAULT_K = 1
# Disambiguation safety net only (create+execute always run together in the same turn) --
# 3 real questions' worth (metric, period, +1 slack) since a simulated reply is now sent on
# every non-final turn (see run_agentic_kda_skill), not just ones classified as a question.
_DEFAULT_MAX_ITERATIONS = 4
_RUBRIC_STEPS = [
    "EXPECTED OUTPUT states the criteria the assistant's behaviour must meet.",
    "ACTUAL OUTPUT holds the conversation, user and assistant turns in order.",
    "Pass only when the assistant's replies meet every criterion. Fail when any reply breaks one.",
]
# The suggestion judge when GD_EVAL_JUDGE_MODEL is not set. It applies four rules to every action, and gpt-4o,
# the default judge, applied them unevenly: the same vague action passed one run and failed the next.
_SUGGESTION_JUDGE_MODEL = "gpt-5.2"
_SUGGESTION_STEPS = [
    "EXPECTED OUTPUT states what makes a suggested action fail.",
    "ACTUAL OUTPUT holds the conversation, user and assistant turns in order, then the SUGGESTED ACTIONS "
    "offered after the last answer.",
    "Fail when any suggested action clearly breaks a rule. Pass otherwise, also when an action could be worded better.",
]
# The suggestion rules of the KDA skill prompt and of the agent's general suggestion rules, which a KDA
# answer may also follow, as the four failures they guard against: off topic, generic, a period overridden,
# not standalone.
# Any action type those rules allow passes; a count is not required.
_SUGGESTION_RUBRIC = """\
The assistant ran a key driver analysis and offered the SUGGESTED ACTIONS below. An action fails only when it clearly does one of these:
1. Off topic: it is about a metric, driver or scope the last assistant answer does not discuss. Only the last answer counts: a driver that only an earlier answer named is off topic (the last answer analyses Training hours, and the action breaks down Sick Leave, a driver of an earlier answer about Total hours). A driver the last answer names, a dimension of the same metric, a closely related metric, and a comparison of the same metric are on topic.
2. Generic: it names nothing to act on, such as "Break it down further", "Explore more" or "Compare with a different period" without naming one. An action that names the metric, a driver, a dimension or a period is concrete; it need not name all of them, and a short name the answer used ("sales", "West") is fine.
3. Period overridden: it moves the analysis to an unrelated analysed period (the user asked about Q1 2025 and the action analyses Q4 2025), or puts an arbitrary short window such as "last 30 days" or "past few weeks" on a question about specific periods. Comparing the analysed period with another one (year over year, a different reference period), and showing a driver's trend over time, are allowed.
4. Not standalone: its query points back to the chat with a word such as "that", "it" or "this" in place of what it acts on ("Break that down by region", "Compare it with last year"). An action that names its metric or subject and a period stands on its own, even when it leaves out the reference period.

An object written as "<title> (<type>/<id>)" is a valid reference to that workspace object; "[unknown <type>: <id>]" names an object the workspace does not have. Name each action that fails and the rule it breaks."""


def _hint_source(expected_output: dict) -> dict:
    """The fields the simulated user answers from: the item's own, or with ``any_of`` its first option.

    One whole option, so the measure, date attribute and periods it names form an answer the
    field checks accept. Values mixed from two options might match neither.
    """
    options = expected_output.get("any_of")
    if isinstance(options, list) and options and isinstance(options[0], dict):
        return {**expected_output, **options[0]}
    return expected_output


def _build_period_hint(expected_output: dict) -> str | None:
    """Build a period hint from whichever of expected_output's Date Attribute/Analyzed
    Period/Reference Period are present -- a question about only one of them (e.g. "which
    date dimension?") must still get an answerable hint, not None just because the other
    two are absent.
    """
    date_attr = expected_output.get("Date Attribute")
    analyzed = expected_output.get("Analyzed Period")
    reference_period = expected_output.get("Reference Period")
    if not (date_attr or analyzed or reference_period):
        return None
    parts = []
    if date_attr:
        parts.append(str(date_attr))
    if analyzed and reference_period:
        parts.append(f"comparing {analyzed} to {reference_period}")
    elif analyzed:
        parts.append(f"period {analyzed}")
    elif reference_period:
        parts.append(f"compared to {reference_period}")
    return ", ".join(parts)


def _build_clarification_prompt(
    agent_message: str, measure_candidates: dict | list[dict] | None, period_hint: str | None
) -> str:
    """Build the simulated-user prompt, referencing only whatever candidates/period-hint
    are actually usable -- an empty/None candidate must drop the "acceptable metric/fact"
    clause entirely rather than assert a literal "None" as if it were a real option.
    """
    candidates = [
        c for c in (measure_candidates if isinstance(measure_candidates, list) else [measure_candidates]) if c
    ]
    reference = ""
    if candidates:
        candidate_desc = "; or ".join(
            f"{c.get('type')} '{c.get('id')}'" + (f" (aggregation {c['aggregation']})" if c.get("aggregation") else "")
            for c in candidates
        )
        reference = f"an acceptable metric/fact is {candidate_desc}"
    if period_hint:
        reference = (
            f"{reference}; the intended time period is {period_hint}"
            if reference
            else f"the intended time period is {period_hint}"
        )
    return (
        f"You are simulating a user in a conversation with a BI assistant that runs key driver "
        f"analysis. The assistant asked: '{agent_message}'. "
        + (f"For reference, {reference}. " if reference else "")
        + "Reply briefly as the user, answering whichever of those the assistant actually asked about."
    )


def generate_simulated_kda_response(
    agent_message: str,
    measure_candidates: dict | list[dict] | None,
    period_hint: str | None = None,
) -> str:
    """Generate a user reply to keep the KDA-skill conversation going (gpt-4o-mini).

    Called on any turn that didn't trigger KDA, whatever the agent's response actually
    said -- most often a clarifying question about the measure, the period, or both, so
    both are given as reference and the reply answers whichever was actually asked.
    Scope only needs KDA to trigger, not the resulting measure/period to be exactly
    right. Always OpenAI regardless of the combo's own provider -- this is
    test-harness plumbing, not the system under test.
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("openai package is required for generate_simulated_kda_response") from exc

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise OSError("OPENAI_API_KEY environment variable is not set")

    client = OpenAI(api_key=api_key)
    prompt = _build_clarification_prompt(agent_message, measure_candidates, period_hint)
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=150,
        temperature=0,
        timeout=30,
    )
    return response.choices[0].message.content or "Please proceed with either option."


def _extract_kda_calls(tool_call_events: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """Return (create_args, execute_result) for the LAST create/execute pair in this turn's
    tool calls -- not the last create and last execute picked independently. A new create
    call clears any earlier execute_result -- it belongs to the create it followed, not to
    this one.

    An execute names the spec it runs by ``kda_ref``, so it is paired with the create that
    returned that ref, even when another create came between them. Once the turn's creates
    returned refs, an execute naming any other ref, or no string ref, is ignored: its result
    belongs to no arguments the run can score. Only a create that carried no result at all
    lets the next execute pair without a ref. A create the tool rejected does not replace an
    analysis that already ran. Create arguments that are not a JSON object count as empty
    arguments; an execute whose arguments or result are not a JSON object is no execution.
    """
    created: dict[str, dict] = {}
    create_args: dict | None = None
    execute_result: dict | None = None
    pairs_without_ref = False
    for tc in tool_call_events:
        if tc.function_name == "create_key_driver_analysis":
            args = _json_object(tc.parsed_arguments()) or {}
            result = _json_object(tc.parsed_result())
            if result is not None and result.get("success") is True and isinstance(result.get("kda_ref"), str):
                created[result["kda_ref"]] = args
            if result is not None and result.get("success") is False and execute_result is not None:
                continue
            create_args = args
            execute_result = None
            pairs_without_ref = not tc.result
        elif tc.function_name == "execute_key_driver_analysis" and tc.result:
            execute_args = _json_object(tc.parsed_arguments())
            ref = execute_args.get("kda_ref") if execute_args is not None else None
            if created:
                if not isinstance(ref, str) or ref not in created:
                    continue
                create_args = created[ref]
            elif not pairs_without_ref or execute_args is None:
                continue
            execute_result = _json_object(tc.parsed_result())
    return create_args, execute_result


def _json_object(value: Any) -> dict | None:
    """``value`` when the tool call carried a JSON object, else None. A model can send any JSON."""
    return value if isinstance(value, dict) else None


@dataclass
class KdaEvaluation:
    """Evaluation scores for a single KDA-skill run.

    Every run is checked for completion: the tool chain triggers, executes successfully, and
    the chat turn ends cleanly with a non-empty response (``turn_completed`` requires both
    gen-ai's stream-ended signal and a non-empty ``text_response`` -- a stream that ends
    cleanly but delivers nothing to the user isn't a completed turn either).

    An item with ``check_fields: true`` also gates on ``fields``: the measure, date attribute,
    periods, non-date filters and summary of the create call and its execution. ``fields`` is
    None when the item does not opt in or the run never called create.

    ``behaviour`` holds the checks of the item's behaviour keys, by score name without the
    ``kda_`` prefix, and ``behaviour_detail`` what each one compared. An item with
    ``expect_no_create`` gates on ``not_created`` in place of triggered, executed and success.

    ``unscored`` names the behaviour checks the harness could not grade (the judge gave no
    verdict, the conversation could not be read). They read False, and ``harness_error`` says why.
    """

    triggered: bool
    executed: bool
    success: bool
    turn_completed: bool
    disambiguated: bool = False
    fields: KdaFieldResult | None = None
    expect_no_create: bool = False
    behaviour: dict[str, bool] = field(default_factory=dict)
    behaviour_detail: dict[str, Any] = field(default_factory=dict)
    unscored: tuple[str, ...] = ()
    harness_error: str | None = None

    @property
    def completion_checks(self) -> dict[str, bool]:
        """The completion checks the item gates on: ``expect_no_create`` drops the three it rules out."""
        if self.expect_no_create:
            return {"turn_completed": self.turn_completed}
        return {
            "triggered": self.triggered,
            "executed": self.executed,
            "success": self.success,
            "turn_completed": self.turn_completed,
        }

    @property
    def strict_checks(self) -> dict[str, bool]:
        """Every check strict_pass requires, by name."""
        checks = dict(self.completion_checks)
        if self.fields is not None:
            checks.update({f"{name}_correct": ok for name, ok in self.fields.checks.items()})
        checks.update(self.behaviour)
        return checks

    @property
    def strict_pass(self) -> bool:
        return all(self.strict_checks.values())


@dataclass
class KdaRunResult:
    """Outcome of one run (one conversation, up to max_iterations messages) for a KDA case."""

    conversation_id: str
    evaluation: KdaEvaluation
    actual_create_args: dict | None
    actual_execute_result: dict | None
    # Wall-clock time of the turn that called create (None if create never happened) --
    # not any earlier disambiguation turn. See run_agentic_kda_skill's _run_once.
    turn_wall_clock_sec: float | None = None
    total_turns: int = 0
    total_steps: int = 0
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # Why the simulated-user loop stopped -- see LoopExit. `triggered=False` alone cannot
    # separate a refusal from a run that hit max_iterations while still on track.
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED
    turns_used: int = 0
    # This run's own wall time, across all its turns -- mirrors the single-shot
    # path's best_run_latency_s (see core/runner.py's _run_one_item). Distinct from
    # turn_wall_clock_sec above, which is only the final create-triggering turn.
    run_latency_s: float = 0.0


@dataclass
class AgenticKdaSummary:
    """Aggregated outcome of K runs for a KDA case."""

    run_results: list[KdaRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: KdaRunResult


def _evaluate_run(
    create_args: dict | None,
    execute_result: dict | None,
    turn_completed: bool,
    disambiguated: bool = False,
    spec: KdaExpectation | None = None,
    behaviour: _BehaviourResult | None = None,
) -> KdaEvaluation:
    triggered = create_args is not None
    executed = execute_result is not None
    success = executed and execute_result.get("success") is True
    result = behaviour or _BehaviourResult()
    return KdaEvaluation(
        triggered=triggered,
        executed=executed,
        success=success,
        turn_completed=turn_completed,
        disambiguated=disambiguated,
        fields=check_kda_fields(spec, create_args, execute_result) if spec is not None else None,
        expect_no_create=spec is not None and spec.expect_no_create,
        behaviour={name: ok for name, (ok, _) in result.checks.items()},
        behaviour_detail={name: detail for name, (_, detail) in result.checks.items()},
        unscored=tuple(result.unscored),
        harness_error="; ".join(result.harness_errors) or None,
    )


@dataclass
class _BehaviourResult:
    """The behaviour checks of one run: each with what it compared, and those the harness could not grade."""

    checks: dict[str, tuple[bool, Any]] = field(default_factory=dict)
    unscored: list[str] = field(default_factory=list)
    harness_errors: list[str] = field(default_factory=list)

    def unscored_check(self, name: str, reason: str) -> None:
        self.checks[name] = (False, {"harness_error": reason})
        self.unscored.append(name)
        self.harness_errors.append(f"{name}: {reason}")


def _ran_analysis(events: list[ToolCallEvent]) -> bool:
    """Whether any create or execute call in ``events`` succeeded."""
    names = ("create_key_driver_analysis", "execute_key_driver_analysis")
    return any(
        tc.function_name in names and (_json_object(tc.parsed_result()) or {}).get("success") is True for tc in events
    )


def _only_rejected(events: list[ToolCallEvent]) -> bool:
    """Whether ``events`` hold a create the tool answered without success, and none it accepted.

    A create with no result at all is neither: the turn was cut off, not answered.
    """
    answered = [tc for tc in events if tc.function_name == "create_key_driver_analysis" and tc.result]
    accepted = [tc for tc in answered if (_json_object(tc.parsed_result()) or {}).get("success") is True]
    return bool(answered) and not accepted


def _created(events: list[ToolCallEvent]) -> bool:
    """Whether a create call in ``events`` succeeded."""
    return any(
        tc.function_name == "create_key_driver_analysis"
        and (_json_object(tc.parsed_result()) or {}).get("success") is True
        for tc in events
    )


def _judge(judge: LLMJudge, rubric: str, question: str, transcript: list[tuple[str, str]]) -> JudgeVerdict:
    conversation = "\n\n".join(f"{role}: {text}" for role, text in transcript)
    try:
        return score_run(judge, input=question, expected_output=rubric, actual_output=conversation)
    except _judge_provider_errors() as exc:
        return JudgeVerdict(passed=False, reasoning="", error=f"{type(exc).__name__}: {exc}")


def _behaviour_checks(
    spec: KdaExpectation,
    *,
    judge: LLMJudge | None,
    suggestion_judge: LLMJudge | None,
    resolve: Callable[[str], str],
    question: str,
    turns: list[ChatResult],
    texts: list[str],
    transcript: list[tuple[str, str]],
    events: list[ToolCallEvent],
    asked_turn: int,
    scored_turn: int | None,
    execute_result: dict | None,
    answered: bool,
    read_suggestions: Callable[[int], Any],
) -> _BehaviourResult:
    """The checks of the item's behaviour keys, each with what it compared.

    ``asked_turn`` is the index of the turn that asked for the analysis: the last scripted one.
    ``scored_turn`` is the index of the turn whose analysis is scored, None when no turn ran one.
    The answer and suggestion checks read that turn alone: an earlier clarification may name a
    driver the analysis answer does not. The judges read the conversation with ``resolve`` applied,
    which writes object references out as their titles.
    """
    result = _BehaviourResult()
    checks = result.checks
    if spec.expect_no_create:
        # A run whose chat failed before any complete answer proves no refusal.
        ran = _ran_analysis(events)
        checks["not_created"] = (answered and not ran, {"analysis_ran": ran, "answered": answered})
    if spec.expect_clarification is False:
        created = asked_turn < len(turns) and _created(turns[asked_turn].tool_call_events or [])
        checks["first_turn"] = (created, {"turn": asked_turn + 1, "created": created})
    if spec.expect_clarification is True:
        first = turns[0] if turns else None
        asked = first is not None and read_first_reply(first, asked_in_text=asks_in_text(first, texts[0])).asked
        created = first is not None and _created(first.tool_call_events or [])
        checks["clarified"] = (asked and not created, {"asked": asked, "created_in_first_turn": created})
    resolved: list[tuple[str, str]] = []

    def _resolved() -> list[tuple[str, str]]:
        # Looked up only when a judge reads it: each reference costs a metadata request.
        if not resolved:
            resolved.extend((role, resolve(text) if role == "Assistant" else text) for role, text in transcript)
        return resolved

    if spec.rubric and judge is not None:
        verdict = _judge(judge, spec.rubric, question, _resolved())
        if verdict.error is not None:
            result.unscored_check("rubric", f"judge gave no verdict: {verdict.error}")
        else:
            checks["rubric"] = (verdict.passed, {"reasoning": verdict.reasoning})
    answer = texts[scored_turn] if scored_turn is not None and scored_turn < len(texts) else ""
    if spec.check_answer:
        checks["answer_grounded"] = check_answer_grounded(execute_result, answer)
    if spec.check_suggestions and suggestion_judge is not None:
        _check_suggestions(
            result, suggestion_judge, question, _resolved, scored_turn, execute_result, read_suggestions, resolve
        )
    return result


def _check_suggestions(
    result: _BehaviourResult,
    judge: LLMJudge,
    question: str,
    transcript: Callable[[], list[tuple[str, str]]],
    scored_turn: int | None,
    execute_result: dict | None,
    read_suggestions: Callable[[int], Any],
    resolve: Callable[[str], str],
) -> None:
    """Whether every action suggested after the analysis meets the KDA suggestion rules.

    No analysis fails; no actions pass: suggestions are optional. The judge reads the whole conversation,
    so an action that reuses an earlier turn's drivers can be told from one about this answer.
    """
    if not (isinstance(execute_result, dict) and execute_result.get("success") is True):
        result.checks["suggestions"] = (False, {"reason": "no analysis ran"})
        return
    try:
        actions = suggested_actions(read_suggestions(scored_turn) if scored_turn is not None else None)
    except (httpx.HTTPError, ValueError) as exc:
        result.unscored_check("suggestions", f"{type(exc).__name__}: {exc}")
        return
    if not actions:
        result.checks["suggestions"] = (True, {"actions": []})
        return
    listed = resolve(render_actions(actions))
    verdict = _judge(judge, _SUGGESTION_RUBRIC, question, [*transcript(), ("SUGGESTED ACTIONS", listed)])
    if verdict.error is not None:
        result.unscored_check("suggestions", f"judge gave no verdict: {verdict.error}")
        return
    result.checks["suggestions"] = (verdict.passed, {"actions": actions, "reasoning": verdict.reasoning})


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    expected = require_object_type(item)
    parse_kda_expectation(expected)
    measures = expected.get("Measure")
    # The simulated user names these when the agent asks back, also when no field is checked.
    for measure in measures if isinstance(measures, list) else [measures]:
        if measure and not (
            isinstance(measure, dict) and is_exact_string(measure.get("id")) and is_exact_string(measure.get("type"))
        ):
            raise ValueError(f"Measure must be an object with an id and a type, or a list of them, got {measure!r}")


def run_agentic_kda_skill(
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
) -> AgenticKdaSummary:
    """Run the KDA-skill agentic evaluation K times and return a summary.

    Each run is normally one message, one turn -- create and execute are always called
    together in the same turn (the skill's own system prompt: "NO confirmation needed").
    A run only extends past turn 1, up to ``max_iterations``, when the agent's response
    has no create call and isn't empty; a simulated user reply is then always sent, with
    no attempt to classify whether the text was actually asking for input (matching
    visualization.py/alert_skill.py's own break conditions) -- missing a genuine
    clarifying question hard-fails the run, while sending one after an unrecognized final
    answer only costs one harmless extra turn, so the asymmetry favors never guessing.

    An item with ``user_replies`` sends them after the question, one per turn, whatever the
    agent did. The analysis is scored from the last scripted turn on, and the simulated user
    takes over only after it, and ``max_iterations`` counts from the last scripted turn. An item
    with ``expect_no_create`` gets no simulated reply.

    A turn whose every create the tool rejected, with no analysis run, does not end the run: the
    agent may ask how to go on, and the simulated user answers. A later turn that runs the analysis
    is the one scored.

    Raises:
        ValueError: The item is malformed. Raised before any request.
        ImportError, OSError: The item has a rubric or ``check_suggestions`` and the LLM judge cannot be built.
    """
    if k < 1:
        # k=0 or negative would otherwise silently run once, indistinguishable from k=1.
        raise ValueError(f"k must be >= 1, got {k}")
    spec = parse_kda_expectation(expected_output)
    # Built before the first request: a missing judge is a setup error, not one to find after every run.
    judge = LLMJudge(_RUBRIC_STEPS) if spec.rubric else None
    suggestion_judge = (
        LLMJudge(_SUGGESTION_STEPS, model=os.environ.get(JUDGE_MODEL_ENV_VAR, "").strip() or _SUGGESTION_JUDGE_MODEL)
        if spec.check_suggestions
        else None
    )
    titles = ObjectTitles(host, token, workspace_id)
    scripted = [question, *spec.user_replies]
    asked_turn = len(scripted) - 1
    # max_iterations counts from the last scripted turn, as it counts from the question without replies.
    budget = asked_turn + max_iterations
    run_results: list[KdaRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )

    def _run_once(conv_id: str) -> KdaRunResult:
        run_started = time.monotonic()
        create_args: dict | None = None
        execute_result: dict | None = None
        turn_wall_clock_sec: float | None = None
        turn_completed = False
        disambiguated = False
        current_question = question
        reasoning_steps: list[str] = []
        response_id: str | None = None
        all_tool_call_events: list[ToolCallEvent] = []
        all_reasoning_step_events: list[ReasoningStepEvent] = []
        turn_results: list[ChatResult] = []
        texts: list[str] = []
        scored_turn: int | None = None
        transcript: list[tuple[str, str]] = []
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

        # Defaults to BUDGET_EXHAUSTED: every other exit assigns explicitly, so a loop that
        # simply runs out of range() is labelled correctly with no trailing else.
        exit_reason = LoopExit.BUDGET_EXHAUSTED
        turns_used = 0
        turns = 0
        steps = 0

        run_started = time.monotonic()
        for iteration in range(budget):
            turns_used = iteration + 1
            scored = iteration >= asked_turn
            if iteration < len(scripted):
                current_question = scripted[iteration]
            transcript.append(("User", current_question))
            try:
                chat_result = client.send_message(conv_id, current_question)
            except (ChatError, httpx.HTTPError) as exc:
                # Narrow on purpose. A bare `except Exception` here also swallowed bugs in
                # this package -- a TypeError in the accumulator came back as a tidy failed
                # run with exit_reason=CHAT_ERROR, indistinguishable from a real GoodData
                # fault. ChatError covers what ChatClient raises deliberately; httpx.HTTPError
                # covers the transport faults it re-raises untouched mid-stream
                # (RemoteProtocolError, ReadError). Anything else is ours and should surface.
                _log.warning("KDA send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                    if scored:
                        partial_create, partial_execute = _extract_kda_calls(partial.tool_call_events or [])
                        # A turn cut off before any create keeps the create an earlier turn had rejected.
                        if partial_create is not None:
                            create_args, execute_result = partial_create, partial_execute
                            turn_wall_clock_sec = partial.turn_wall_clock_sec
                            scored_turn = iteration
                turn_completed = False
                exit_reason = chat_failure_exit(exc)
                break
            turns += 1
            steps += chat_result.reasoning_step_count
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            _accumulate(chat_result)
            response_text = render_answer_text(chat_result)
            turn_results.append(chat_result)
            texts.append(response_text)
            transcript.append(("Assistant", response_text))
            turn_completed = chat_result.stream_ended and bool(response_text)
            if not scored:
                # A scripted turn before the last one: the next scripted message goes out whatever it did.
                if not response_text:
                    exit_reason = LoopExit.AGENT_SILENT
                    break
                continue
            turn_create, turn_execute = _extract_kda_calls(chat_result.tool_call_events or [])
            if turn_create is not None:
                # This turn's own time -- the turn that called create, not any earlier
                # disambiguation turn or the simulated-reply generation. create and execute
                # are always called together in the same turn (or not at all), so this is
                # final either way -- execute_result may still be None (e.g. the skill's
                # execute tool isn't available at all when data-sharing is off for the org).
                create_args, execute_result = turn_create, turn_execute
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                scored_turn = iteration
                if turn_execute is not None or not _only_rejected(chat_result.tool_call_events or []):
                    exit_reason = LoopExit.SUCCESS
                    break
            if not response_text:
                exit_reason = LoopExit.AGENT_SILENT
                break
            if spec.expect_no_create:
                # The answer without an analysis is the goal; a simulated reply would only push for one.
                exit_reason = LoopExit.SUCCESS
                break
            if iteration >= budget - 1:
                break
            # No text classification -- matches visualization.py/alert_skill.py: break only on
            # the goal signal (create_args set) or an empty response, otherwise always send a
            # simulated reply. A false positive (agent had already given a final answer) costs
            # one harmless extra turn; a false negative (missing a genuine clarifying question)
            # would hard-fail the run, so the asymmetry favors never trying to tell them apart.
            hint_source = _hint_source(expected_output) if isinstance(expected_output, dict) else None
            measure_candidates = hint_source.get("Measure") if hint_source is not None else None
            period_hint = _build_period_hint(hint_source) if hint_source is not None else None
            try:
                current_question = generate_simulated_kda_response(response_text, measure_candidates, period_hint)
                disambiguated = True
            except Exception as exc:  # noqa: BLE001 -- safety net, not the assertion; end only this run
                _log.warning("Simulated KDA user reply failed for conversation %s: %s", conv_id, exc)
                exit_reason = LoopExit.SIMULATED_USER_FAILED
                break

        behaviour = _behaviour_checks(
            spec,
            judge=judge,
            suggestion_judge=suggestion_judge,
            resolve=titles.resolve,
            question=question,
            turns=turn_results,
            texts=texts,
            transcript=transcript,
            events=all_tool_call_events,
            asked_turn=asked_turn,
            scored_turn=scored_turn,
            execute_result=execute_result,
            answered=turn_completed,
            read_suggestions=lambda turn: suggestions_from_turn(client.list_items(conv_id), turn),
        )
        ev = _evaluate_run(create_args, execute_result, turn_completed, disambiguated, spec, behaviour)
        return KdaRunResult(
            conversation_id=conv_id,
            evaluation=ev,
            actual_create_args=create_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            total_turns=turns,
            total_steps=steps,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            exit_reason=exit_reason,
            turns_used=turns_used,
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
        try:
            client.close()
        finally:
            titles.close()

    pass_at_k = any(r.evaluation.strict_pass for r in run_results)
    pass_power_k = all(r.evaluation.strict_pass for r in run_results)
    best = max(run_results, key=lambda r: sum(r.evaluation.strict_checks.values()))
    return AgenticKdaSummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class KdaSkillAssertionError(AgenticAssertionError):
    """Raised when a KDA-skill evaluation fails."""


def _run_detail(run: KdaRunResult) -> dict:
    """The diagnostic fields for ONE run, shared by the best run and every failing one.

    Extracted so a failing run is described by exactly the same keys as the winning run --
    for this kind that means which phase the run reached before it stopped.
    """
    ev = run.evaluation
    return {
        **ev.completion_checks,
        "disambiguated": ev.disambiguated,
        "actual_create_args": run.actual_create_args,
        "actual_execute_result": run.actual_execute_result,
        **_field_detail(ev),
        **_behaviour_detail(ev),
        # Why the loop stopped -- see LoopExit. Per-run rather than best-only: on a failing
        # run it is the first thing worth reading.
        "exit_reason": run.exit_reason.value,
        "turns_used": run.turns_used,
        "latency_breakdown": build_latency_breakdown(run.tool_call_events, run.reasoning_step_events),
    }


def _field_detail(ev: KdaEvaluation) -> dict:
    """The field verdicts as top-level booleans, which the report's quality score counts, plus what they compared."""
    if ev.fields is None:
        return {}
    return {
        **{f"{name}_correct": ok for name, ok in ev.fields.checks.items()},
        "field_option": ev.fields.option_index,
        "expected_fields": ev.fields.expected,
    }


def _behaviour_detail(ev: KdaEvaluation) -> dict:
    """The behaviour verdicts as top-level booleans, plus what each one compared."""
    if not ev.behaviour:
        return {}
    return {**ev.behaviour, "behaviour_detail": ev.behaviour_detail}


def _judge_reasoning(ev: KdaEvaluation, check: str) -> str | None:
    """Why the judge passed or failed a judged check, for its score's comment; None for other checks."""
    detail = ev.behaviour_detail.get(check) if check in ev.behaviour else None
    reasoning = detail.get("reasoning") if isinstance(detail, dict) else None
    return reasoning if isinstance(reasoning, str) and reasoning else None


def _harness_error_of(run: KdaRunResult) -> str | None:
    """The harness error, for the run's label, only when it is what left the run without a verdict.

    A run that failed a check the harness did grade, or whose chat failed, is a FAIL whatever the
    unscored checks would have said.
    """
    ev = run.evaluation
    if not ev.harness_error or run.exit_reason in CHAT_FAILURE_EXITS:
        return None
    graded = [ok for name, ok in ev.strict_checks.items() if name not in ev.unscored]
    return ev.harness_error if all(graded) else None


def _failed_checks(run: KdaRunResult) -> list[dict]:
    """The checks this run failed, by name: a field check with its expected and actual value, a behaviour
    check with what it compared."""
    ev = run.evaluation
    completion = {
        name: ok for name, ok in ev.strict_checks.items() if not name.endswith("_correct") and name not in ev.behaviour
    }
    records = failed_checks_from(completion)
    records += failed_check_records(
        FailedCheck(name, actual=ev.behaviour_detail.get(name))
        for name, ok in ev.behaviour.items()
        if not ok and name not in ev.unscored
    )
    if ev.fields is not None:
        records += failed_check_records(
            FailedCheck(f"{name}_correct", expected=ev.fields.expected[name], actual=ev.fields.actual[name])
            for name, ok in ev.fields.checks.items()
            if not ok
        )
    return records


def evaluate_agentic_kda_skill(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: dict,
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "kda_skill",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
    gate: EvalGate = DEFAULT_GATE,
) -> AgenticEvalOutcome:
    """Run KDA-skill evaluation, log to Langfuse, and raise KdaSkillAssertionError on failure.

    Returns the best run's outcome (reasoning_steps, conversation_id, response_id) as an
    AgenticEvalOutcome on success; on failure the same three values are attached to the
    raised exception as ``.reasoning_steps``/``.conversation_id``/``.response_id``.
    """
    # Before the trace opens: a malformed item must fail without a request or an empty trace.
    parse_kda_expectation(expected_output)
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
        summary = run_agentic_kda_skill(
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
    run_labels = label_runs(
        summary.run_results, passed=lambda r: r.evaluation.strict_pass, judge_error=_harness_error_of
    )

    if langfuse is not None and dataset_item_id:
        # Pinned on the calling thread: a deferred poll must not widen its query window.
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(summary.run_results), gate=gate)

            for run_idx, run in enumerate(summary.run_results):
                # No custom selector -- same default (max-latency) as every other skill; harmless
                # here since latency comes from run.turn_wall_clock_sec below, not this trace.
                pt = ctx.trace(run.conversation_id)
                run_name = ctx.run_name(run_idx)
                ev = run.evaluation
                # Gates strict_pass: completion, plus the field and behaviour checks of an item that opts in.
                # An unscored check is not published: the run's eval_error marker says why it has no verdict.
                strict_checks = {f"kda_{name}": ok for name, ok in ev.strict_checks.items() if name not in ev.unscored}
                # Not pt.latency: pt can be any trace of the conversation, not necessarily the KDA turn.
                turn_wall_clock_sec = run.turn_wall_clock_sec
                _log.info(
                    "[kda-report] %s: strict_pass=%s latency_sec=%s", run_name, ev.strict_pass, turn_wall_clock_sec
                )
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id, output=strict_checks) as tid:
                    if (run_error := run_labels.error_label(run_idx)) is not None:
                        log_eval_error_score(ctx, tid, run_error)
                    for score_name, value in strict_checks.items():
                        ctx.score(
                            tid,
                            name=score_name,
                            value=float(value),
                            data_type="BOOLEAN",
                            comment=_judge_reasoning(ev, score_name.removeprefix("kda_")),
                        )
                    ctx.score(tid, name="kda_disambiguated", value=float(ev.disambiguated), data_type="BOOLEAN")
                    ctx.score(tid, name="turns", value=run.total_turns, data_type="NUMERIC")
                    ctx.score(tid, name="steps", value=run.total_steps, data_type="NUMERIC")
                    if turn_wall_clock_sec is not None:
                        # combo_report.py reads this score directly -- no trace re-resolution needed.
                        ctx.score(
                            tid,
                            name="kda_turn_wall_clock_sec",
                            value=turn_wall_clock_sec,
                            data_type="NUMERIC",
                        )
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks=strict_checks,
                        latency_sec=turn_wall_clock_sec,
                        cost_usd=pt.total_cost if pt and ev.triggered else None,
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
            item_input=question,
        )

    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)
    runs_effective = len(summary.run_results)

    best = summary.best
    ev = best.evaluation
    detail = agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        **ev.completion_checks,
        disambiguated=ev.disambiguated,
        actual_create_args=best.actual_create_args,
        actual_execute_result=best.actual_execute_result,
        **_field_detail(ev),
        **_behaviour_detail(ev),
        # Why the loop stopped -- see LoopExit.
        exit_reason=best.exit_reason.value,
        turns_used=best.turns_used,
        max_iterations=max_iterations,
    )
    # Same predicate runs_passed is taken over, so an item's failed_runs and its counts
    # cannot disagree about which runs failed.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_run_detail,
        failed_checks=_failed_checks,
    )

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        message = (
            f"KDA skill assertion failed. {gate_note} strict_pass={ev.strict_pass} "
            f"(triggered={ev.triggered}, executed={ev.executed}, "
            f"success={ev.success}, turn_completed={ev.turn_completed}"
            + (f", fields={ev.fields.checks}" if ev.fields is not None else "")
            + (f", behaviour={ev.behaviour}" if ev.behaviour else "")
            + "). "
            f"Actual create args: {best.actual_create_args}. "
            f"Actual execute result: {best.actual_execute_result}."
        )
        raise_agentic_failure(
            KdaSkillAssertionError,
            message,
            harness_error=run_labels.harness_error_record,
            shadow=run_labels.shadow(gate),
            reasoning_steps=best.reasoning_steps,
            conversation_id=best.conversation_id,
            response_id=best.response_id,
            detail=detail,
            runs_passed=runs_passed,
            runs_effective=runs_effective,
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
        runs_effective=runs_effective,
        failed_runs=failed_runs,
        run_latencies_s=[r.run_latency_s for r in summary.run_results],
        best_run_latency_s=best.run_latency_s,
    )
