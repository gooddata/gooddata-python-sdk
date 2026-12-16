# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic conversation evaluation runner (multi-turn, multi-skill).

Two modes decide what a pass means:

- ``legacy``: a turn passes when the expected skill is active and an output of the
  expected type appears. The simulated user is primed with the turn's expected output.
- ``context``: a turn additionally has to match its expected output given everything the
  conversation established, must not ask for information the conversation already holds
  (graded by a binary judge), and must not stall. The simulated user answers from the
  fixture's set answers and the conversation only, never from the expected output.

Both modes compute every score, so a dataset can run in ``legacy`` while the ``context``
scores are collected alongside it; the mode only picks which verdict raises.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import ClassVar, Literal

import httpx
from gooddata_sdk import GoodDataSdk
from pydantic import BaseModel, Field, ValidationError, model_validator

from gooddata_eval.core.agentic._clarification import (
    ClarificationForm,
    ClarifyingPick,
    FirstReply,
    OptionTitleKind,
    WorkspaceObjects,
    after_answers_mismatches,
    build_clarifying_answers,
    clarification_mismatches,
    fetch_workspace_objects,
    is_object_ref,
    read_first_reply,
    skipped_needing_titles,
)
from gooddata_eval.core.agentic._conversation_context import (
    CONFIRMATION_REPLY,
    NUDGE_MESSAGE,
    ClarificationJudge,
    TranscriptEntry,
    asks_in_text,
    classify_edit_reply,
    classify_reply,
    clip,
    has_structured_question,
    judge_prompt,
    render_transcript,
    reply_from_facts,
    reply_restating,
    summarize_visualizations,
)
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
from gooddata_eval.core.agentic.alert_skill import _delete_alert, render_alert_proposal
from gooddata_eval.core.agentic.dashboard_skill import (
    _DRAFT_TOOL,
    _PATCH_TOOL,
    _PATCH_TYPE,
    _UNSAVED_STAND_IN,
    _apply_patch,
    _authored_by_id,
    _expects_dashboard,
    _extract_dashboard_part,
    _extract_tool_result,
    _is_edit,
    _producing_tool,
    _recovered_producing_result,
    _required_skill,
    _sections_of,
    _shown_visualization_ids,
    _validate_expectation,
    _validate_unsaved_context,
    evaluate_dashboard_response,
)
from gooddata_eval.core.agentic.metric_skill import _delete_metric, _extract_metric_result
from gooddata_eval.core.chat.failed_attempts import FailedAttemptCalls, recover_failed_attempts
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient, ChatError, TurnIncompleteError
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.evaluators._deep_subset import deep_subset
from gooddata_eval.core.evaluators._maql import normalize_maql
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    CreatedVisualization,
    LoopExit,
    ReasoningStepEvent,
    ToolCallEvent,
    shift_and_index_events,
)
from gooddata_eval.core.scoring import (
    check_filters,
    check_viz_type,
    get_dimension_uri_set,
    get_metric_uri_set,
    normalized_filters,
    resolve_alias_to_uri,
)

_REF_PATTERN = re.compile(r"\$ref:([\w_]+)\.([\w_]+)")

_DEFAULT_MAX_CLARIFICATION_TURNS = 7
_DEFAULT_K = 1

ConversationMode = Literal["legacy", "context"]
CONVERSATION_MODE_ENV_VAR = "GD_EVAL_CONVERSATION_MODE"


def resolve_conversation_mode(mode: str | None = None) -> ConversationMode:
    """The explicit mode, else ``GD_EVAL_CONVERSATION_MODE``, else ``legacy``."""
    raw = (mode or os.environ.get(CONVERSATION_MODE_ENV_VAR, "") or "legacy").strip().lower()
    if raw not in ("legacy", "context"):
        raise ValueError(f"conversation mode must be 'legacy' or 'context', got {raw!r}")
    return "context" if raw == "context" else "legacy"


class TurnDefinition(BaseModel):
    """Definition of a single turn in a multi-turn conversation evaluation.

    ``depends_on`` names the earlier turns this one cannot be answered without. It does not
    change how the turn is graded; it selects which turns ``context_kept_rate`` is computed
    over. ``set_answers`` are what the user replies, in order, when the assistant asks a
    legitimate question on this turn -- the only knowledge the context-mode simulated user
    has beyond the conversation itself.

    ``user_context`` is the ``userContext`` (dashboard/widget scope) the user has attached
    from this turn on, as in the UI: it sticks to later turns until another turn sets it,
    and setting it to null clears it. A turn that leaves it out keeps the current one. Its
    clarification replies carry it too, since gen-ai treats a message without a context as
    cleared.

    ``expects_clarification`` grades the turn's first reply: true means it must ask, false means
    it must not. Left out, nothing is checked. With true, ``expected_clarification_form`` names how
    it asks (``questionnaire`` = a ``clarifyingQuestions`` part, ``text`` = prose only),
    ``max_clarifying_questions`` caps the questionnaire, and ``clarifying_options_grounded``
    requires every ``{type/id}`` option to name an object of the workspace. ``clarifying_option_titles``
    names an object kind (``visualization``, ``metric``, ...): every plain-text option must be the title
    of such an object, alone or followed by context in brackets or after a dash, comma or colon.
    ``clarifying_option_objects`` lists the ``type/id`` objects the question is about, such as the
    charts sharing the title the user named: every option must name one of them, by reference, by
    its title with that context, or by its chart type when no other candidate has that type.

    ``clarifying_answers`` answers the questionnaire of the turn's first reply the way the chat panel
    does, with a ``clarifyingAnswers`` message: a question no pick matches is skipped, and an empty
    list skips them all. Every other question, a later questionnaire included, gets ``set_answers``
    text, so a follow-up confirmation can be answered. With it,
    ``states_skipped_assumption`` requires a reply after the answers to name an option of each skipped
    question, by reference, by its words or by the title of the object it references (a mention,
    which stands in for the stated assumption),
    ``skipped_questions_not_reasked`` forbids a later questionnaire asking one again, and
    ``expects_confirmation_after_answers`` requires the agent to stop after each ``clarifyingAnswers``
    message rather than act on it in the same reply: a skip is not an approval.

    ``forbidden_skills`` are skills the turn's own ``set_skills`` calls must not declare, and
    ``forbidden_tools`` tools the turn must not call: a request that belongs to another skill must not
    reach this one. ``expected_skill`` may then be left out, for a turn no skill should answer, and
    ``expected_output_type: text`` asks only for a written reply, a question back included: such a turn
    grades where the request went (skills, tools), not whether the agent asked first.

    ``expected_output_type: dashboard`` grades the turn as the dashboard skill grades one run:
    ``expected_output`` is a dashboard expectation (``type: dashboard`` for a new draft,
    ``dashboardPatch`` for an edit), scored by ``evaluate_dashboard_response``. Every such turn
    leaves the dashboard it produced open: the draft, or the patch applied to the dashboard it
    was written against. ``relays_open_dashboard`` sends that dashboard as this turn's context,
    the way the UI does once the user opens the draft: its own id, its widgets and the
    document itself, without result ids. It applies to this turn only and cannot be combined
    with ``user_context``. A later turn reads the open dashboard's id as
    ``$ref:<turn_id>.dashboard_id``, which an edit expectation needs as its ``saved_dashboard_id``.
    """

    turn_id: str
    message: str
    expected_skill: str | None = None
    expected_output_type: Literal["visualization", "tool_call", "metric", "text", "dashboard"] = "visualization"
    expected_tool_name: str | None = None
    expected_output: dict | None = None
    expected_output_alternatives: list[dict] = Field(default_factory=list)
    expected_tool_args: dict | None = None
    depends_on: list[str] = Field(default_factory=list)
    set_answers: list[str] = Field(default_factory=list)
    user_context: dict | None = None
    expects_clarification: bool | None = None
    expected_clarification_form: ClarificationForm | None = None
    max_clarifying_questions: int | None = Field(default=None, ge=1)
    clarifying_options_grounded: bool = False
    clarifying_option_titles: OptionTitleKind | None = None
    clarifying_option_objects: list[str] | None = None
    clarifying_answers: list[ClarifyingPick] | None = None
    states_skipped_assumption: bool = False
    skipped_questions_not_reasked: bool = False
    expects_confirmation_after_answers: bool = False
    forbidden_skills: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    relays_open_dashboard: bool = False

    @model_validator(mode="after")
    def _dashboard_turn_is_scoreable(self) -> TurnDefinition:
        if self.relays_open_dashboard and "user_context" in self.model_fields_set:
            raise ValueError(
                f"turn {self.turn_id!r} sets both relays_open_dashboard and user_context; the first is the context"
            )
        if self.expected_output_type != "dashboard":
            return self
        if not self.expected_output:
            raise ValueError(f"turn {self.turn_id!r} grades a dashboard and needs its expected_output")
        if self.expected_output_alternatives:
            raise ValueError(f"turn {self.turn_id!r}: a dashboard turn takes one expected_output, no alternatives")
        if not _expects_dashboard(self.expected_output):
            raise ValueError(
                f"turn {self.turn_id!r}: a turn that must build no dashboard is graded with expected_output_type "
                "text and forbidden_tools, not a dashboard expectation"
            )
        required = _required_skill(self.expected_output)
        if self.expected_skill != required:
            raise ValueError(
                f"turn {self.turn_id!r}: a {str(self.expected_output.get('type'))} expectation is graded on "
                f"routing to {required}, so the turn states expected_skill {required!r}, got {self.expected_skill!r}"
            )
        if "clarification_reply" in self.expected_output:
            raise ValueError(
                f"turn {self.turn_id!r}: clarification_reply is the dashboard skill's own loop; "
                "a conversation turn answers questions with set_answers"
            )
        if "search_scope" in self.expected_output:
            raise ValueError(
                f"turn {self.turn_id!r}: search_scope is sent by the dashboard skill's own run only; a "
                "conversation turn does not send it, so its must_not_contain would not test the scope"
            )
        if self.relays_open_dashboard and "unsaved_dashboard_id" in self.expected_output:
            raise ValueError(
                f"turn {self.turn_id!r}: unsaved_dashboard_id needs the unsaved stand-in as its context, but "
                "relays_open_dashboard sends the open dashboard's own id, which gen-ai keeps"
            )
        _validate_expectation(self.expected_output)
        return self

    @model_validator(mode="after")
    def _states_a_check(self) -> TurnDefinition:
        # A turn with no skill to expect is graded on what it must not use; without that it checks nothing.
        if self.expected_skill is None and not (self.forbidden_skills or self.forbidden_tools):
            raise ValueError(f"turn {self.turn_id!r} needs expected_skill, or forbidden_skills / forbidden_tools")
        return self

    @property
    def reads_questionnaire(self) -> bool:
        """Whether a clarification key of the turn reads a ``clarifyingQuestions`` part, so prose cannot satisfy it."""
        return (
            self.max_clarifying_questions is not None
            or self.clarifying_options_grounded
            or self.clarifying_option_titles is not None
            or self.clarifying_option_objects is not None
            or self.clarifying_answers is not None
        )

    @model_validator(mode="after")
    def _clarification_keys_need_an_expected_question(self) -> TurnDefinition:
        # Each of these only reads a question, so without one it would pass vacuously.
        stated = [
            name
            for name, value in (
                ("expected_clarification_form", self.expected_clarification_form),
                ("max_clarifying_questions", self.max_clarifying_questions),
                ("clarifying_options_grounded", self.clarifying_options_grounded or None),
                ("clarifying_option_titles", self.clarifying_option_titles),
                ("clarifying_option_objects", self.clarifying_option_objects),
                ("clarifying_answers", self.clarifying_answers),
            )
            if value is not None
        ]
        if stated and self.expects_clarification is not True:
            raise ValueError(f"{stated} need expects_clarification: true")
        if self.reads_questionnaire and self.expected_clarification_form == "text":
            raise ValueError(
                "max_clarifying_questions, clarifying_options_grounded, clarifying_option_titles, "
                "clarifying_option_objects and clarifying_answers read a questionnaire, not text"
            )
        after_answers = [
            name
            for name, value in (
                ("states_skipped_assumption", self.states_skipped_assumption),
                ("skipped_questions_not_reasked", self.skipped_questions_not_reasked),
                ("expects_confirmation_after_answers", self.expects_confirmation_after_answers),
            )
            if value
        ]
        if self.clarifying_option_objects is not None:
            bad = [ref for ref in self.clarifying_option_objects if not is_object_ref(ref)]
            if not self.clarifying_option_objects or bad:
                raise ValueError(f"clarifying_option_objects needs type/id references, got {bad or 'none'}")
        if after_answers and self.clarifying_answers is None:
            raise ValueError(f"{after_answers} read the turn after its clarifying_answers; set clarifying_answers")
        return self


class ConversationFixture(BaseModel):
    """A complete multi-turn conversation test fixture."""

    id: str
    dataset_name: str = "conversation"
    expected_skills: list[str]
    turns: list[TurnDefinition]

    @model_validator(mode="before")
    @classmethod
    def _reject_fixture_level_user_context(cls, data: object) -> object:
        # Unknown keys are ignored, so a context placed here would be dropped without a trace.
        if isinstance(data, dict) and "user_context" in data:
            raise ValueError(
                "user_context is not read from the conversation fixture; put it in the item "
                "metadata or input (the context of the first turn), or on a turn"
            )
        return data

    @model_validator(mode="after")
    def _relayed_dashboard_is_opened_first(self) -> ConversationFixture:
        # Only a dashboard turn opens one, so a relay before any would have nothing to send.
        opened = False
        for turn in self.turns:
            if turn.relays_open_dashboard and not opened:
                raise ValueError(
                    f"turn {turn.turn_id!r} relays the open dashboard, but no earlier turn has "
                    "expected_output_type dashboard to open one"
                )
            opened = opened or turn.expected_output_type == "dashboard"
        return self


ReplyRecordKind = Literal["confirmation", "question", "no_action", "turn_incomplete"]


class ClarificationRecord(BaseModel):
    """One assistant reply that did not deliver the turn's output, and what the user said back."""

    kind: ReplyRecordKind
    agent_message: str
    lost_context: bool | None = None
    reasoning: str = ""
    judge_error: str | None = None
    judge_input: str = ""
    reply: str = ""


class TurnResult(BaseModel):
    """Evaluation result for a single conversation turn.

    The two skill fields measure DIFFERENT SCOPES, so a turn can legitimately report
    ``skill_routing=True`` with an empty ``activated_skills``:

    - ``activated_skills`` -- what THIS turn's own ``set_skills`` call declared. Empty
      whenever the agent reused an already-active skill without re-declaring it.
    - ``active_skills`` -- what was actually active DURING this turn: the last declared
      set, carried over on turns that declare nothing. This is the set ``skill_routing``
      is judged against, so a report never has to infer it.
    - ``skill_routing`` -- whether ``expected_skill`` appears in ``active_skills``.

    ``skill_routing=True`` with ``activated_skills=[]`` is the reused-skill case, not a
    scoring bug -- ``active_skills`` shows where the credit came from.

    ``skill_success`` is the legacy verdict. ``context_success`` also requires the output to
    match the expected one (when the fixture states it), no clarification the judge found
    to be lost context, and no stall.
    """

    turn_id: str
    expected_skill: str | None
    skill_routing: bool
    output_present: bool
    no_error: bool
    activated_skills: list[str]
    # Sorted for stable output: the source is a set, whose iteration order is not.
    active_skills: list[str] = Field(default_factory=list)
    clarification_turns_used: int = 0
    output_correct: bool | None = None
    # Why this turn's clarification loop stopped -- see LoopExit. output_present=False alone
    # cannot separate a turn that ran out of clarification budget from one where the agent
    # went silent, and skill_success folds both into the same failure.
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED
    mismatches: list[str] = Field(default_factory=list)
    clarifications: list[ClarificationRecord] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    # None when the fixture states no expects_clarification, or the check could not run.
    clarification_correct: bool | None = None
    clarification_mismatches: list[str] = Field(default_factory=list)
    # Why a stated clarification check could not run, so an ungraded turn does not read as a pass.
    clarification_ungraded: str | None = None
    # Chat attempts of this turn's messages that failed with a transient error and were sent again,
    # the skills the failed ones declared (read back from the conversation, since the attempt that
    # succeeded need not declare them again), the calls none of them saw a result for, which count
    # for nothing, and why they could not be read.
    failed_attempts: int = 0
    skills_from_failed_attempts: list[str] = Field(default_factory=list)
    skills_unconfirmed: list[str] = Field(default_factory=list)
    skills_unreadable: str | None = None
    # The forbidden skills this turn declared and forbidden tools it called.
    forbidden_used: list[str] = Field(default_factory=list)

    @property
    def skill_success(self) -> bool:
        return self.skill_routing and self.output_present and self.no_error and not self.forbidden_used

    @property
    def lost_context(self) -> bool:
        return any(c.lost_context is True for c in self.clarifications)

    @property
    def stalled(self) -> bool:
        return any(c.kind in ("no_action", "turn_incomplete") for c in self.clarifications)

    @property
    def context_success(self) -> bool:
        return (
            self.skill_success
            and self.output_correct is not False
            and self.clarification_correct is not False
            and not self.lost_context
            and not self.stalled
        )

    def skill_failure_reasons(self) -> list[str]:
        """Why ``skill_success`` is False: the first of run, output and routing that failed, then any forbidden use."""
        reasons: list[str] = []
        if not self.no_error:
            reasons.append("turn could not run")
        elif not self.output_present:
            reasons.append("no output of the expected type")
        elif not self.skill_routing:
            unread = (
                f" (the skills a failed attempt declared could not be read: {self.skills_unreadable})"
                if self.skills_unreadable
                else ""
            )
            unconfirmed = (
                f" (a failed attempt declared {self.skills_unconfirmed} in a call that never ran or failed, so not counted)"
                if self.skills_unconfirmed
                else ""
            )
            reasons.append(f"skill {self.expected_skill!r} not active{unread}{unconfirmed}")
        if self.forbidden_used:
            reasons.append(f"used what the turn must not: {', '.join(self.forbidden_used)}")
        return reasons

    def failure_reasons(self) -> list[str]:
        """Why ``context_success`` is False, in reading order; empty when it is True."""
        reasons = self.skill_failure_reasons()
        if self.output_correct is False:
            reasons.extend(self.mismatches or ["output does not match the expected output"])
        if self.clarification_correct is False:
            reasons.extend(self.clarification_mismatches)
        if self.lost_context:
            reasons.append("asked for information the conversation already established")
        if self.stalled:
            reasons.append("ended a reply without the expected output and without asking anything")
        return reasons

    # Reported per turn in detail["turns"]. A name listed here that no longer exists on the
    # model raises rather than silently emitting a stale key, which a hand-written dict
    # literal of the same fields would not -- and model_dump deep-copies activated_skills,
    # so a caller mutating the returned dict cannot reach back into this TurnResult.
    _DETAIL_FIELDS: ClassVar[set[str]] = {
        "turn_id",
        "expected_skill",
        "skill_routing",
        "output_present",
        "output_correct",
        "activated_skills",
        # What skill_routing was judged against -- without it, a turn showing
        # skill_routing=True and activated_skills=[] looks like a scoring bug.
        "active_skills",
        # Why the clarification loop ended on this turn, and how much of the budget it
        # took to get there -- exit_reason alone cannot be related to the limit without it.
        "exit_reason",
        "clarification_turns_used",
        "mismatches",
        "clarifications",
        "depends_on",
    }

    def detail(self) -> dict:
        """The subset of this result reported in detail["turns"] for one conversation turn."""
        out = self.model_dump(include=self._DETAIL_FIELDS)
        out["context_success"] = self.context_success
        out["failure_reasons"] = self.failure_reasons()
        # Only when the turn used something it must not, so an item without the check reports what it always did.
        if self.forbidden_used:
            out["forbidden_used"] = list(self.forbidden_used)
        # Only when the fixture states the check, so an item without one reports what it always did.
        if self.clarification_correct is not None:
            out["clarification_correct"] = self.clarification_correct
            out["clarification_mismatches"] = list(self.clarification_mismatches)
        elif self.clarification_ungraded is not None:
            out["clarification_correct"] = None
            out["clarification_ungraded"] = self.clarification_ungraded
        # Only for a turn with a resent message, so a pass that needed the skills of a failed attempt shows.
        if self.failed_attempts:
            out["failed_attempts"] = self.failed_attempts
            out["skills_from_failed_attempts"] = list(self.skills_from_failed_attempts)
            if self.skills_unconfirmed:
                out["skills_unconfirmed"] = list(self.skills_unconfirmed)
            if self.skills_unreadable is not None:
                out["skills_unreadable"] = self.skills_unreadable
        return out


def _resolve_refs(
    expected_output: dict | None,
    turn_outputs: dict[str, dict],
) -> dict | None:
    """Resolve $ref:turn_id.field placeholders from prior turn outputs.

    Works on the JSON-serialised form so nested values (e.g. URI strings) are
    also resolved.  Raises ValueError when a referenced turn or field is absent.
    """
    if not expected_output:
        return expected_output

    raw = json.dumps(expected_output)
    if "$ref:" not in raw:
        return expected_output

    def _replace(match: re.Match) -> str:  # type: ignore[type-arg]
        turn_id, field = match.group(1), match.group(2)
        if turn_id not in turn_outputs:
            raise ValueError(
                f"Cannot resolve '$ref:{turn_id}.{field}': "
                f"turn '{turn_id}' has no captured output. "
                f"Available turns: {list(turn_outputs)}"
            )
        if field not in turn_outputs[turn_id]:
            raise ValueError(
                f"Cannot resolve '$ref:{turn_id}.{field}': "
                f"field '{field}' not found in turn '{turn_id}' output. "
                f"Available fields: {list(turn_outputs[turn_id])}"
            )
        # Substituted inside a JSON string, so a captured title with a quote stays valid JSON.
        return json.dumps(str(turn_outputs[turn_id][field]))[1:-1]

    resolved_raw = _REF_PATTERN.sub(_replace, raw)
    return json.loads(resolved_raw)


def _set_skills_declarations(tool_call_events: list[ToolCallEvent]) -> list[list[str]]:
    """Every set_skills declaration in these events, in call order.

    `skill_names` is the key the tool declares; `skills` is a legacy spelling kept as a
    fallback. A call carrying neither is treated as declaring an empty list, which is what
    the platform would do with one.
    """
    declarations: list[list[str]] = []
    for tc in tool_call_events:
        if tc.function_name != "set_skills":
            continue
        args = tc.parsed_arguments() or {}
        names = args.get("skill_names")
        if names is None:
            names = args.get("skills")
        declarations.append(list(names or []))
    return declarations


@dataclass
class _FailedAttemptSkills:
    """What one turn read back about the skills its failed attempts set: the skills, the ones whose
    call had no result, and why the conversation could not be read.
    """

    declared: list[str] = field(default_factory=list)
    unconfirmed: list[str] = field(default_factory=list)
    unreadable: str | None = None

    def take(self, result: ChatResult, recovered: FailedAttemptCalls) -> list[ToolCallEvent]:
        """The ``set_skills`` calls of the attempts that failed before ``result``, for routing.

        Empty when ``result`` declares skills of its own, with or without a result: routing reads the
        turn's last declaration, so its own replaces theirs, and what the failed attempts did, and whether
        they could be read, then says nothing about the routing.
        """
        if not result.failed_attempts or _set_skills_declarations(result.tool_call_events or []):
            return []
        self.unreadable = recovered.unreadable or self.unreadable
        calls = recovered.routing_calls(result)
        for declaration in _set_skills_declarations(calls):
            self.declared.extend(declaration)
        self.unconfirmed.extend(recovered.unconfirmed_skills)
        return calls


def _final_skill_declaration(tool_call_events: list[ToolCallEvent]) -> list[str] | None:
    """The skill list from the LAST set_skills call, or None when there was no call.

    set_skills replaces the active set, so when a turn issues several calls -- which it can,
    since these events span every clarification sub-turn within one logical turn -- only the
    final one describes the resulting state. Merging them would credit a skill that an
    earlier call declared and a later one dropped.

    An empty list is a real declaration: it deactivates everything. That has to stay
    distinguishable from ``None`` ("no call at all"), which leaves the previous turn's set
    untouched -- hence the Optional rather than just an empty list for both.

    This answers "what is active NOW". For "was this skill ever exercised" -- what
    full_skill_coverage asks -- use every declaration, not just the last one.
    """
    declarations = _set_skills_declarations(tool_call_events)
    return declarations[-1] if declarations else None


@dataclass
class _DashboardOutput:
    """What one reply produced for a dashboard turn: the producing tool's result and the parts it sent."""

    tool_result: dict
    dashboard_part: dict | None
    patch_part: dict | None


@dataclass
class OpenDashboard:
    """The dashboard a dashboard turn left open: its id and the document as the user sees it."""

    dashboard_id: str
    document: dict


def _dashboard_output(
    expected_output: dict, chat_result: ChatResult, tool_calls: list[ToolCallEvent] | None = None
) -> _DashboardOutput | None:
    """The reply's dashboard output, or None when the tool the expectation names never succeeded.

    ``tool_calls`` defaults to the reply's own; the parts are always read off the reply, which is
    the one that produced them (the turn loop stops on it).
    """
    tool_result = _extract_tool_result(
        tool_calls if tool_calls is not None else (chat_result.tool_call_events or []),
        _producing_tool(expected_output),
    )
    if tool_result is None:
        return None
    return _DashboardOutput(
        tool_result=tool_result,
        dashboard_part=_extract_dashboard_part(chat_result, "dashboard"),
        patch_part=_extract_dashboard_part(chat_result, _PATCH_TYPE) if _is_edit(expected_output) else None,
    )


def _opened_dashboard(
    expected_output: dict, output: _DashboardOutput, open_id: str | None = None
) -> OpenDashboard | None:
    """The dashboard the user has in front of them after this output, or None when it shows none.

    A draft is the document of its ``dashboard`` part. An edit is the patch applied to the
    dashboard it shipped with, as the UI applies it on its own; a patch that does not apply
    leaves nothing new open. ``open_id`` is the dashboard the turn was sent as open: a patch
    addressed to another one changes nothing the user has open, so a later turn is not sent,
    or graded against, a dashboard the user never had in front of them.
    """
    if output.dashboard_part is None:
        return None
    base = output.dashboard_part.get("dashboard")
    if not isinstance(base, dict):
        return None
    if not _is_edit(expected_output):
        dashboard_id = base.get("id")
        if not isinstance(dashboard_id, str) or not dashboard_id:
            return None
        return OpenDashboard(dashboard_id, _placed(base, dashboard_id))
    patch = (output.patch_part or {}).get("patch")
    if not isinstance(patch, dict):
        return None
    document, failure = _apply_patch(base, patch.get("operations") or [])
    dashboard_id = patch.get("dashboard_id") or output.dashboard_part.get("saved_dashboard_id")
    if failure is not None or document is None or not isinstance(dashboard_id, str) or not dashboard_id:
        return None
    if open_id is not None and dashboard_id != open_id:
        return None
    return OpenDashboard(dashboard_id, _placed(document, dashboard_id))


def _sent_dashboard_id(user_context: object) -> str | None:
    """The dashboard a turn's context told the agent is open, or None when it named none to keep.

    Relayed or written in the fixture alike. The unsaved stand-in sent with a definition whose id is
    empty names none: gen-ai gives that dashboard a new id, so a patch to any id may be the one the
    user has open. Sent any other way, gen-ai keeps the stand-in, as ``_validate_unsaved_context``
    reads it.
    """
    view = user_context.get("view") if isinstance(user_context, dict) else None
    dashboard = view.get("dashboard") if isinstance(view, dict) else None
    dashboard_id = dashboard.get("id") if isinstance(dashboard, dict) else None
    if not isinstance(dashboard_id, str) or not dashboard_id:
        return None
    definition = dashboard.get("definition") if isinstance(dashboard, dict) else None
    if dashboard_id == _UNSAVED_STAND_IN and isinstance(definition, dict) and not definition.get("id"):
        return None
    return dashboard_id


def _placed(document: dict, dashboard_id: str) -> dict:
    """A copy of ``document`` as the UI holds it once placed: under its own id, every widget with an id.

    The UI gives a widget an id when it places it, so one a patch added without an id gets a new
    one, kept from then on.
    """
    placed = json.loads(json.dumps(document))
    placed["id"] = dashboard_id
    for widget in _widgets_in(_sections_of(placed)):
        if not widget.get("id"):
            widget["id"] = str(uuid.uuid4())
    return placed


def _widgets_in(sections: list[dict]) -> list[dict]:
    """Every widget dict of ``sections``, containers and the widgets inside them alike, in document order."""
    widgets: list[dict] = []
    for section in sections:
        for widget in section.get("widgets") or []:
            if not isinstance(widget, dict):
                continue
            widgets.append(widget)
            widgets.extend(_widgets_in(widget.get("sections") or []))
    return widgets


def open_dashboard_context(dashboard: OpenDashboard) -> dict:
    """The ``userContext`` the UI sends while the user has ``dashboard`` open.

    Shaped as gdc-ui sends it for an AI-drafted dashboard opened from the chat: the dashboard's
    own id (never a stand-in), its title, the active tab, one ``insight`` entry per chart and
    the whole document as ``definition``. Result ids are left out: they expire, and the agent
    re-executes what it reads. Widgets other than charts are not listed, as the UI sends them
    in a shape not recorded yet; they stay in ``definition``.
    """
    document = json.loads(json.dumps(dashboard.document))
    widgets: list[dict] = []
    for widget in _widgets_in(_sections_of(document)):
        visualization = widget.get("visualization")
        if isinstance(visualization, str) and visualization:
            widgets.append(
                {
                    "title": widget.get("title") or "",
                    "widgetId": widget.get("id") or "",
                    "widgetType": "insight",
                    "visualizationId": visualization,
                    "activeVisualizationId": visualization,
                }
            )
    view: dict = {"id": dashboard.dashboard_id, "title": document.get("title") or ""}
    tabs = document.get("tabs")
    if isinstance(tabs, list) and tabs and isinstance(tabs[0], dict) and tabs[0].get("id"):
        view["activeTabId"] = tabs[0]["id"]
    view["widgets"] = widgets
    view["definition"] = document
    return {"view": {"dashboard": view}}


def _recovered_dashboard_call(
    expected_output: dict, chat_result: ChatResult, failed_attempt_calls: list[ToolCallEvent]
) -> list[ToolCallEvent]:
    """The failed attempt's call that produced the dashboard this reply shows, when the reply made none.

    The dashboard skill's own rule (``_recovered_producing_result``): a stored call with a success
    result, matched to the reply's part, and only when exactly one matches, so an unrelated stored
    call cannot complete the turn. The reply's own call is always taken first.
    """
    if _dashboard_output(expected_output, chat_result) is not None:
        return []
    recovered = _recovered_producing_result(
        failed_attempt_calls, chat_result, _producing_tool(expected_output), is_edit=_is_edit(expected_output)
    )
    return [recovered[1]] if recovered is not None else []


def _check_output_present(
    turn: TurnDefinition, chat_result: ChatResult, recovered_output: Sequence[ToolCallEvent] = ()
) -> bool:
    """Whether the reply carries the output the turn grades.

    ``recovered_output`` is a dashboard turn's call a failed attempt made (``_recovered_dashboard_call``).
    """
    otype = turn.expected_output_type
    if otype == "dashboard":
        calls = [*(chat_result.tool_call_events or []), *recovered_output]
        return (
            turn.expected_output is not None and _dashboard_output(turn.expected_output, chat_result, calls) is not None
        )
    if otype == "visualization":
        return bool(
            chat_result.created_visualizations
            and getattr(chat_result.created_visualizations, "objects", chat_result.created_visualizations)
        )
    if otype == "metric":
        return _extract_metric_result(chat_result.tool_call_events or []) is not None
    if otype == "tool_call":
        expected_tool = turn.expected_tool_name
        if not expected_tool:
            return bool(chat_result.tool_call_events)
        return any(tc.function_name == expected_tool for tc in (chat_result.tool_call_events or []))
    if otype == "text":
        return bool((chat_result.text_response or "").strip())
    return False


def _expected_viz(expected: dict) -> CreatedVisualization | None:
    """The chart an expected output describes, or None when it names no fields to compare.

    Fixtures wrap the chart as ``{"visualization": {...}}``; a bare chart is accepted too.
    ``type`` may be empty, which means "any chart type".
    """
    body = expected.get("visualization", expected)
    if not isinstance(body, dict):
        return None
    query = body.get("query")
    if not isinstance(query, dict) or not query.get("fields"):
        return None
    try:
        return CreatedVisualization.model_validate({**body, "type": body.get("type") or ""})
    except ValidationError:
        return None


def _flat_viz_check(candidates: list[dict], chat_result: ChatResult) -> tuple[bool | None, list[str]]:
    """The flat ``{"metrics": [uri, ...], "dimensions": [uri, ...]}`` form: the listed URIs
    must all be in one of the charts. ``(None, [])`` when no candidate lists any."""
    flat = [c for c in candidates if isinstance(c.get("metrics"), list) or isinstance(c.get("dimensions"), list)]
    if not flat:
        return None, []
    objects = getattr(chat_result.created_visualizations, "objects", None) or []
    for cand in flat:
        want_m, want_d = set(cand.get("metrics") or []), set(cand.get("dimensions") or [])
        for act in objects:
            if want_m <= get_metric_uri_set(act) and want_d <= get_dimension_uri_set(act):
                return True, []
    return False, [f"expected {flat[0].get('metrics') or []} / {flat[0].get('dimensions') or []} in the chart"]


def _sort_signature(viz: CreatedVisualization) -> set[tuple[str, str, str]]:
    """(sort type, sorted-by URI, direction) for each sort entry."""
    out: set[tuple[str, str, str]] = set()
    for entry in viz.query.sort_by:
        stype = str(entry.get("type") or "")
        direction = str(entry.get("direction") or "").upper()
        aliases = entry.get("metrics") if stype == "metric_sort" else [entry.get("by")]
        for alias in aliases or []:
            if isinstance(alias, str):
                out.add((stype, resolve_alias_to_uri(alias, viz.query.fields), direction))
    return out


def _clamp_future_dates(viz: CreatedVisualization, today: date) -> CreatedVisualization:
    """A copy whose absolute date filters end no later than ``today``.

    Nothing is recorded after today, so "2025 and 2026 so far" as 2025-01-01..2026-12-31 and as
    2025-01-01..<today> select the same data. Comparing the raw end dates would fail an answer
    that states the period more precisely than the fixture does.
    """
    filters = {}
    for key, f in viz.query.filter_by.items():
        to = f.get("to") if isinstance(f, dict) and f.get("type") == "date_filter" else None
        if isinstance(to, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", to) and to > today.isoformat():
            f = {**f, "to": today.isoformat()}
        filters[key] = f
    return viz.model_copy(update={"query": viz.query.model_copy(update={"filter_by": filters})})


def _viz_mismatches(
    expected: CreatedVisualization, actual: CreatedVisualization, today: date | None = None
) -> list[str]:
    """Every way ``actual`` differs from ``expected``; empty when they match.

    Metrics and dimensions compare as sets of URIs, so bucket order and local ids do not
    matter. Filters compare per category and always: a chart with a filter nobody asked for
    fails as surely as one missing a filter. Type and sort compare only when the expected
    chart states them.
    """
    today = today or date.today()
    expected, actual = _clamp_future_dates(expected, today), _clamp_future_dates(actual, today)
    out: list[str] = []
    exp_m, act_m = get_metric_uri_set(expected), get_metric_uri_set(actual)
    if exp_m != act_m:
        out.append(f"metrics: expected {sorted(exp_m)}, got {sorted(act_m)}")
    exp_d, act_d = get_dimension_uri_set(expected), get_dimension_uri_set(actual)
    if exp_d != act_d:
        out.append(f"dimensions: expected {sorted(exp_d)}, got {sorted(act_d)}")
    if not check_viz_type(expected, actual):
        out.append(f"type: expected {expected.type!r}, got {actual.type!r}")
    scores = check_filters(expected, actual, today)
    exp_f, act_f = normalized_filters(expected, today), normalized_filters(actual, today)
    for category, ok in (("date", scores.date_ok), ("ranking", scores.ranking_ok), ("attribute", scores.attribute_ok)):
        if not ok:
            out.append(f"{category} filters: expected {exp_f[category]}, got {act_f[category]}")
    if expected.query.sort_by:
        exp_s, act_s = _sort_signature(expected), _sort_signature(actual)
        # An expected entry without a direction matches either direction.
        if not all(any(a[:2] == e[:2] and (not e[2] or a[2] == e[2]) for a in act_s) for e in exp_s):
            out.append(f"sort: expected {sorted(exp_s)}, got {sorted(act_s)}")
    return out


# `IN ("x")` with one value is `= "x"`: both spellings appear in agent output for the same filter.
_SINGLE_IN_RE = re.compile(r'(?<!\bnot)(?<!\bnot )\s*\bin\(("(?:[^"\\]|\\.)*")\)')


def _canonical_maql(maql: str) -> str:
    return _SINGLE_IN_RE.sub(r"=\1", normalize_maql(maql))


def _tool_calls_named(tool_call_events: list[ToolCallEvent], name: str | None) -> list[ToolCallEvent]:
    return [tc for tc in tool_call_events if name is None or tc.function_name == name]


def _check_output_correct(
    turn: TurnDefinition, chat_result: ChatResult, turn_tool_calls: list[ToolCallEvent] | None = None
) -> tuple[bool | None, list[str]]:
    """Whether the turn's output matches its expected output, and how it differs if not.

    Returns ``(None, [])`` when the fixture states nothing to compare. The expected output
    and each of ``expected_output_alternatives`` are candidates; matching any one is a pass.
    ``turn_tool_calls`` are every tool call of the turn, across its clarification rounds --
    the tool whose arguments are checked may have run before the final reply. A dashboard turn is
    not graded here: the turn loop grades it with ``_dashboard_mismatches``, on every reply's charts.
    """
    tool_calls = turn_tool_calls if turn_tool_calls is not None else (chat_result.tool_call_events or [])
    candidates = [c for c in [turn.expected_output, *turn.expected_output_alternatives] if c]
    otype = turn.expected_output_type

    if otype == "visualization":
        expected_vizzes = [v for v in (_expected_viz(c) for c in candidates) if v is not None]
        if not expected_vizzes:
            return _flat_viz_check(candidates, chat_result)
        objects = getattr(chat_result.created_visualizations, "objects", None) or []
        if not objects:
            return False, ["no visualization to compare"]
        best: list[str] | None = None
        for exp in expected_vizzes:
            for act in objects:
                diff = _viz_mismatches(exp, act)
                if not diff:
                    return True, []
                if best is None or len(diff) < len(best):
                    best = diff
        return False, best or []

    if otype == "metric":
        maqls: list[str] = [m for m in (c.get("maql") for c in candidates) if isinstance(m, str) and m]
        if not maqls:
            return None, []
        metric_result = _extract_metric_result(tool_calls)
        if not metric_result:
            return False, ["no created metric to compare"]
        actual = _canonical_maql(metric_result.get("maql", ""))
        if any(_canonical_maql(m) == actual for m in maqls):
            return True, []
        return False, [f"maql: expected {maqls[0]!r}, got {metric_result.get('maql', '')!r}"]

    if otype == "tool_call":
        if not turn.expected_tool_args:
            return None, []
        calls = _tool_calls_named(tool_calls, turn.expected_tool_name)
        args = [tc.parsed_arguments() or {} for tc in calls]
        if any(deep_subset(turn.expected_tool_args, a) for a in args):
            return True, []
        got = args[-1] if args else None
        return False, [f"tool arguments: expected subset {turn.expected_tool_args}, got {got}"]

    return None, []


def _authored_in(output: _DashboardOutput) -> dict[str, dict]:
    """The charts a dashboard reply authored, body by id, from its draft's and its patch's references."""
    authored: dict[str, dict] = {}
    for references in (
        (output.dashboard_part or {}).get("references") or {},
        ((output.patch_part or {}).get("patch") or {}).get("references") or {},
    ):
        authored.update(_authored_by_id(references))
    return authored


def _dashboard_mismatches(
    expected_output: dict,
    chat_result: ChatResult,
    tool_calls: list[ToolCallEvent],
    shown_ids: frozenset[str],
    earlier_authored: Mapping[str, dict] | None = None,
    earlier_answers: Sequence[str] = (),
) -> tuple[bool, list[str]]:
    """The dashboard skill's own verdict on the reply that produced the dashboard.

    Routing is the turn's ``expected_skill``, which the turn must state as the skill its
    expectation needs, graded with every other turn kind, so it is not asked again here.
    ``earlier_authored`` are the charts earlier turns authored, body by id; ``earlier_answers`` the
    prose of this turn's replies before that one, which ``answer_must_not_match_any_turn`` reads
    too.
    """
    output = _dashboard_output(expected_output, chat_result, tool_calls)
    evaluation = evaluate_dashboard_response(
        output.tool_result if output else None,
        output.dashboard_part if output else None,
        expected_output,
        skill_activated=True,
        patch_part=output.patch_part if output else None,
        answer_text=(chat_result.text_response or "").strip() or render_answer_text(chat_result),
        producing_tool_called=any(tc.function_name in (_DRAFT_TOOL, _PATCH_TOOL) for tc in tool_calls),
        shown_visualization_ids=shown_ids,
        earlier_authored=earlier_authored,
        earlier_answers=tuple(earlier_answers),
    )
    if evaluation.strict_pass:
        return True, []
    failed = [name for name, ok in evaluation.strict_checks.items() if not ok]
    return False, evaluation.failures or [f"dashboard checks failed: {failed}"]


def _classify_turn_reply(
    turn: TurnDefinition, chat_result: ChatResult, response_text: str, shown_ids: set[str]
) -> ReplyRecordKind:
    """Kind of a reply that did not deliver the turn's output.

    A dashboard edit is read as the dashboard skill reads one: the editor shows a chart and
    waits to be told to place it ("tell me when you want me to place it"), which is its own
    step before the patch, a confirmation and not a stall.

    ``shown_ids`` are the charts any reply of the conversation showed: the editor often previews a
    chart in one turn and offers to place it, by its title or as "it", in the next. The reading does
    not tell what an offer is about, so once any chart was shown, any offer to add, move, replace or
    insert something other than a filter is told yes, a chart the user never saw or a heading alike;
    "Should I place it?" is told yes even when nothing was shown.
    """
    if turn.expected_output_type == "dashboard" and turn.expected_output and _is_edit(turn.expected_output):
        return classify_edit_reply(chat_result, response_text, shown_earlier=bool(shown_ids))
    return classify_reply(chat_result, response_text)


def _asks(turn: TurnDefinition, chat_result: ChatResult, response_text: str, shown_ids: set[str]) -> bool:
    """Whether a reply without the turn's output asks the user something, for the clarification checks.

    On a dashboard edit it is read as the loop reads it (``_classify_turn_reply``): "Here is the chart.
    Shall I place it?" is the editor's own step before the patch, not a question, and "Which widget do
    you mean, Net Sales Over Time or Activity by Hour?" still asks.
    """
    if turn.expected_output_type == "dashboard" and turn.expected_output and _is_edit(turn.expected_output):
        return _classify_turn_reply(turn, chat_result, response_text, shown_ids) == "question"
    return asks_in_text(chat_result, response_text)


def _get_sim_user_response(agent_message: str, turn: TurnDefinition, expected_output: dict | None) -> str:
    """Generate a simulated user reply to an agent clarification question."""
    otype = turn.expected_output_type
    if otype == "visualization" and expected_output:
        try:
            from gooddata_eval.core.agentic.visualization import generate_simulated_response  # noqa: PLC0415
            from gooddata_eval.core.models import CreatedVisualization  # noqa: PLC0415

            exp_viz = CreatedVisualization.model_validate(expected_output.get("visualization", expected_output))
            return generate_simulated_response(agent_message, exp_viz)
        except Exception:
            pass
    elif otype == "metric" and expected_output:
        try:
            from gooddata_eval.core.agentic.metric_skill import (  # noqa: PLC0415
                generate_simulated_response,
            )

            # A conversation turn only ever carries one expected_output (no multi-candidate
            # list like agent_metric_skill's fixtures) -- wrap it as a single-item list to
            # match generate_simulated_response's signature.
            return generate_simulated_response(agent_message, [expected_output], turn.message)
        except Exception as exc:
            print(f"[SIM-USER] metric branch failed for turn {turn.turn_id}: {exc}")

    # Generic fallback for other skill types or when expected_output is absent
    import os  # noqa: PLC0415

    try:
        from openai import OpenAI  # noqa: PLC0415

        api_key = os.environ.get("OPENAI_API_KEY")
        if api_key:
            client = OpenAI(api_key=api_key)
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a business user interacting with a data analytics chatbot. "
                            "The chatbot may ask clarifying questions before completing your request. "
                            "Answer naturally and concisely to help it accomplish your original goal. "
                            "Do not mention technical terms like tools, skills, or APIs."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f'Your original request was: "{turn.message}"\n'
                            f'\nThe chatbot asked: "{agent_message}"\n\n'
                            f"Answer the clarification question naturally and helpfully to accomplish your goal. "
                            f"Keep your response concise, as a real user would."
                        ),
                    },
                ],
                temperature=0,
            )
            content = response.choices[0].message.content
            return content.strip() if content else "Please proceed with sensible defaults."
    except Exception:
        pass
    return "Please proceed with sensible defaults."


@dataclass
class ConversationResult:
    """Outcome of a multi-turn, multi-skill conversation evaluation.

    ``conversation_success`` is the legacy verdict, ``context_success`` the context one; see
    the module docstring. ``context_kept_rate`` is the share of context-dependent turns
    (those with ``depends_on``, else every turn after the first) that passed in context
    terms, and ``turns_before_first_break`` how many turns passed before the first one that
    did not.
    """

    conversation_id: str
    turn_results: list[TurnResult]
    full_skill_coverage: bool
    conversation_success: bool
    total_clarification_turns: int
    # The configured per-turn clarification budget, so a reader can tell a turn that used
    # its whole allowance from one that stopped early. Every other agentic kind reports its
    # limit in detail; without this, conversation is the exception to that contract.
    max_clarification_turns: int = _DEFAULT_MAX_CLARIFICATION_TURNS
    total_steps: int = 0
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    context_success: bool = False
    context_kept_rate: float | None = None
    turns_before_first_break: int = 0
    lost_context_clarifications: int = 0
    stalled_turns: int = 0
    mode: ConversationMode = "legacy"
    judge_model: str | None = None
    # This conversation's own wall time, across every turn. One ConversationResult is one
    # run; evaluate_agentic_conversation picks the best of its K runs for best_run_latency_s.
    run_latency_s: float = 0.0
    # Set on a run that never got to its turns: a later run of K whose conversation could not
    # be created. It has no turn results and no trace, and it does not pass.
    lost: str | None = None

    def passed(self) -> bool:
        """This run's verdict: ``context_success`` in context mode, ``conversation_success`` in legacy."""
        return self.context_success if self.mode == "context" else self.conversation_success

    def turn_passed(self, tr: TurnResult) -> bool:
        """Whether one of this run's turns met the run's mode."""
        return tr.context_success if self.mode == "context" else tr.skill_success

    def turns_passed(self) -> int:
        """How many turns met this run's mode, for picking the best of several failing runs."""
        return sum(self.turn_passed(tr) for tr in self.turn_results)

    def failed_turns(self) -> list[tuple[str, list[str]]]:
        """Each turn that failed this run's mode, with why, in fixture order.

        A list, not a dict keyed by ``turn_id``: nothing makes turn ids unique, and two failing
        turns that share one must both be reported.
        """
        return [
            (tr.turn_id, tr.failure_reasons() if self.mode == "context" else tr.skill_failure_reasons())
            for tr in self.turn_results
            if not self.turn_passed(tr)
        ]

    @property
    def exit_reason(self) -> LoopExit | None:
        """Why the first failing turn stopped (CHAT_ERROR for a lost run), or None when none failed.

        ``label_runs`` and ``failed_runs`` read it, so a run lost to a chat failure is told
        apart from one whose agent answered wrongly.
        """
        if self.lost is not None:
            return LoopExit.CHAT_ERROR
        return next((tr.exit_reason for tr in self.turn_results if not self.turn_passed(tr)), None)


def _metric_creations(tool_call_events: list[ToolCallEvent]) -> list[tuple[str, bool]]:
    """(metric_id, created_new) for every successful create_metric call.

    ``create_metric`` is an upsert: on an existing id it replaces that metric and reports
    ``created_new: false``. A result without the flag counts as a creation.
    """
    out: list[tuple[str, bool]] = []
    for tc in tool_call_events:
        if tc.function_name != "create_metric" or not tc.result:
            continue
        result_data = tc.parsed_result()
        if not isinstance(result_data, dict):
            continue
        data = result_data.get("data", result_data)
        if not isinstance(data, dict) or data.get("isError"):
            continue
        metric_id = data.get("metric_id")
        if metric_id:
            out.append((metric_id, data.get("created_new") is not False))
    return out


def _created_alert_ids(tool_call_events: list[ToolCallEvent]) -> list[str]:
    """Ids of the alerts (automations) ``create_metric_alert`` calls created."""
    ids: list[str] = []
    for tc in tool_call_events:
        if tc.function_name != "create_metric_alert" or not tc.result:
            continue
        result_data = tc.parsed_result()
        if not isinstance(result_data, dict):
            continue
        nested = result_data.get("data")
        alert_id = result_data.get("id") or (nested.get("id") if isinstance(nested, dict) else None)
        if isinstance(alert_id, str) and alert_id and alert_id not in ids:
            ids.append(alert_id)
    return ids


class _WorkspaceObjects:
    """What a conversation wrote to the workspace, for cleanup once it ends.

    Deferred to the end because a later turn may ``$ref`` a metric an earlier turn created.
    A metric the agent updated in place (``created_new: false``) existed before the
    conversation, so it is reported rather than deleted.
    """

    def __init__(self) -> None:
        self.metrics: list[str] = []
        self.updated_metrics: list[str] = []
        self.alerts: list[str] = []
        # Every metric write, a repeated one included: writing a metric again can retitle it.
        self.metric_writes = 0

    def state(self) -> tuple[int, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """What the conversation has written so far; a change means a workspace listing is out of date."""
        return self.metric_writes, tuple(self.metrics), tuple(self.updated_metrics), tuple(self.alerts)

    def record(self, tool_call_events: list[ToolCallEvent]) -> None:
        for metric_id, created_new in _metric_creations(tool_call_events):
            self.metric_writes += 1
            if created_new:
                if metric_id not in self.metrics and metric_id not in self.updated_metrics:
                    self.metrics.append(metric_id)
            elif metric_id not in self.metrics and metric_id not in self.updated_metrics:
                self.updated_metrics.append(metric_id)
        for alert_id in _created_alert_ids(tool_call_events):
            if alert_id not in self.alerts:
                self.alerts.append(alert_id)

    def delete(self, sdk: GoodDataSdk, workspace_id: str) -> None:
        for alert_id in self.alerts:
            _delete_alert(sdk, workspace_id, alert_id)
        for metric_id in self.metrics:
            _delete_metric(sdk, workspace_id, metric_id)
        for metric_id in self.updated_metrics:
            print(f"[CLEANUP] Metric {metric_id} existed before the conversation and was updated in place; kept.")


def _context_summary(
    turn_results: list[TurnResult], fixture: ConversationFixture
) -> tuple[bool, float | None, int, int, int]:
    """(context_success, context_kept_rate, turns_before_first_break, lost_context, stalled)."""
    context_success = bool(turn_results) and all(tr.context_success for tr in turn_results)
    labelled = {t.turn_id for t in fixture.turns if t.depends_on}
    dependent = [tr for tr in turn_results if tr.turn_id in labelled] if labelled else turn_results[1:]
    rate = (sum(tr.context_success for tr in dependent) / len(dependent)) if dependent else None
    before_break = len(turn_results)
    for i, tr in enumerate(turn_results):
        if not tr.context_success:
            before_break = i
            break
    lost = sum(1 for tr in turn_results for c in tr.clarifications if c.lost_context is True)
    stalled = sum(1 for tr in turn_results if tr.stalled)
    return context_success, rate, before_break, lost, stalled


def _log_failed_attempt_cleanup_skipped(
    conversation_id: str,
    created: _WorkspaceObjects,
    recovered_calls: list[ToolCallEvent],
    answer_calls: list[ToolCallEvent],
) -> None:
    """Name the objects the failed attempts created that the cleanup will not delete, if any.

    One the answer created again, or the run already recorded, is deleted anyway, so it is not named.
    """
    deleted = {m for m, new in _metric_creations(answer_calls) if new} | set(_created_alert_ids(answer_calls))
    deleted |= set(created.metrics) | set(created.alerts)
    skipped = [m for m, new in _metric_creations(recovered_calls) if new]
    skipped += _created_alert_ids(recovered_calls)
    skipped = [object_id for object_id in dict.fromkeys(skipped) if object_id not in deleted]
    if skipped:
        print(
            f"[CLEANUP] not deleting {skipped}, created by failed attempts in conversation {conversation_id}: the "
            "run was handed the conversation and cannot tell its attempts from an earlier message with the same text"
        )


def run_agentic_conversation(
    host: str,
    token: str,
    workspace_id: str,
    fixture: ConversationFixture,
    max_clarification_turns: int = _DEFAULT_MAX_CLARIFICATION_TURNS,
    initial_conversation_id: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    agent_id: str | None = None,
    mode: ConversationMode | None = None,
    clarification_judge: ClarificationJudge | None = None,
    fresh_conversation_per_turn: bool = False,
    user_context: dict | None = None,
    initial_conversation_is_new: bool = False,
    client: ChatClient | None = None,
) -> ConversationResult:
    """Run one multi-turn, multi-skill conversation; ``evaluate_agentic_conversation`` repeats it K times.

    A single conversation is used for all turns in the fixture.  Each turn may
    trigger up to *max_clarification_turns* additional rounds of simulated-user
    replies before the agent produces the expected output.

    ``fresh_conversation_per_turn`` sends every turn into a new conversation instead, so the
    agent sees no history. It is the no-memory baseline a context score is calibrated
    against: context-dependent turns are expected to fail there.

    ``user_context`` is the context attached when the conversation starts; a turn's own
    ``user_context`` replaces it from that turn on.

    ``initial_conversation_is_new`` says that ``initial_conversation_id`` was created empty just before
    the call, so everything stored in it is this run's: the cleanup then also deletes what a failed
    attempt of the first message created. Leave it False for a conversation with earlier messages,
    where an earlier message with the same text can be taken for that attempt.

    A fixture with ``expects_clarification`` needs ``context`` mode: legacy mode neither sends
    ``clarifying_answers`` nor lets the clarification checks fail the item, so it raises ``ValueError``.
    So does a fixture with a dashboard turn: legacy mode answers every question with its generic
    simulated reply, so it would neither tell the editor yes nor send the turn's ``set_answers``.

    A dashboard turn with ``unsaved_dashboard_id`` raises ``ValueError`` too unless the context it
    sends is the unsaved stand-in with an empty definition id: gen-ai keeps any other id it is sent.

    ``client`` is a ChatClient the caller keeps across runs and closes itself. One client numbers
    the runs of an item in the order their conversations are first sent to, and that number names
    each run's experiment; a client per run would name every run run 0. Without it the run makes
    its own from ``host``, ``token``, ``reasoning_effort`` and ``agent_id``, and closes it. It must
    carry no default ``user_context`` (``ValueError``): the client sends its default whenever a call
    passes none, so a turn that clears its context would still send it.
    """
    run_started = time.monotonic()
    resolved_mode = resolve_conversation_mode(mode)
    graded = [t.turn_id for t in fixture.turns if t.expects_clarification is not None]
    if resolved_mode == "legacy" and graded:
        raise ValueError(
            f"turns {graded} set expects_clarification, which only context mode grades; "
            f"pass mode='context' or set {CONVERSATION_MODE_ENV_VAR}=context"
        )
    dashboard_turns = [t.turn_id for t in fixture.turns if t.expected_output_type == "dashboard"]
    if resolved_mode == "legacy" and dashboard_turns:
        raise ValueError(
            f"turns {dashboard_turns} grade a dashboard, which only context mode replies to as the dashboard "
            f"skill does; pass mode='context' or set {CONVERSATION_MODE_ENV_VAR}=context"
        )
    if client is not None and isinstance(client.user_context, dict):
        raise ValueError(
            "client must carry no default user_context: a turn that clears its context would still send it; "
            "pass the context as user_context instead"
        )
    if fresh_conversation_per_turn and initial_conversation_id is not None:
        raise ValueError("fresh_conversation_per_turn needs conversations this run creates itself")
    # Before any turn is sent: the context a turn sends follows from the run's and the turns' own.
    planned_context = user_context
    for planned in fixture.turns:
        if "user_context" in planned.model_fields_set:
            planned_context = planned.user_context
        if planned.expected_output_type == "dashboard" and not planned.relays_open_dashboard:
            _validate_unsaved_context(planned.expected_output or {}, planned_context)
    judge = clarification_judge if clarification_judge is not None else ClarificationJudge()
    owns_client = client is None
    if client is None:
        client = ChatClient(
            host=host, token=token, workspace_id=workspace_id, reasoning_effort=reasoning_effort, agent_id=agent_id
        )
    sdk = GoodDataSdk.create(host, token)
    turn_results: list[TurnResult] = []
    turn_outputs: dict[str, dict] = {}
    total_clarification_turns = 0
    total_steps = 0
    conversation_id: str = ""
    owns_conversation = False
    created = _WorkspaceObjects()
    reasoning_steps: list[str] = []
    response_id: str | None = None
    conversation_tool_call_events: list[ToolCallEvent] = []
    conversation_reasoning_step_events: list[ReasoningStepEvent] = []
    transcript: list[TranscriptEntry] = []
    # The skills active right now, mirroring the platform's own state machine: set_skills
    # REPLACES the active set rather than adding to it -- verified against the gen-ai
    # service's skill registry, and stated in the tool's own description. So a turn that
    # issues no set_skills call inherits the previous turn's set unchanged, while a turn
    # that does issue one drops whatever it left out. Tracking this as a running UNION
    # would credit a skill a later call had already switched off.
    active_skills: set[str] = set()
    # Every skill declared at any point, for full_skill_coverage. This asks a DIFFERENT
    # question from active_skills -- "did the conversation ever exercise this skill" rather
    # than "is it active now" -- so replace semantics do not apply: a skill switched on and
    # later switched off was still exercised. Deriving coverage from the per-turn final
    # declaration instead would drop any skill a turn declared and then replaced within
    # itself (across its clarification sub-turns), a false FAIL on a genuine activation.
    ever_declared_skills: set[str] = set()
    # Every send_message() call (across every logical turn AND every clarification
    # sub-turn within it) restarts call_ts/ts near 0 -- these run across the whole
    # conversation, not reset per logical turn, so every one of those calls shifts them.
    turn_offset = 0.0
    tool_index_offset = 0
    reasoning_index_offset = 0
    current_context = user_context
    # The dashboard the last dashboard turn left open, which a relaying turn sends as its context.
    open_dashboard: OpenDashboard | None = None
    # Every chart a dashboard turn authored, body by id: a later reply carries only its own.
    authored_charts: dict[str, dict] = {}
    # Every chart a reply showed the user as a visualization part, in any turn of this conversation: the
    # editor may place a chart the user saw turns ago, and a preview counts wherever it was shown. Only a
    # dashboard turn reads them.
    shown_ids: set[str] = set()
    reads_shown = any(t.expected_output_type == "dashboard" for t in fixture.turns)
    run_latency_s = 0.0

    try:
        # Whether every response stored in the conversation is this run's, so what a failed attempt created
        # can be deleted before the run has an answer of its own to bound the walk back.
        history_is_own = initial_conversation_id is None or initial_conversation_is_new
        if initial_conversation_id is not None:
            conversation_id = initial_conversation_id
        else:
            conversation_id = client.create_conversation()
            owns_conversation = True

        run_started = time.monotonic()
        conversation_swap_s = 0.0  # fresh_conversation_per_turn's delete/create, which is not the run's work
        # The harness's own reads, which are not the run's work either: the option checks' workspace
        # listing and the stored items read back for the skills of failed attempts.
        workspace_read_s = 0.0
        # The option checks' listing, with the created.state() it was read at; read again once that changes.
        workspace_listing: (
            tuple[tuple[int, tuple[str, ...], tuple[str, ...], tuple[str, ...]], WorkspaceObjects] | None
        ) = None
        for turn_index, turn in enumerate(fixture.turns):
            if fresh_conversation_per_turn and turn_index > 0:
                swap_started = time.monotonic()
                client.delete_conversation(conversation_id)
                conversation_id = client.create_conversation()
                conversation_swap_s += time.monotonic() - swap_started
                transcript = []
                active_skills = set()
                # A new conversation has shown the user nothing.
                shown_ids = set()
            # Before the skip below: a turn whose expectation cannot resolve still changed what
            # the user has attached. Only a turn that names the field changes it; null clears it.
            if "user_context" in turn.model_fields_set:
                current_context = turn.user_context
            try:
                resolved_expected = _resolve_refs(turn.expected_output, turn_outputs)
                resolved_alternatives = [
                    _resolve_refs(a, turn_outputs) or {} for a in turn.expected_output_alternatives
                ]
                resolved_tool_args = _resolve_refs(turn.expected_tool_args, turn_outputs)
                if turn.relays_open_dashboard and open_dashboard is None:
                    raise ValueError(
                        f"turn '{turn.turn_id}' relays the open dashboard, but no earlier dashboard turn left one open"
                    )
            except ValueError as exc:
                print(f"[SKIP] turn '{turn.turn_id}': {exc}")
                turn_results.append(
                    TurnResult(
                        turn_id=turn.turn_id,
                        expected_skill=turn.expected_skill,
                        skill_routing=False,
                        output_present=False,
                        no_error=False,
                        activated_skills=[],
                        # The turn never ran, so it declared nothing -- but a set carried over
                        # from an earlier turn is still active, and reporting [] here would
                        # read as "nothing was active", which is a different claim.
                        active_skills=sorted(active_skills),
                        output_correct=False,
                        # This turn's loop never ran at all -- a $ref pointing at an earlier
                        # turn's output could not be resolved, or there was no dashboard to relay.
                        # Labelling it BUDGET_EXHAUSTED (the field default) would claim it ran out
                        # of clarification turns.
                        exit_reason=LoopExit.NOT_RUN,
                        mismatches=[str(exc)],
                        depends_on=list(turn.depends_on),
                    )
                )
                continue
            # Every message of the turn carries it, its clarification replies included.
            turn_context = (
                open_dashboard_context(open_dashboard)
                if turn.relays_open_dashboard and open_dashboard is not None
                else current_context
            )
            resolved_turn = turn.model_copy(
                update={
                    "expected_output": resolved_expected,
                    "expected_output_alternatives": resolved_alternatives,
                    "expected_tool_args": resolved_tool_args,
                }
            )

            clarification_turns = 0
            all_tool_calls: list[ToolCallEvent] = []
            current_message = turn.message
            final_result: ChatResult | None = None
            records: list[ClarificationRecord] = []
            answers_left = list(turn.set_answers)
            first_reply: FirstReply | None = None
            # Structured answers: the one to send next, what they skipped, and every reply after them.
            pending_answers: tuple[str, list[dict]] | None = None
            answers_sent = False
            # Why clarifying_answers were not sent, when the loop knows it better than what is left after.
            answers_unsent: str | None = None
            matched_picks: set[str] = set()
            skipped_questions: list[dict] = []
            replies_after_answers: list[tuple[str, ChatResult, bool]] = []
            failed_attempts = 0
            attempt_skills = _FailedAttemptSkills()
            # all_tool_calls plus the set_skills calls of failed attempts, in order, for routing only:
            # the output checks read what the attempts that answered did.
            skill_calls: list[ToolCallEvent] = []
            # Every call the failed attempts of this turn stored, for forbidden_skills / forbidden_tools:
            # what ran counts, even when the retry declared other skills.
            failed_attempt_calls: list[ToolCallEvent] = []
            # The prose of each reply of this turn, with the reply it came from, for the dashboard checks
            # that read every reply of the turn and not only the one that produced the dashboard.
            turn_prose: list[tuple[ChatResult, str]] = []

            # Defaults to BUDGET_EXHAUSTED: every other exit assigns explicitly, so a loop
            # that simply runs out of range() is labelled correctly with no trailing else.
            turn_exit = LoopExit.BUDGET_EXHAUSTED
            for _iter in range(max_clarification_turns + 1):
                transcript.append(TranscriptEntry("user", current_message))
                incomplete = False
                follows_answers = pending_answers is not None
                is_first_reply = False
                try:
                    if pending_answers is not None:
                        questions_item_id, answers = pending_answers
                        pending_answers = None
                        chat_result = client.send_clarifying_answers(
                            conversation_id, questions_item_id, answers, user_context=turn_context
                        )
                    else:
                        chat_result = client.send_message(conversation_id, current_message, user_context=turn_context)
                except TurnIncompleteError as exc:
                    chat_result = exc.partial_result or ChatResult()
                    incomplete = True
                except ChatError as exc:
                    # Recorded rather than raised so the turns already completed keep their
                    # results, and so this turn is distinguishable from one where the agent
                    # simply failed to produce output. no_error below reads this back.
                    print(f"[CHAT] send_message failed for conversation {conversation_id}: {exc}")
                    partial = exc.partial_result
                    if partial is not None:
                        failed_attempts += partial.failed_attempts
                        # The next turn starts from the skills this one left active, and the
                        # cleanup deletes what the failed attempts created.
                        recovered = recover_failed_attempts(client, conversation_id, partial, response_id)
                        workspace_read_s += recovered.read_s
                        if history_is_own or response_id is not None:
                            created.record(recovered.calls)
                            failed_attempt_calls.extend(recovered.calls)
                        else:
                            _log_failed_attempt_cleanup_skipped(
                                conversation_id, created, recovered.calls, partial.tool_call_events or []
                            )
                        skill_calls.extend(attempt_skills.take(partial, recovered))
                        # Shifted and indexed exactly as a completed turn is, before anything
                        # reads the events. What the stream managed to deliver before it died
                        # is still this turn's work: left raw, its `call_ts` would restart near
                        # zero and its indexes at zero, so `timeline_detail` would report a
                        # late turn as overlapping the first one. The steps count for the same
                        # reason -- they were taken.
                        total_steps += partial.reasoning_step_count
                        turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
                            partial,
                            turn_offset=turn_offset,
                            tool_index_offset=tool_index_offset,
                            reasoning_index_offset=reasoning_index_offset,
                        )
                        # The stream can die after create_metric ran server-side; keep what
                        # the accumulator saw so the cleanup still knows what to delete.
                        created.record(partial.tool_call_events or [])
                        final_result = partial
                        all_tool_calls.extend(partial.tool_call_events or [])
                        skill_calls.extend(partial.tool_call_events or [])
                        conversation_tool_call_events.extend(partial.tool_call_events or [])
                        conversation_reasoning_step_events.extend(partial.reasoning_step_events or [])
                        reasoning_steps.extend(partial.reasoning_steps or [])
                        response_id = partial.response_id or response_id
                    turn_exit = chat_failure_exit(exc)
                    break
                final_result = chat_result
                failed_attempts += chat_result.failed_attempts
                recovered = recover_failed_attempts(client, conversation_id, chat_result, response_id)
                workspace_read_s += recovered.read_s
                # Deleted only when the walk back cannot reach a response this run did not get: before
                # the run's first answer, an earlier message with the same text in a conversation it
                # was handed with history is not its own.
                if history_is_own or response_id is not None:
                    created.record(recovered.calls)
                    failed_attempt_calls.extend(recovered.calls)
                else:
                    _log_failed_attempt_cleanup_skipped(
                        conversation_id, created, recovered.calls, chat_result.tool_call_events or []
                    )
                skill_calls.extend(attempt_skills.take(chat_result, recovered))
                total_steps += chat_result.reasoning_step_count
                turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
                    chat_result,
                    turn_offset=turn_offset,
                    tool_index_offset=tool_index_offset,
                    reasoning_index_offset=reasoning_index_offset,
                )
                all_tool_calls.extend(chat_result.tool_call_events or [])
                skill_calls.extend(chat_result.tool_call_events or [])
                created.record(chat_result.tool_call_events or [])
                conversation_tool_call_events.extend(chat_result.tool_call_events or [])
                conversation_reasoning_step_events.extend(chat_result.reasoning_step_events or [])
                reasoning_steps.extend(chat_result.reasoning_steps or [])
                response_id = chat_result.response_id or response_id
                if reads_shown:
                    shown_ids |= _shown_visualization_ids(chat_result)
                turn_prose.append((chat_result, (chat_result.text_response or "").strip()))
                # A dashboard a failed attempt of this turn drafted, which this reply shows without a call.
                reply_recovered = (
                    _recovered_dashboard_call(resolved_turn.expected_output, chat_result, failed_attempt_calls)
                    if resolved_turn.expected_output_type == "dashboard" and resolved_turn.expected_output
                    else []
                )
                reply_has_output = _check_output_present(resolved_turn, chat_result, reply_recovered)

                response_text = (chat_result.text_response or "").strip()
                if not response_text and chat_result.alert_proposals:
                    response_text = render_alert_proposal(chat_result.alert_proposals[-1])
                if not response_text:
                    response_text = render_answer_text(chat_result)
                transcript.append(
                    TranscriptEntry(
                        "assistant", " ".join(p for p in (response_text, summarize_visualizations(chat_result)) if p)
                    )
                )
                # A reply the server cut short is a stall the loop nudges past, so the next one is the first reply.
                if first_reply is None and not incomplete:
                    asked_in_text = not reply_has_output and _asks(resolved_turn, chat_result, response_text, shown_ids)
                    first_reply = read_first_reply(chat_result, asked_in_text=asked_in_text)
                    is_first_reply = True
                # The questionnaire clarifying_answers would answer, when this reply carries it.
                answerable = (
                    turn.clarifying_answers is not None and is_first_reply and has_structured_question(chat_result)
                )
                if answers_sent:
                    reply_kind = (
                        "output"
                        if reply_has_output
                        else _classify_turn_reply(resolved_turn, chat_result, response_text, shown_ids)
                    )
                    replies_after_answers.append((reply_kind, chat_result, follows_answers))

                if reply_has_output:
                    if incomplete:
                        records.append(ClarificationRecord(kind="turn_incomplete", agent_message=clip(response_text)))
                    if answerable:
                        answers_unsent = "the first reply delivered the output with its questionnaire, so nothing waited on the answers"
                    turn_exit = LoopExit.SUCCESS
                    break

                # `incomplete` is excluded deliberately: a turn the server cut short is a
                # known stall with its own nudge path below, not an agent that said nothing.
                if not incomplete and not response_text and not chat_result.tool_call_events:
                    turn_exit = LoopExit.AGENT_SILENT
                    break

                kind: ReplyRecordKind = (
                    "turn_incomplete"
                    if incomplete
                    else _classify_turn_reply(resolved_turn, chat_result, response_text, shown_ids)
                )
                if (
                    resolved_mode == "legacy"
                    and not incomplete
                    and not response_text
                    and not chat_result.tool_call_events
                ):
                    records.append(ClarificationRecord(kind="no_action", agent_message=""))
                    break
                record = ClarificationRecord(kind=kind, agent_message=clip(response_text))
                if kind == "question":
                    # transcript ends [..., user: current_message, assistant: this reply].
                    history, latest = render_transcript(transcript[:-2]), current_message
                    record.judge_input = judge_prompt(history, latest, response_text)
                    verdict = judge.judge(history, latest, response_text)
                    record.lost_context = verdict.lost_context
                    record.reasoning = verdict.reasoning
                    record.judge_error = verdict.error
                # A second stall in the same turn ends it: one push is what a user gives.
                second_stall = (
                    resolved_mode == "context"
                    and kind in ("no_action", "turn_incomplete")
                    and any(r.kind in ("no_action", "turn_incomplete") for r in records)
                )
                if clarification_turns >= max_clarification_turns or second_stall:
                    if answerable:
                        answers_unsent = (
                            f"the clarification budget ({max_clarification_turns}) ended the turn "
                            "before clarifying_answers were sent"
                        )
                    records.append(record)
                    break

                if resolved_mode == "legacy":
                    reply = _get_sim_user_response(response_text, resolved_turn, resolved_expected)
                elif kind == "confirmation":
                    reply = CONFIRMATION_REPLY
                elif kind in ("no_action", "turn_incomplete"):
                    reply = NUDGE_MESSAGE
                # Before restating: the fixture expects this question, so a lost_context verdict on it
                # must not send the picks to a later questionnaire.
                elif answerable and turn.clarifying_answers is not None and chat_result.clarifying_questions_item_id:
                    built = build_clarifying_answers(chat_result, turn.clarifying_answers)
                    matched_picks.update(built.matched_picks)
                    skipped_questions = built.skipped
                    pending_answers = (chat_result.clarifying_questions_item_id, built.answers)
                    answers_sent = True
                    reply = built.render()
                elif record.lost_context is True and not any(r.lost_context is True for r in records):
                    # Once per turn, so a judge mistake cannot loop the user on restating.
                    reply = reply_restating(render_transcript(transcript[:-1]), response_text)
                elif answers_left:
                    reply = answers_left.pop(0)
                else:
                    reply = reply_from_facts(render_transcript(transcript[:-1]), response_text, turn.set_answers)
                if answerable and not answers_sent:
                    answers_unsent = "the first reply's questionnaire has no itemId to send clarifying_answers to"
                record.reply = clip(reply)
                records.append(record)

                clarification_turns += 1
                total_clarification_turns += 1
                current_message = reply

            # `declared` is what THIS turn's final set_skills call asked for (None when it
            # made no call); `active_skills` is what is actually active during the turn. No
            # call carries the previous set over; a call replaces it outright, including
            # when it declares an empty list. See active_skills' declaration above.
            declarations = _set_skills_declarations(skill_calls)
            for declaration in declarations:
                ever_declared_skills.update(declaration)
            declared = declarations[-1] if declarations else None
            if declared is not None:
                active_skills = set(declared)
            skill_routing = turn.expected_skill is None or turn.expected_skill in active_skills
            turn_declared = {
                skill
                for declaration in [*declarations, *_set_skills_declarations(failed_attempt_calls)]
                for skill in declaration
            }
            turn_tools = {tc.function_name for tc in [*all_tool_calls, *failed_attempt_calls]}
            forbidden_used = sorted(turn_declared & set(turn.forbidden_skills)) + sorted(
                turn_tools & set(turn.forbidden_tools)
            )
            # A dashboard a failed attempt drafted, which the retry's reply shows without a call of its own.
            recovered_output = (
                _recovered_dashboard_call(resolved_turn.expected_output, final_result, failed_attempt_calls)
                if final_result and resolved_turn.expected_output_type == "dashboard" and resolved_turn.expected_output
                else []
            )
            output_present = (
                _check_output_present(resolved_turn, final_result, recovered_output) if final_result else False
            )
            output_correct: bool | None = None
            mismatches: list[str] = []
            if final_result and output_present:
                if resolved_turn.expected_output_type == "dashboard" and resolved_turn.expected_output:
                    # Every reply's charts: the editor shows a chart in one reply, or turn, and places it later.
                    output_correct, mismatches = _dashboard_mismatches(
                        resolved_turn.expected_output,
                        final_result,
                        [*all_tool_calls, *recovered_output],
                        frozenset(shown_ids),
                        authored_charts,
                        [prose for result, prose in turn_prose if prose and result is not final_result],
                    )
                else:
                    output_correct, mismatches = _check_output_correct(resolved_turn, final_result, all_tool_calls)

            # A turn with no complete reply has nothing to read; its chat error or missing output fails it.
            clarification_correct: bool | None = None
            clarification_problems: list[str] = []
            clarification_ungraded: str | None = None
            if turn.expects_clarification is not None and first_reply is not None:
                checks_options = (
                    turn.clarifying_options_grounded
                    or turn.clarifying_option_titles is not None
                    or turn.clarifying_option_objects is not None
                )
                checks_option_objects = checks_options and first_reply.has_options
                # A reply names a skipped option that references an object by the object's title.
                # Read only when titles decide it: a reply that names every skipped option otherwise needs none.
                reads_skipped_titles = (
                    turn.states_skipped_assumption
                    and answers_sent
                    and skipped_needing_titles(skipped_questions, replies_after_answers)
                )
                workspace_objects: WorkspaceObjects | None = None
                titles_unreadable: str | None = None
                # Only a questionnaire with options has anything to check. The listing is kept for the run
                # and read again once a turn has written to the workspace, since an option can name an
                # object an earlier turn created.
                if checks_option_objects or reads_skipped_titles:
                    written = created.state()
                    if workspace_listing is None or workspace_listing[0] != written:
                        read_started = time.monotonic()
                        try:
                            workspace_listing = (written, fetch_workspace_objects(sdk, workspace_id))
                        except Exception as exc:  # never a pass: options unchecked, titles missing from the failure
                            workspace_listing = None
                            print(f"[CLARIFICATION] workspace objects not readable: {exc}")
                            if checks_option_objects:
                                clarification_ungraded = (
                                    f"workspace objects not readable, options left unchecked: {exc}"
                                )
                            if reads_skipped_titles:
                                titles_unreadable = f"{type(exc).__name__}: {exc}"
                        workspace_read_s += time.monotonic() - read_started
                    if workspace_listing is not None:
                        workspace_objects = workspace_listing[1]
                clarification_problems = clarification_mismatches(
                    first_reply,
                    expects_clarification=turn.expects_clarification,
                    expected_form=turn.expected_clarification_form,
                    max_questions=turn.max_clarifying_questions,
                    objects=workspace_objects,
                    grounded=turn.clarifying_options_grounded,
                    titled_as=turn.clarifying_option_titles,
                    candidates=turn.clarifying_option_objects,
                    reads_questionnaire=turn.reads_questionnaire,
                )
                if turn.clarifying_answers is not None and not answers_sent:
                    # Every check after the answers would pass with nothing to read.
                    if answers_unsent is None:
                        answers_unsent = (
                            "the first reply asked no questionnaire to answer"
                            if first_reply.form != "questionnaire"
                            else "the turn ended before clarifying_answers were sent"
                        )
                    clarification_problems.append(f"clarifying_answers not sent: {answers_unsent}")
                if turn.clarifying_answers is not None and answers_sent:
                    clarification_problems += after_answers_mismatches(
                        unmatched_picks=[p.label for p in turn.clarifying_answers if p.label not in matched_picks],
                        skipped=skipped_questions,
                        replies_after=replies_after_answers,
                        states_skipped_assumption=turn.states_skipped_assumption,
                        skipped_questions_not_reasked=turn.skipped_questions_not_reasked,
                        expects_confirmation_after_answers=turn.expects_confirmation_after_answers,
                        objects=workspace_objects,
                        titles_unreadable=titles_unreadable,
                    )
                if clarification_problems:
                    clarification_correct = False
                elif clarification_ungraded is None:
                    clarification_correct = True

            # Capture metric output for $ref resolution in subsequent turns.
            if final_result and turn.expected_output_type == "metric":
                metric_data = _extract_metric_result(all_tool_calls)
                if metric_data:
                    turn_outputs[turn.turn_id] = metric_data
            # The dashboard the user now has open, for a later relaying turn and for $ref.
            dashboard_expected = (
                resolved_turn.expected_output if resolved_turn.expected_output_type == "dashboard" else None
            )
            if final_result and output_present and dashboard_expected is not None:
                produced = _dashboard_output(dashboard_expected, final_result, [*all_tool_calls, *recovered_output])
                if produced is not None:
                    authored_charts.update(_authored_in(produced))
                sent_open = _sent_dashboard_id(turn_context)
                opened = _opened_dashboard(dashboard_expected, produced, sent_open) if produced else None
                if opened is not None:
                    open_dashboard = opened
                    turn_outputs[turn.turn_id] = {
                        "dashboard_id": opened.dashboard_id,
                        "title": opened.document.get("title") or "",
                    }
                else:
                    print(f"[DASHBOARD] turn '{turn.turn_id}' produced no dashboard to open; the last one stays open")

            turn_results.append(
                TurnResult(
                    turn_id=turn.turn_id,
                    expected_skill=turn.expected_skill,
                    skill_routing=skill_routing,
                    output_present=output_present,
                    # A chat fault used to escape the whole run, so reaching here did mean no
                    # error. Now that it is caught and recorded, this has to read it back --
                    # otherwise a turn whose chat call failed reports no_error=True.
                    no_error=turn_exit not in CHAT_FAILURE_EXITS,
                    activated_skills=declared or [],
                    active_skills=sorted(active_skills),
                    clarification_turns_used=clarification_turns,
                    output_correct=output_correct,
                    exit_reason=turn_exit,
                    mismatches=mismatches,
                    clarifications=records,
                    depends_on=list(turn.depends_on),
                    clarification_correct=clarification_correct,
                    clarification_mismatches=clarification_problems,
                    clarification_ungraded=clarification_ungraded,
                    failed_attempts=failed_attempts,
                    skills_from_failed_attempts=attempt_skills.declared,
                    skills_unconfirmed=attempt_skills.unconfirmed,
                    forbidden_used=forbidden_used,
                    skills_unreadable=attempt_skills.unreadable,
                )
            )

        # Taken here, not after the finally: its cleanup is not part of the run.
        run_latency_s = time.monotonic() - run_started - conversation_swap_s - workspace_read_s
    finally:
        if owns_conversation and conversation_id:
            client.delete_conversation(conversation_id)
        created.delete(sdk, workspace_id)
        if owns_client:
            client.close()

    # Not derived from TurnResult.activated_skills: that field carries only each turn's FINAL
    # declaration, so a skill replaced within its own turn is absent from it despite having
    # been activated. See ever_declared_skills' declaration above.
    full_skill_coverage = set(fixture.expected_skills).issubset(ever_declared_skills)
    conversation_success = all(tr.skill_success for tr in turn_results)
    context_success, kept_rate, before_break, lost, stalled = _context_summary(turn_results, fixture)
    judged = any(c.kind == "question" for tr in turn_results for c in tr.clarifications)

    return ConversationResult(
        conversation_id=conversation_id,
        turn_results=turn_results,
        full_skill_coverage=full_skill_coverage,
        conversation_success=conversation_success,
        total_clarification_turns=total_clarification_turns,
        max_clarification_turns=max_clarification_turns,
        total_steps=total_steps,
        reasoning_steps=reasoning_steps,
        response_id=response_id,
        tool_call_events=conversation_tool_call_events,
        reasoning_step_events=conversation_reasoning_step_events,
        context_success=context_success,
        context_kept_rate=kept_rate,
        turns_before_first_break=before_break,
        lost_context_clarifications=lost,
        stalled_turns=stalled,
        mode=resolved_mode,
        judge_model=judge.model_name if judged else None,
        run_latency_s=run_latency_s,
    )


def _conversation_detail(result: ConversationResult) -> dict:
    return agentic_detail(
        result.tool_call_events,
        result.reasoning_step_events,
        mode=result.mode,
        full_skill_coverage=result.full_skill_coverage,
        conversation_success=result.conversation_success,
        context_success=result.context_success,
        context_kept_rate=result.context_kept_rate,
        turns_before_first_break=result.turns_before_first_break,
        lost_context_clarifications=result.lost_context_clarifications,
        stalled_turns=result.stalled_turns,
        total_clarification_turns=result.total_clarification_turns,
        max_clarification_turns=result.max_clarification_turns,
        judge_model=result.judge_model,
        turns=[tr.detail() for tr in result.turn_results],
    )


class ConversationAssertionError(AgenticAssertionError):
    """Raised when a conversation evaluation fails."""


def _failed_checks(run: ConversationResult) -> list[dict]:
    """One record per turn that failed the run's mode, named ``turn_<id>``, its reasons as the actual value.

    Its part is ``reasons``: they can quote the agent's questions and the expected output, which
    a redacted report drops.

    A lost run has no turns to name, so its one record is ``conversation``, with why it was lost.
    """
    if run.lost is not None:
        return failed_check_records([FailedCheck("conversation", actual=run.lost)])
    return failed_check_records(
        FailedCheck(f"turn_{turn_id}", part="reasons", actual=reasons) for turn_id, reasons in run.failed_turns()
    )


def _lost_run(
    exc: httpx.HTTPError | ValueError, mode: ConversationMode, max_clarification_turns: int
) -> ConversationResult:
    """The failed result of a later run whose conversation could not be created."""
    return ConversationResult(
        conversation_id="",
        turn_results=[],
        full_skill_coverage=False,
        conversation_success=False,
        total_clarification_turns=0,
        max_clarification_turns=max_clarification_turns,
        mode=mode,
        lost=_lost_reason(exc),
    )


def _lost_reason(exc: httpx.HTTPError | ValueError) -> str:
    """Why a run could not start, without the request URL or response body the exception carries.

    The reason goes into the run's failed checks, which a redacted report keeps: the URL names
    the host and workspace, and the body can echo anything. The console line keeps the full text.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTPStatusError: HTTP {exc.response.status_code}"
    if isinstance(exc, ValueError):
        return "ValueError: the create response had no usable conversation id"
    return type(exc).__name__


def evaluate_agentic_conversation(
    host: str,
    token: str,
    workspace_id: str,
    fixture: ConversationFixture,
    max_clarification_turns: int = _DEFAULT_MAX_CLARIFICATION_TURNS,
    initial_conversation_id: str | None = None,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "conversation",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    mode: ConversationMode | None = None,
    clarification_judge: ClarificationJudge | None = None,
    user_context: dict | None = None,
    initial_conversation_is_new: bool = False,
    k: int = _DEFAULT_K,
    gate: EvalGate = DEFAULT_GATE,
) -> AgenticEvalOutcome:
    """Run the conversation K times, log to Langfuse, and raise on failure.

    Each run is a whole conversation of its own: the fixture's turns from the first, in a new
    conversation, with the metrics and alerts the run created deleted before the next one starts.
    An existing object the agent changed in place stays changed, and a delete that fails leaves
    its object for the next run, as between the runs of every kind that creates objects. Only
    the first run uses ``initial_conversation_id`` (and ``initial_conversation_is_new``); the
    others create theirs.

    A later run whose conversation cannot be created (a 5xx after its retries, say) is recorded
    as a failed run and the others go on, so the runs already finished are kept. Anything else a
    run raises propagates, as does a first run that cannot start: with nothing finished there is
    nothing to keep.

    ``mode`` (default: ``GD_EVAL_CONVERSATION_MODE``, else ``legacy``) picks the verdict a run
    passes on; both are always scored. ``gate`` decides the item over the runs: ``any`` passes when
    one run passed (pass@K), ``power`` only when every run did (pass^K).

    Returns the best run's outcome (reasoning_steps, conversation_id, response_id, detail) as an
    AgenticEvalOutcome on success; on failure the same values are attached to the raised
    exception, so callers can retrieve them either way. The best run is a passing one when any
    passed, else the one with the most turns passing, the earliest on a tie.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    resolved_mode = resolve_conversation_mode(mode)
    identity = RunIdentity(
        host,
        token,
        workspace_id,
        dataset_name or fixture.dataset_name,
        run_timestamp,
        model_version_override,
        run_metadata_extra,
        reasoning_effort,
    )
    langfuse, window_start, scope = open_item_trace(langfuse, identity, dataset_item_id, suffix_runs=k > 1)
    runs: list[ConversationResult] = []
    # One client for every run, so it numbers them 0..K-1 (see run_agentic_conversation's ``client``).
    client = ChatClient(
        host=host, token=token, workspace_id=workspace_id, reasoning_effort=reasoning_effort, agent_id=agent_id
    )
    try:
        with item_scope(scope):
            for run_index in range(k):
                first = run_index == 0
                # The first run starts as it always has: from the handed conversation, or one
                # run_agentic_conversation creates and deletes. A later run's conversation is
                # created here, so that only a failure to start it is caught: anything the run
                # itself raises still propagates.
                conversation_id = initial_conversation_id if first else None
                if not first:
                    try:
                        conversation_id = client.create_conversation()
                    # What a failed create raises: an HTTP status or transport error after its
                    # retries, or a response without a conversation id. Anything else is a fault
                    # here, not a lost run, and must not hide behind an earlier passing run.
                    except (httpx.HTTPError, ValueError) as exc:
                        print(f"[RUN] run {run_index + 1}/{k} of {fixture.id} could not start: {exc}")
                        runs.append(_lost_run(exc, resolved_mode, max_clarification_turns))
                        continue
                    # Its scores go to run_index, so its trace must be joined under that run too,
                    # not under its place in first-send order, which a lost run before it shifts.
                    client.name_run(conversation_id, run_index)
                try:
                    runs.append(
                        run_agentic_conversation(
                            host=host,
                            token=token,
                            workspace_id=workspace_id,
                            fixture=fixture,
                            max_clarification_turns=max_clarification_turns,
                            initial_conversation_id=conversation_id,
                            initial_conversation_is_new=initial_conversation_is_new if first else True,
                            reasoning_effort=reasoning_effort,
                            agent_id=agent_id,
                            mode=resolved_mode,
                            clarification_judge=clarification_judge,
                            user_context=user_context,
                            client=client,
                        )
                    )
                finally:
                    if not first and conversation_id:
                        client.delete_conversation(conversation_id)
    finally:
        client.close()

    pass_at_k = any(run.passed() for run in runs)
    pass_power_k = all(run.passed() for run in runs)
    run_labels = label_runs(runs, passed=ConversationResult.passed)

    if langfuse is not None and dataset_item_id:
        # Pinned on the calling thread: a deferred poll must not widen its query window.
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(runs), gate=gate)
            for run_idx, result in enumerate(runs):
                # A lost run has no conversation, so no trace to score.
                if result.lost is None:
                    _write_run_scores(ctx, run_idx, result, gate=gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k)

        # Before the pass@K raise: a failing item's scores are the ones worth having.
        submit_trace_scoring(
            submit_trace_link,
            identity,
            langfuse=langfuse,
            dataset_item_id=dataset_item_id,
            conversation_ids=[run.conversation_id for run in runs if run.lost is None],
            window_start=window_start,
            window_end=window_end,
            suffix_runs=k > 1,
            write_scores=_write_scores,
            scope=scope,
            item_input=fixture.turns[0].message if fixture.turns else fixture.id,
        )

    # max() keeps the first of equal keys, so a tie goes to the earliest run.
    best = max(runs, key=lambda run: (run.passed(), run.turns_passed()))
    detail = _conversation_detail(best)
    failed_runs = build_failed_runs(runs, labels=run_labels, detail=_conversation_detail, failed_checks=_failed_checks)
    runs_passed = sum(1 for run in runs if run.passed())
    # A lost run never ran, so it has no latency: a 0.0 would pull the multi-turn figures down.
    run_latencies_s = [run.run_latency_s for run in runs if run.lost is None]

    if not gate_passed(gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k):
        # The head already names every failing run's turns, from failed_runs.
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        if resolved_mode == "context":
            message = f"Conversation assertion failed (context). {gate_note}"
        else:
            message = f"Conversation assertion failed. {gate_note} full_skill_coverage={best.full_skill_coverage}."
        raise_agentic_failure(
            ConversationAssertionError,
            message,
            harness_error=run_labels.harness_error_record,
            shadow=run_labels.shadow(gate),
            reasoning_steps=best.reasoning_steps,
            conversation_id=best.conversation_id,
            response_id=best.response_id,
            detail=detail,
            runs_passed=runs_passed,
            runs_effective=len(runs),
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
        runs_effective=len(runs),
        failed_runs=failed_runs,
        run_latencies_s=run_latencies_s,
        best_run_latency_s=best.run_latency_s,
    )


def _write_run_scores(
    ctx: RunTraceContext,
    run_idx: int,
    result: ConversationResult,
    *,
    gate: EvalGate,
    pass_at_k: bool,
    pass_power_k: bool,
) -> None:
    """One run's scores on its own trace; the gate scores carry the item's verdict, as every K-run kind's do."""
    pt = ctx.trace(result.conversation_id)
    with ctx.observe(
        pt,
        run_idx,
        conversation_id=result.conversation_id,
        output={
            "mode": result.mode,
            "conversation_success": result.conversation_success,
            "context_success": result.context_success,
            "full_skill_coverage": result.full_skill_coverage,
            # A list, as failed_turns() is: turns sharing an id must not collapse into one entry.
            "failed_turns": [{"turn_id": turn_id, "reasons": reasons} for turn_id, reasons in result.failed_turns()],
        },
    ) as tid:
        ctx.score(tid, name="conversation_success", value=float(result.conversation_success), data_type="BOOLEAN")
        ctx.score(tid, name="context_success", value=float(result.context_success), data_type="BOOLEAN")
        ctx.score(tid, name="full_skill_coverage", value=float(result.full_skill_coverage), data_type="BOOLEAN")
        if result.context_kept_rate is not None:
            ctx.score(tid, name="context_kept_rate", value=result.context_kept_rate, data_type="NUMERIC")
        ctx.score(tid, name="turns_before_first_break", value=result.turns_before_first_break, data_type="NUMERIC")
        ctx.score(
            tid, name="lost_context_clarifications", value=result.lost_context_clarifications, data_type="NUMERIC"
        )
        ctx.score(tid, name="stalled_turns", value=result.stalled_turns, data_type="NUMERIC")
        # One turn per fixture turn, plus every simulated-user round the agent triggered.
        # The clarification count alone hides how much of the conversation the fixture
        # asked for, so the comparison needs the total.
        ctx.score(
            tid,
            name="turns",
            value=len(result.turn_results) + result.total_clarification_turns,
            data_type="NUMERIC",
        )
        ctx.score(tid, name="steps", value=result.total_steps, data_type="NUMERIC")
        ctx.score(tid, name="clarification_turns", value=result.total_clarification_turns, data_type="NUMERIC")
        # Reports read gate_passed first; it must be the verdict the item raised on.
        log_gate_scores(ctx, tid, gate=gate, pass_at_k=pass_at_k, pass_power_k=pass_power_k)
        for tr in result.turn_results:
            ctx.score(tid, name=f"turn_{tr.turn_id}_skill_success", value=float(tr.skill_success), data_type="BOOLEAN")
            if tr.clarification_correct is not None:
                ctx.score(
                    tid,
                    name=f"turn_{tr.turn_id}_clarification_correct",
                    value=float(tr.clarification_correct),
                    data_type="BOOLEAN",
                )
        strict_checks = {
            "conversation_success": result.conversation_success,
            "full_skill_coverage": result.full_skill_coverage,
        }
        if result.mode == "context":
            strict_checks["context_success"] = result.context_success
        ctx.quality(
            tid,
            strict_checks=strict_checks,
            latency_sec=pt.latency if pt else None,
            cost_usd=pt.total_cost if pt else None,
        )
