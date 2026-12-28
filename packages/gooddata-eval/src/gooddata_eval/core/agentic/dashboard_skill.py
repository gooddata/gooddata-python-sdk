# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic dashboard-skill evaluation runner."""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import jsonpatch
from pydantic import ValidationError

from gooddata_eval.core._expectation import is_exact_string, require_object_type
from gooddata_eval.core.agentic._clarification import all_questions
from gooddata_eval.core.agentic._conversation_context import (
    CONFIRMATION_REPLY,
    classify_edit_reply,
    classify_reply,
    clip,
    with_follow_up,
)
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import failed_checks_from
from gooddata_eval.core.agentic._filters import describe_selection, same_unordered_values, selection_of
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._new_charts import (
    authored_charts,
    new_chart_filter_misses,
    validate_new_chart_filters,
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
from gooddata_eval.core.chat.failed_attempts import recover_failed_attempts
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID, ChatClient, ChatError
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.granularity import canonical_date_uri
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
    build_latency_breakdown,
    shift_and_index_events,
)
from gooddata_eval.core.scoring import (
    AAC_VISUALIZATION_TYPES,
    get_dimension_uri_set,
    get_metric_uri_set,
    same_viz_type,
)
from gooddata_eval.core.timing import PhaseTimings, log_timer, run_latency_s, sum_timings

_DEFAULT_K = 1
# Matches kda_skill and visualization. The reply this loop sends is built from the expectation
# and is byte-identical every turn, so the extra rounds are not there to say anything new --
# they are slack for a turn that answered without drafting, which can happen for reasons that
# are not the model's. A turn that comes back with nothing at all does not consume the slack:
# the loop ends there rather than replying into silence. Fewer than metric_skill's seven
# because those rounds do carry new content, its reply being generated per turn by an LLM.
#
# Only creation ever reaches the later rounds. The creation reply names charts and a date range
# and answers nothing a rename or a resize could have asked, so an edit that asks back is
# answered once with its fixture's `clarification_reply`, and stops there when it has none or
# asks again. An edit that only asks to go ahead is told yes, which spends no reply.
#
# The cost of the slack is that four turns at ChatClient's 300s read timeout exceed the 720s
# per-test timeout gdc-nas derives for a k=1 dataset, so a run that stalls on every turn is cut
# short by pytest rather than by this loop. Measured turns are nowhere near that -- a two-turn
# case completes in about four minutes -- so the ceiling only binds when something is already
# badly wrong.
_DEFAULT_MAX_ITERATIONS = 4

_DRAFT_TOOL = "draft_dashboard"
_PATCH_TOOL = "patch_dashboard"
_SET_SKILLS_TOOL = "set_skills"
_BUILDER_SKILL = "dashboard_builder"
_EDITOR_SKILL = "dashboard_editor"
# The expectation's `type` is the only switch between creating and editing: it selects the
# response part to read, the tool that must have succeeded, and the skill that must have been
# activated. There is no "either one" case -- an edit fixture that routes to the builder is a
# failure, not an alternative route to the same answer.
_PATCH_TYPE = "dashboardPatch"


def _norm(text: str) -> str:
    """Case- and whitespace-insensitive form used for every title comparison."""
    return " ".join(text.split()).casefold()


def _extract_tool_result(tool_call_events: list[ToolCallEvent], tool_name: str) -> dict | None:
    """Result payload of the ``tool_name`` call that produced the response.

    Takes the most recent *successful* call: when the agent retries after a rejected
    draft, the earlier failed attempt must not shadow the one that worked.
    """
    for tc in reversed(tool_call_events):
        if tc.function_name != tool_name or not tc.result:
            continue
        result_data = tc.parsed_result()
        if not isinstance(result_data, dict):
            continue
        payload = result_data.get("data", result_data)
        if not isinstance(payload, dict) or payload.get("status") != "success":
            continue
        return payload
    return None


def _skill_activated(tool_call_events: list[ToolCallEvent], skill: str) -> bool:
    """Whether the run's skill routing landed on ``skill``.

    Gated, because the expectation's type names one skill and only one: a creation fixture
    answered by the editor, or an edit fixture answered by the builder, is a routing failure
    even when the dashboard that comes back looks plausible. It also names the failure -- a
    mis-route reads as a mis-route instead of as a model that simply produced nothing.

    A run that never routed passes. Absence of a ``set_skills`` call is absence of evidence,
    not evidence of a mis-route, and there are two ways to reach it that say nothing about the
    model: gen-ai omits the call for an agent whose skills are pinned
    (``include_set_skills=not resolved_pinned_skills``), and a run continuing an existing
    conversation through ``initial_conversation_id`` can have routed in a turn this run never
    saw. Failing those would fail the case for the harness's configuration.
    """
    routed = False
    for tc in tool_call_events:
        if tc.function_name != _SET_SKILLS_TOOL or not tc.result:
            continue
        result_data = tc.parsed_result()
        if not isinstance(result_data, dict):
            continue
        payload = result_data.get("data", result_data)
        skills = payload.get("skills_to_activate") if isinstance(payload, dict) else None
        if not isinstance(skills, list):
            continue
        routed = True
        if skill in skills:
            return True
    return not routed


def _is_edit(expected_output: dict) -> bool:
    """Whether the expectation describes an edit rather than a fresh dashboard."""
    return _expected_type(expected_output) == _PATCH_TYPE


def _required_skill(expected_output: dict) -> str:
    """The skill the run must have activated, decided by the expectation's type."""
    return _EDITOR_SKILL if _is_edit(expected_output) else _BUILDER_SKILL


def _producing_tool(expected_output: dict) -> str:
    """The tool whose successful call the response must come from."""
    return _PATCH_TOOL if _is_edit(expected_output) else _DRAFT_TOOL


def _expected_type(expected_output: dict) -> str:
    """The response part the expectation names. One source, so message and lookup agree."""
    return str(expected_output.get("type") or "dashboard")


def _extract_dashboard_part(chat_result: ChatResult, part_type: str) -> dict | None:
    """The response part of ``part_type``, e.g. ``dashboard``.

    That type is in the SSE client's known-part set but has no dedicated accumulator, so it
    arrives in ``unhandled_parts`` verbatim and is read back by type. Taken from the end for
    the same reason ``_extract_tool_result`` does: a turn that drafts and then refines must
    be read as the state it left behind, not the one it passed through.
    """
    for part in reversed(chat_result.unhandled_parts):
        if isinstance(part, dict) and part.get("type") == part_type:
            return part
    return None


def _recovered_producing_result(
    recovered_calls: list[ToolCallEvent], chat_result: ChatResult, tool_name: str, *, is_edit: bool
) -> tuple[dict, ToolCallEvent] | None:
    """The ``tool_name`` result of a retried attempt that this reply shows, with its call; None otherwise.

    A turn whose stream ended before its reply can still have drafted: the call ran and gen-ai stored it
    with its result, and the retry's reply then names that draft without a new call ("The dashboard draft
    is ready", with the draft as its dashboard part). The kept turns hold no call, so the draft is graded
    from the stored one, read back by the shared failed-attempt recovery.

    Only a call with a stored success result counts, and only when this reply carries the part it produced,
    resolved. gen-ai sends the part without the ref it was rendered from, so the call is matched to the part by
    what both carry: a draft by its title (the ``title`` argument, the document's ``title``) in a ``dashboard``
    part with no saved dashboard id, which a dashboard relayed from the client has; a patch by its operation
    count (the result's ``operation_count``, the length of the part's ``operations``). When more than one call
    matches, the reply cannot say which it shows, so none is graded. A kept turn's own call is always taken first.
    """
    part = _extract_dashboard_part(chat_result, _PATCH_TYPE if is_edit else "dashboard")
    if part is None:
        return None
    if is_edit:
        patch = part.get("patch")
        operations = patch.get("operations") if isinstance(patch, dict) else None
        if not isinstance(operations, list):
            return None
    else:
        document = part.get("dashboard")
        title = document.get("title") if isinstance(document, dict) else None
        if not isinstance(title, str) or not title.strip() or part.get("saved_dashboard_id"):
            return None
    matching: list[tuple[dict, ToolCallEvent]] = []
    for call in recovered_calls:
        result = _extract_tool_result([call], tool_name)
        if result is None:
            continue
        if is_edit:
            matches = result.get("operation_count") == len(operations)
        else:
            arguments = call.parsed_arguments()
            called_title = arguments.get("title") if isinstance(arguments, dict) else None
            matches = isinstance(called_title, str) and _norm(called_title) == _norm(title)
        if matches:
            matching.append((result, call))
    return matching[0] if len(matching) == 1 else None


def _sections_of(dashboard: dict) -> list[dict]:
    """The dashboard's sections, whichever shape the document uses.

    A freshly drafted dashboard is version 3 and nests its sections under ``tabs``. A saved
    dashboard relayed for editing can be version 2, which carries ``sections`` at the root and
    no ``tabs`` at all. ``version`` is not the discriminator -- the convertor computes it from
    the declarative input and separately flattens a single untitled tab into root sections, so
    a document can say ``version: "3"`` and still have no tabs. Read the presence of ``tabs``.
    """
    tabs = dashboard.get("tabs")
    if tabs:
        return [section for tab in tabs for section in tab.get("sections") or []]
    return dashboard.get("sections") or []


def _widgets_of(dashboard: dict) -> list[dict]:
    """Every leaf widget of the dashboard, flattened across sections and the containers in them.

    Charts are matched dashboard-wide on purpose: the expectation names charts, not a layout,
    so which section, tab or container one lands on is the agent's call. The date filter is
    deliberately the opposite -- ``_check_date_range`` requires *every* tab to match. That one is
    defensive rather than observed: ``draft_dashboard`` copies a single filter onto every tab
    unconditionally, so a draft cannot currently disagree with itself across tabs, and the
    per-tab check is there to notice if that stops being true.
    """
    return _leaf_widgets(_sections_of(dashboard))


def _is_container(widget: dict) -> bool:
    """Whether a widget is a container, named by either of its two keys.

    The AAC converter writes ``container`` on every container but ``sections`` only when it has
    some, so a saved empty container arrives with ``container`` alone.
    """
    return "container" in widget or "sections" in widget


def _leaf_widgets(sections: list[dict]) -> list[dict]:
    """The widgets of ``sections`` in document order, each container replaced by the widgets inside it.

    A switcher stays one widget, as it does at the top level, so the chart checks reading this
    list do not see its member charts.
    """
    leaves: list[dict] = []
    for section in sections:
        for widget in section.get("widgets") or []:
            if _is_container(widget):
                leaves.extend(_leaf_widgets(widget.get("sections") or []))
            else:
                leaves.append(widget)
    return leaves


def _apply_patch(base: dict, operations: list[dict]) -> tuple[dict | None, str | None]:
    """Apply RFC 6902 ``operations`` to a copy of ``base``; return ``(result, failure)``.

    The agent emits ``test`` guards ahead of its real operations, pinning the widget it is
    about to touch. Those are applied rather than skipped: a failing guard means the patch was
    written against a document that is not the one it shipped, which is a failure of the edit
    even though every later operation might apply cleanly. Scoring the base instead of the
    result would pass a case whose change never happened.

    A patch carrying no operations is that same failure in its purest form. ``jsonpatch``
    applies an empty list happily and hands back the document untouched, so the run would go on
    to score the saved dashboard and pass every case the saved dashboard already satisfied.
    """
    if not operations:
        return None, "the patch carries no operations, so it proposes the dashboard it started from"
    try:
        # in_place=False is what makes the copy -- JsonPatch.apply deepcopies for us, so
        # copying here as well would leave a second one behind for no reason.
        return jsonpatch.JsonPatch(operations).apply(base, in_place=False), None
    except Exception as exc:  # jsonpatch raises several unrelated types for a bad patch
        return None, f"the patch does not apply to the dashboard it shipped with: {exc}"


def _check_visualizations(widgets: list[dict], new_ids: _Charts, expected: list[dict]) -> tuple[list[str], list[str]]:
    """Match every expected chart against the dashboard; extra widgets are allowed.

    Returns ``(failures, title_notes)``.

    An entry with an ``id`` is matched on that id. ``id: null`` marks a chart the agent had to
    author, whose real id is generated at run time, so it is matched among the authored charts
    only, since matching against every chart would let an existing one satisfy it: on what it
    shows when the entry carries a ``match`` (``_content_matches``), on its title otherwise. A
    ``match`` with ``source: any`` is found among every chart, existing ones too. A ``title``
    beside a ``match`` does not pick the chart: it is compared once every entry has one
    (``_match_title_mismatches``).

    Title mismatches come back separately from the failures rather than mixed into them, so
    the caller can gate on them or merely record them without the two decisions drifting: on
    creation the title is ``title_override or fallback_title`` and the override is the model's
    own choice, while on an edit the expectation states the title the change must leave behind
    and a rename case that does not gate on it asserts nothing at all. Either way the
    mismatches are returned, which is what keeps the reported score honest.

    ``columns`` is checked whenever the expectation carries it. A newly placed widget defaults
    to half width, so a resize case is only meaningful against the number. The widget an
    ``id: null`` entry takes for its own is one of those it found with that width, the
    ``date_dataset`` and ``chart_type`` it states, and for a title-only entry its title.

    Each ``id: null`` entry needs a widget of its own, so two entries for one chart placed twice
    need it placed twice, and each ``match`` entry also a chart of its own: one combo chart of net
    sales and orders does not answer two entries that ask for a chart of each (``_shared_charts``).
    A ``match`` with ``source: any`` cannot take the chart an ``id`` entry names either: an existing
    chart the case lists by id is not also the answer to a question the case asks besides.
    """
    failures: list[str] = []
    title_mismatches: list[str] = []
    # The widgets each id: null entry found, by position, and the charts each match entry found, by
    # visualization id, to give every entry one of its own.
    widgets_by_entry: list[tuple[dict, set[str]]] = []
    found_by_entry: list[tuple[dict, set[str]]] = []
    # Each titled match entry, by its place in found_by_entry, the charts of the widgets it found that
    # carry its title, and those widgets.
    titled_by_entry: list[tuple[int, set[str], list[dict]]] = []
    # The chart each id entry names, once per id: listed first, so a match entry is the one reported.
    named_by_id: dict[str, tuple[dict, set[str]]] = {}
    for exp in expected:
        exp_id = exp.get("id")
        exp_title = str(exp.get("title") or "")
        exp_columns = exp.get("columns")

        if exp_id is not None:
            matches = [w for w in widgets if w.get("visualization") == exp_id]
            if not matches:
                failures.append(f"missing existing chart id={exp_id!r} title={exp_title!r}")
                continue
            named_by_id.setdefault(str(exp_id), (exp, {str(exp_id)}))
            titled = [w for w in matches if _norm(str(w.get("title") or "")) == _norm(exp_title)]
            if not titled:
                # Every title the id appears under: the same chart can be placed twice, and
                # naming only the first would hide the rest.
                titles = ", ".join(repr(w.get("title")) for w in matches)
                title_mismatches.append(f"chart {exp_id!r} is titled {titles}, expected {exp_title!r}")
            candidates = titled or matches
        else:
            matches = [w for w in widgets if _is_authored_match(w, new_ids, exp)]
            if not matches:
                any_source = "match" in exp and exp.get("source") == "any"
                failures.append(
                    f"missing {'chart' if any_source else 'authored chart'} {_authored_label(exp)}"
                    + ("" if new_ids or any_source else " (the response listed no authored charts)")
                )
                continue
            # Every chart that shows it stays a candidate: a match entry's title is compared once every
            # entry has a chart (_match_title_mismatches), so it neither hides a chart of the expected
            # width nor takes one another entry needs.
            candidates = matches

        sized = [w for w in candidates if exp_columns is None or w.get("columns") == exp_columns]
        if not sized:
            widths = ", ".join(repr(w.get("columns")) for w in candidates)
            failures.append(
                f"chart {exp_title or _chart_label(exp)!r} is {widths} column(s) wide, expected {exp_columns}"
            )
        elif exp_id is None:
            # Only a widget that is everything the entry asks can be the one it takes, so two
            # entries asking for a full-width chart each are not both answered by one wide widget.
            # Its date and type are reported by their own checks, so a widget that fits neither
            # leaves the entry the ones it found.
            fitted = [w for w in sized if _fits_binding(w, exp, new_ids.bodies)] or sized
            widgets_by_entry.append(
                (exp, {f"#{i} {w.get('title')!r}" for i, w in enumerate(widgets) if any(w is m for m in fitted)})
            )
            if "match" in exp:
                found_by_entry.append((exp, {str(w.get("visualization")) for w in fitted}))
                if exp_title:
                    titled = {
                        str(w.get("visualization"))
                        for w in fitted
                        if _norm(str(w.get("title") or "")) == _norm(exp_title)
                    }
                    titled_by_entry.append((len(found_by_entry) - 1, titled, fitted))
    failures.extend(_shared_charts(widgets_by_entry, "widget"))
    if any(exp.get("source") == "any" for exp, _ in found_by_entry):
        found_by_entry = [*named_by_id.values(), *found_by_entry]
        titled_by_entry = [(index + len(named_by_id), titled, fitted) for index, titled, fitted in titled_by_entry]
    failures.extend(_shared_charts(found_by_entry, "chart"))
    title_mismatches.extend(_match_title_mismatches(found_by_entry, titled_by_entry))
    return failures, title_mismatches


def _match_title_mismatches(
    found_by_entry: list[tuple[dict, set[str]]], titled_by_entry: list[tuple[int, set[str], list[dict]]]
) -> list[str]:
    """The ``match`` entries whose title no chart they can be given carries.

    A title does not pick the chart, so it is compared once every entry has one: in the order of the
    expectation, an entry keeps only the charts placed in a widget of its width and bindings that
    carry its title, unless that leaves an entry without a chart of its own. One whose titled charts
    would is reported. The order can report more entries than the fewest any choice leaves, never one
    when every titled entry can keep its title.
    """
    entries = list(found_by_entry)
    left = len(_assignment(entries)[1])
    mismatches: list[str] = []
    for index, titled, fitted in titled_by_entry:
        exp = entries[index][0]
        trial = [*entries[:index], (exp, titled), *entries[index + 1 :]]
        if titled and len(_assignment(trial)[1]) == left:
            entries = trial
            continue
        chart = "chart" if exp.get("source") == "any" else "authored chart"
        if titled:
            given = _assignment(entries)[0].get(index)
            left_to_it = ", ".join(
                dict.fromkeys(repr(w.get("title")) for w in fitted if w.get("visualization") == given)
            )
            mismatches.append(
                f"{chart} {_authored_label(exp)} titled {exp['title']!r} is only the chart another expected chart "
                f"takes; the one left to it is titled {left_to_it}"
            )
            continue
        shown = ", ".join(dict.fromkeys(repr(w.get("title")) for w in fitted))
        mismatches.append(f"{chart} {_authored_label(exp)} is titled {shown}, expected {exp['title']!r}")
    return mismatches


def _assignment(found_by_entry: Sequence[tuple[dict, set[str]]]) -> tuple[dict[int, str], set[int]]:
    """A maximum matching of entries to what they found: what each entry is given, by index, and the left.

    Augmenting paths; a dashboard has a handful of each, so as few entries are left without one as
    any assignment leaves. Which of the entries competing for one thing is left follows their order
    in the expectation.
    """
    owner: dict[str, int] = {}

    def assign(index: int, seen: set[str]) -> bool:
        for viz_id in sorted(found_by_entry[index][1]):
            if viz_id in seen:
                continue
            seen.add(viz_id)
            if viz_id not in owner or assign(owner[viz_id], seen):
                owner[viz_id] = index
                return True
        return False

    left = {index for index in range(len(found_by_entry)) if not assign(index, set())}
    return {index: viz_id for viz_id, index in owner.items()}, left


def _shared_charts(found_by_entry: Sequence[tuple[dict, set[str]]], what: str) -> list[str]:
    """The entries left without a widget, or a chart, of their own once every entry that can gets one."""
    left = _assignment(found_by_entry)[1]
    return [
        f"chart {_chart_label(exp)!r} is only found in a {what} another expected chart already takes "
        f"({', '.join(sorted(found))}); each needs a {what} of its own"
        for index, (exp, found) in enumerate(found_by_entry)
        if index in left
    ]


_MATCH_KEYS = frozenset({"metrics", "dimensions", "exact"})
# The keys a chart entry of ``visualizations`` and of ``must_not_contain`` can state.
_CHART_ENTRY_KEYS = frozenset(
    {"id", "title", "match", "source", "allow_ranking", "columns", "chart_type", "date_dataset"}
)
# allow_ranking is listed for the message that says why must_not_contain takes none.
_FORBIDDEN_ENTRY_KEYS = frozenset({"id", "title", "match", "source", "allow_ranking"})


def _chart_content(body: dict | None) -> tuple[set[str], set[str]] | None:
    """The metrics and the dimensions an AAC chart body shows, as uris; None when the body cannot be read.

    The sets the visualization checks compare (``get_metric_uri_set``, ``get_dimension_uri_set``),
    so a date granularity reads the same whichever spelling the agent used. A body those cannot
    read -- an existing chart with an arithmetic measure (``using`` a list) or an inline MAQL one,
    say -- is read off its ``query.fields`` instead: a field a bucket shows, with an
    ``aggregation``, a metric or a fact, is a metric, a label or an attribute a dimension. A field only an
    arithmetic measure uses is an input to it, not shown, and a measure with no uri of its own adds
    nothing: a chart of net sales minus returns does not show net sales.
    """
    if not isinstance(body, dict) or not isinstance(body.get("query"), dict):
        return None
    try:
        viz = CreatedVisualization.model_validate(body)
    except ValidationError:
        return _field_content(body["query"].get("fields"), _bucketed_aliases(body))
    return get_metric_uri_set(viz), get_dimension_uri_set(viz)


# The AAC keys a chart shows its fields in; `from` and `to` hold one field each, the rest a list.
_BUCKET_KEYS = ("metrics", "view_by", "segment_by", "rows", "columns", "size_by", "from", "to")
# The buckets that show measures; the others show attributes.
_MEASURE_BUCKET_KEYS = frozenset({"metrics", "size_by"})


def _bucketed_aliases(body: dict) -> set[str]:
    """The ``query.fields`` aliases a chart body's buckets show, written as an alias or ``{"field": alias}``."""
    aliases: set[str] = set()
    for key in _BUCKET_KEYS:
        value = body.get(key)
        for ref in value if isinstance(value, list) else [value]:
            alias = ref.get("field") if isinstance(ref, dict) else ref
            if isinstance(alias, str):
                aliases.add(alias)
    return aliases


def _field_content(fields: object, shown: set[str]) -> tuple[set[str], set[str]] | None:
    """The metric and dimension uris of the ``query.fields`` a chart's buckets show (``shown``).

    A bucket entry is an alias of ``query.fields`` or a uri written in place. None when no shown field
    names anything; an arithmetic measure alone reads as a chart that shows no named field. A field
    with no uri (an inline MAQL measure) adds nothing: ``_shows_opaque_field`` tells it apart.
    """
    if not isinstance(fields, dict):
        return None
    metrics: set[str] = set()
    dimensions: set[str] = set()
    arithmetic = False
    for alias in shown:
        field_value = fields.get(alias, alias if "/" in alias else None)
        uri = field_value.get("using") if isinstance(field_value, dict) else field_value
        if isinstance(uri, list):
            arithmetic = True
            continue
        if not isinstance(uri, str) or "/" not in uri:
            continue
        if uri.startswith(("metric/", "fact/")) or (isinstance(field_value, dict) and field_value.get("aggregation")):
            metrics.add(canonical_date_uri(uri))
        elif uri.startswith(("label/", "attribute/")):
            dimensions.add(canonical_date_uri(uri))
    return (metrics, dimensions) if metrics or dimensions or arithmetic else None


def _shows_opaque_field(body: dict | None) -> bool:
    """Whether a chart body's buckets show a field ``_chart_content`` cannot name: one with no ``using``
    (an inline MAQL measure, which could compute anything) or one ``query.fields`` does not define.
    """
    if not isinstance(body, dict) or not isinstance(body.get("query"), dict):
        return False
    fields = body["query"].get("fields")
    fields = fields if isinstance(fields, dict) else {}
    for alias in _bucketed_aliases(body):
        field_value = fields.get(alias, alias if "/" in alias else None)
        if field_value is None or (isinstance(field_value, dict) and "using" not in field_value):
            return True
    return False


def _shows_only_plain_fields(body: dict | None) -> bool:
    """Whether every field a chart body's buckets show is a metric, a fact or a label as it is.

    Not a computed one: an arithmetic measure (``using`` a list, an ``operator``), a share
    (``compute_ratio``), a derived one (a ``type`` such as a previous period), an inline MAQL one, or
    a bucket entry that names no field of ``query.fields`` and no uri. ``_chart_content`` reads such a
    field as the uri it uses, or not at all, so only a body with none of them can tell ``exact`` that
    nothing else is shown.
    """
    if not isinstance(body, dict) or not isinstance(body.get("query"), dict):
        return False
    fields = body["query"].get("fields")
    fields = fields if isinstance(fields, dict) else {}
    for alias in _bucketed_aliases(body):
        field_value = fields.get(alias, alias if "/" in alias else None)
        uri = field_value.get("using") if isinstance(field_value, dict) else field_value
        if not isinstance(uri, str) or "/" not in uri:
            return False
        if isinstance(field_value, dict) and (field_value.get("compute_ratio") or "type" in field_value):
            return False
    return True


def _alternatives(requirement: str | list[str]) -> set[str]:
    """The uris one ``match`` requirement accepts: one uri, or a list of uris any one of which will do."""
    options = [requirement] if isinstance(requirement, str) else requirement
    return {canonical_date_uri(option) for option in options}


def _content_matches(body: dict | None, match: dict) -> bool:
    """Whether a chart body shows what a ``match`` asks for.

    ``match`` names ``metrics`` and ``dimensions`` (every bucket that is not a measure: view by,
    segment by, rows, columns). Each requirement is a uri (``metric/net_sales``,
    ``label/products.category``, ``label/date.quarter``) or a list of uris any one of which will
    do, for a question two metrics answer equally well. Every requirement must be shown; more is
    allowed unless ``exact`` is true, which allows nothing the requirements do not name, in
    either list, and no computed field (``_shows_only_plain_fields``). A body that cannot be read
    matches nothing.
    """
    content = _chart_content(body)
    if content is None or (match.get("exact") and not _shows_only_plain_fields(body)):
        return False
    for actual, key in zip(content, ("metrics", "dimensions"), strict=True):
        wanted = [_alternatives(requirement) for requirement in match.get(key) or []]
        if any(not (options & actual) for options in wanted):
            return False
        if match.get("exact") and actual - set().union(*wanted):
            return False
    return True


@dataclass(frozen=True)
class _Charts:
    """The charts a response's references describe: the ones authored in the conversation, and every body.

    ``in`` and truthiness read the authored ones, which is what an ``id: null`` entry is matched among.
    """

    authored: Mapping[str, dict]
    bodies: Mapping[str, dict]

    def __contains__(self, viz_id: object) -> bool:
        return viz_id in self.authored

    def __bool__(self) -> bool:
        return bool(self.authored)


def _filter_narrows(entry: object, *, ranking: bool = True) -> bool:
    """Whether one AAC query filter keeps only some rows; see ``_narrows_rows``.

    A date filter only sets the period, but the convertor nests in its ``with`` the attribute filters
    on that date dataset's labels ("Year is 2023"), which do narrow, and ``empty_values: only`` keeps
    only the rows with no date.
    """
    if not isinstance(entry, dict):
        return False
    kind = entry.get("type")
    if kind == "date_filter":
        if entry.get("empty_values") == "only":
            return True
        nested = entry.get("with")
        return isinstance(nested, dict) and any(_filter_narrows(inner, ranking=ranking) for inner in nested.values())
    if kind == "attribute_filter":
        # A selection that is not a mapping cannot be read, so it is not taken to keep every row.
        state = entry.get("state") or {}
        return not isinstance(state, dict) or any(state.values())
    if kind == "text_filter":
        return bool(entry.get("values") or entry.get("value"))
    if kind == "metric_value_filter":
        return "condition" in entry or bool(entry.get("conditions"))
    return ranking and kind == "ranking_filter"


def _narrows_rows(body: dict | None, *, ranking: bool = True) -> bool:
    """Whether a chart body keeps only some rows, by a filter on the chart or on one of its measures.

    An attribute filter that selects values, a text filter with a value to compare, a ranking filter
    (top or bottom N) and a metric value filter with a condition (``_filter_narrows``). An "All" shape
    (an attribute filter with no ``state`` or one that includes no values, a text filter with no values
    or an empty value, a metric value filter with no condition) keeps every row and does not count, nor
    does a date filter, which only sets the period, unless it keeps only the rows with no date
    (``empty_values: only``) or carries a filter that narrows in its ``with``. ``ranking=False`` leaves
    ranking filters out, for an entry whose question asks for a top or bottom N itself (``allow_ranking``).
    """

    def narrows(filter_by: object) -> bool:
        return isinstance(filter_by, dict) and any(
            _filter_narrows(entry, ranking=ranking) for entry in filter_by.values()
        )

    query = body.get("query") if isinstance(body, dict) else None
    if not isinstance(query, dict):
        return False
    fields = query.get("fields")
    measures = fields.values() if isinstance(fields, dict) else ()
    return narrows(query.get("filter_by")) or any(
        isinstance(field, dict) and narrows(field.get("filter_by")) for field in measures
    )


def _is_authored_match(widget: dict, new_ids: _Charts, expected: dict, *, take_filtered: bool = False) -> bool:
    """Whether a widget shows the chart an ``id: null`` entry describes.

    By ``match``, else by title, among the authored charts; a ``match`` with ``source: any`` reads
    every chart the references carry a body for, existing ones too, for a question an existing
    chart answers as well as a new one. ``match`` does not compare filters, so an existing chart
    that keeps only some values ("Net Sales in Electronics by Region", "Top 5 regions") is not taken for
    the whole of what it shows, unless ``take_filtered``, which ``must_not_contain`` sets, where
    matching too much fails a run and matching too little passes one. A ranking filter alone does not
    stop it when the entry sets ``allow_ranking``, for a question that asks for a top or bottom N
    itself ("our top 10 customers"). An authored chart's filters are the agent's answer to the
    question, so they never stop it from matching.
    """
    viz_id = widget.get("visualization")
    if not isinstance(viz_id, str):
        return False
    if "match" in expected and expected.get("source") == "any":
        body = new_ids.bodies.get(viz_id)
        ranked_ok = bool(expected.get("allow_ranking"))
        if viz_id not in new_ids and not take_filtered and _narrows_rows(body, ranking=not ranked_ok):
            return False
        return _content_matches(body, expected["match"])
    if viz_id not in new_ids:
        return False
    if "match" in expected:
        return _content_matches(new_ids.authored[viz_id], expected["match"])
    return _norm(str(widget.get("title") or "")) == _norm(str(expected.get("title") or ""))


def _authored_label(expected: dict) -> str:
    """How a failure names an ``id: null`` entry."""
    if "match" in expected:
        source = " (existing or authored)" if expected.get("source") == "any" else ""
        return f"matching {expected['match']!r}{source}"
    return f"title={str(expected.get('title') or '')!r}"


def _chart_label(expected: dict) -> str:
    """How a failure names an expected chart: its id, its title, or what it must show."""
    if expected.get("id") is not None:
        return str(expected["id"])
    if expected.get("title"):
        return str(expected["title"])
    return f"matching {expected.get('match')!r}"


def _validate_match(where: str, entry: dict) -> None:
    """Reject a ``match`` that would match every chart or that names something no chart can show."""
    match = entry.get("match")
    if entry.get("id") is not None:
        raise ValueError(
            f"{where}: match is for an authored chart (id null); an id already names the chart, got {entry!r}"
        )
    if not isinstance(match, dict) or not (match.get("metrics") or match.get("dimensions")):
        raise ValueError(f"{where}: match must name metrics and/or dimensions, got {entry!r}")
    unknown = sorted(match.keys() - _MATCH_KEYS)
    if unknown:
        raise ValueError(f"{where}: match cannot state {unknown}; it takes {sorted(_MATCH_KEYS)}, got {entry!r}")
    if "exact" in match and not isinstance(match["exact"], bool):
        raise ValueError(f"{where}: match.exact must be true or false, got {entry!r}")
    if "source" in entry and entry["source"] not in ("authored", "any"):
        raise ValueError(f"{where}: source must be 'authored' or 'any', got {entry!r}")
    if "allow_ranking" in entry:
        if not isinstance(entry["allow_ranking"], bool):
            raise ValueError(f"{where}: allow_ranking must be true or false, got {entry!r}")
        if where == "must_not_contain":
            raise ValueError(
                f"{where}: must_not_contain keeps every filtered chart off; allow_ranking has no say, got {entry!r}"
            )
        if entry.get("source") != "any":
            raise ValueError(
                f"{where}: allow_ranking lets an existing chart that ranks answer the match, so it needs "
                f"source 'any'; an authored chart's filters never stop it from matching, got {entry!r}"
            )
    for key in ("metrics", "dimensions"):
        requirements = match.get(key, [])
        if not isinstance(requirements, list) or not all(_is_requirement(r) for r in requirements):
            raise ValueError(
                f"{where}: match.{key} must list uris, or lists of uris any one of which will do, got {entry!r}"
            )


def _is_requirement(requirement: object) -> bool:
    """A uri (``<kind>/<id>``: non-empty parts, no whitespace), or a non-empty list of uris."""

    def is_uri(option: object) -> bool:
        if not isinstance(option, str):
            return False
        parts = option.split("/")
        return len(parts) > 1 and all(parts) and not any(c.isspace() for c in option)

    if isinstance(requirement, str):
        return is_uri(requirement)
    return isinstance(requirement, list) and bool(requirement) and all(is_uri(option) for option in requirement)


def _unclear_reason(body: dict | None, entry: dict) -> str | None:
    """Why a placed chart cannot be cleared of a ``must_not_contain`` ``match`` entry, or None when it can.

    A chart with no body, or one ``_chart_content`` cannot read, cannot. Nor can one that shows a
    field ``_shows_opaque_field`` cannot name, except an inline MAQL measure in a measure bucket: that
    could compute any metric but shows no dimension, so the chart is cleared when what it readably
    shows rules the entry out, a ``dimensions`` requirement it does not show.
    """
    if body is None:
        return "the references carry no body for it"
    content = _chart_content(body)
    if not _shows_opaque_field(body):
        return None if content is not None else "what its body shows cannot be read"
    fields = body["query"].get("fields")
    if not isinstance(fields, dict):
        return "what its body shows cannot be read"
    dimension_buckets = {key: body.get(key) for key in _BUCKET_KEYS if key not in _MEASURE_BUCKET_KEYS}
    in_dimension_bucket = _bucketed_aliases(dimension_buckets)
    for alias in _bucketed_aliases(body):
        field_value = fields.get(alias, alias if "/" in alias else None)
        maql = isinstance(field_value, dict) and "maql" in field_value
        if maql and alias not in in_dimension_bucket:
            continue
        # With no named field read, every field must be such a MAQL measure for the chart to show nothing else.
        named = isinstance(field_value, str) or (isinstance(field_value, dict) and "using" in field_value)
        if content is None or not named:
            return "it shows a field whose uri cannot be read"
    dimensions = content[1] if content else set()
    wanted = (entry.get("match") or {}).get("dimensions") or []
    if all(_alternatives(requirement) & dimensions for requirement in wanted):
        return "it shows an inline MAQL measure, which could compute the metric"
    return None


def _check_forbidden(widgets: list[dict], forbidden: list[dict], new_ids: _Charts) -> list[str]:
    """Report charts the expectation says must NOT be on the dashboard.

    The counterpart to ``_check_visualizations``, which allows extras. Extras are the right
    default -- a user asking for three charts is not wronged by a fourth -- but it leaves the
    cases that are about what the agent must *refrain* from unassertable: a chart the agent was
    told it could not use, and a substitute authored in place of one it could not resolve.

    An entry with an ``id`` is matched on that id alone; a ``title`` beside it is documentation
    for whoever reads the fixture, not a second matcher. Titles are not unique in a real
    workspace -- the catalog this was written against has 102 visualizations whose title
    contains "approval rate" -- so widening an id entry to also match its title would fail the
    case on a chart that merely shares a name with the forbidden one.

    An entry with only a ``title`` matches on the title, which is what catches a substitution
    whose id is not known in advance. An entry with a ``match`` is read as a ``visualizations``
    entry reads it (``_is_authored_match``), with the ``source`` the validator makes it name:
    ``any`` looks among every chart the references carry a body for, existing ones already on the
    dashboard before the turn too; ``authored`` among the charts the conversation authored, for an
    edit that takes off "the chart we just made" while an existing chart that shows the same stays.
    A ``match`` entry also reads the members of a switcher, and fails a ``source: any`` entry on a
    placed chart it cannot clear (``_unclear_reason``).
    """
    failures: list[str] = []
    charts = [*widgets, *(m for w in widgets for m in w.get("visualizations") or [] if isinstance(m, dict))]
    for entry in forbidden:
        exp_id = entry.get("id")
        exp_title = str(entry.get("title") or "")
        if "match" in entry:
            shown = [c for c in charts if _is_authored_match(c, new_ids, entry, take_filtered=True)]
            if shown:
                ids = ", ".join(repr(c.get("visualization")) for c in shown)
                failures.append(f"a chart {_authored_label(entry)} is on the dashboard ({ids}) and must not be")
            if entry.get("source") == "any":
                for chart in charts:
                    viz_id = chart.get("visualization")
                    if (
                        not isinstance(viz_id, str)
                        or (unclear := _unclear_reason(new_ids.bodies.get(viz_id), entry)) is None
                    ):
                        continue
                    failures.append(f"cannot tell whether {viz_id!r} is a chart {_authored_label(entry)}: {unclear}")
        elif exp_id is not None:
            if any(w.get("visualization") == exp_id for w in widgets):
                failures.append(f"chart id={exp_id!r} title={exp_title!r} is on the dashboard and must not be")
        else:
            hits = [w for w in widgets if _norm(str(w.get("title") or "")) == _norm(exp_title)]
            if hits:
                ids = ", ".join(repr(w.get("visualization")) for w in hits)
                failures.append(f"a chart titled {exp_title!r} is on the dashboard ({ids}) and must not be")
    return failures


def _check_answer(
    answer: str,
    must_include: Sequence[str],
    must_not_match: Sequence[str],
    must_not_match_any_turn: Sequence[str] = (),
    earlier_answers: Sequence[str] = (),
) -> list[str]:
    """Score the text the user actually reads.

    Nothing else in this evaluator looks at the answer: every other check reads the drafted
    document, so a run that builds the right dashboard and describes it wrongly scores as a
    clean pass. The two cases that need this are the ones where the text *is* the deliverable
    -- an agent that cannot build what was asked has to say so, and one that can has to say it
    without leaking the raw ``{visualization/<uuid>}`` tokens the renderer was meant to resolve.

    ``must_include`` is substring, case- and whitespace-insensitive, because it asserts that a
    point was made rather than that a sentence was phrased a particular way. ``must_not_match``
    is a regular expression, because what it rules out is usually a shape -- a token, an id, a
    claim pattern -- and not a fixed string.

    ``must_include`` and ``must_not_match`` read ``answer``, the last turn that said anything,
    which states the outcome. ``must_not_match_any_turn`` also reads ``earlier_answers``, the prose
    of the turns that spoke before it: a plan proposed in the first turn is replaced by the text of
    the turn that drafts it, and the user read both. It is a key of its own because an earlier turn
    may honestly say what the outcome must not ("I couldn't find a churn chart. Should I use
    Retention instead?") before the agent recovers.
    """
    normalized = _norm(answer)
    failures: list[str] = [
        f"the answer does not mention {phrase!r}" for phrase in must_include if _norm(str(phrase)) not in normalized
    ]
    # Compiled at validation time too, so a bad pattern fails the fixture rather than the run;
    # compiling again here keeps this function usable on its own.
    for pattern in [*must_not_match, *must_not_match_any_turn]:
        found = re.search(str(pattern), answer, re.IGNORECASE)
        if found:
            failures.append(f"the answer matches {pattern!r}, which it must not (matched {found.group(0)!r})")
    for pattern in must_not_match_any_turn:
        if re.search(str(pattern), answer, re.IGNORECASE):
            continue
        for turn, earlier in enumerate(earlier_answers, start=1):
            found = re.search(str(pattern), earlier, re.IGNORECASE)
            if found:
                failures.append(
                    f"earlier reply {turn} of {len(earlier_answers)} with prose matches {pattern!r}, which it "
                    f"must not (matched {found.group(0)!r})"
                )
                break
    return failures


def _check_references(widgets: list[dict], known_ids: set[str]) -> list[str]:
    """Report widgets whose id the response's references never carried.

    Diagnostic, never a gate. gen-ai rejects a draft naming an unresolvable visualization
    before it can succeed (``reject_unverified``), so this cannot catch an invented id. What
    it does catch is reference building having degraded to an empty list on the way out --
    a platform fault, which must not be scored as the agent's.
    """
    notes: list[str] = []
    for widget in widgets:
        viz_id = widget.get("visualization")
        if viz_id is not None and viz_id not in known_ids:
            notes.append(f"the response's references do not carry {viz_id!r} (widget {widget.get('title')!r})")
    return notes


def _filter_entries(dashboard: dict) -> list[tuple[str, dict]]:
    """``(label, filter)`` for every filter the dashboard carries, whichever shape it uses.

    A drafted dashboard hangs one filter map off each tab, keyed by role (``date``). A saved
    dashboard relayed for editing carries a single map at the root, keyed by the filter's own
    local identifier, so the role has to be read from each entry's ``type`` instead. The label
    is only there to say *where* a failure was found.
    """
    return [(label, value) for label, value, _group in _grouped_filter_entries(dashboard)]


def _grouped_filter_entries(dashboard: dict) -> list[tuple[str, dict, str | None]]:
    """``(label, filter, group title)`` for every filter, with a group's members read in its place.

    A ``filter_group`` holds its members in a nested map, so reading only the outer map would
    miss every filter the agent chose to group and report it missing. The group entry itself is
    not a filter and is not returned.
    """
    tabs = dashboard.get("tabs")
    maps = (
        [(f"tab {tab.get('id')!r}", tab.get("filters") or {}) for tab in tabs]
        if tabs
        else [("", dashboard.get("filters") or {})]
    )
    return [
        (where or f"filter {entry_key!r}", value, group)
        for where, filters in maps
        for entry_key, _key, value, group in _members_of(filters)
    ]


def _members_of(filters: dict) -> list[tuple[str, str, dict, str | None]]:
    """``(entry key, filter key, filter, group title)`` for every filter of one filter map.

    A group's members are read in its place, each under its own key and with the group's key as
    the entry key; a filter outside a group is its own entry and has no group title.
    """
    members: list[tuple[str, str, dict, str | None]] = []
    for entry_key, value in filters.items():
        if not isinstance(value, dict):
            continue
        if value.get("type") != "filter_group":
            members.append((entry_key, entry_key, value, None))
            continue
        group = str(value.get("title") or "")
        members.extend(
            (entry_key, key, member, group)
            for key, member in (value.get("filters") or {}).items()
            if isinstance(member, dict)
        )
    return members


def _filters_of_type(dashboard: dict, filter_type: str) -> list[tuple[str, dict]]:
    return [(label, f) for label, f in _filter_entries(dashboard) if f.get("type") == filter_type]


def _date_filter_mismatch(label: str, date_filter: dict, expected: dict | None) -> list[str]:
    """Why ``date_filter`` is not the expected range, or nothing.

    ``expected is None`` means all time, a date filter with neither bound. So does an
    expectation without ``from`` and ``to``: all time, with the handling of empty dates it
    states. A null bound reads as an absent one, as in gen-ai. An all-time filter's granularity
    is not compared, as gen-ai treats it as the same filter at any granularity; validation
    refuses an all-time expectation that states one.
    """
    if expected is None or _is_all_time(expected):
        if not _is_all_time(date_filter):
            return [f"{label}: expected all time, got from={date_filter.get('from')!r} to={date_filter.get('to')!r}"]
        return [] if expected is None else _empty_values_mismatch(label, date_filter, expected)
    return [
        f"{label}: date {key} expected {_date_key(expected, key)!r}, got {_date_key(date_filter, key)!r}"
        for key in ("granularity", "from", "to")
        if _date_key(date_filter, key) != _date_key(expected, key)
    ] + _empty_values_mismatch(label, date_filter, expected)


# A date filter without `granularity` is a day filter: the platform's day granularity
# converts to AAC with the key left out, and the agent may write it out when it edits the filter.
_DEFAULT_GRANULARITY = "DAY"


def _is_all_time(date_filter: dict) -> bool:
    """Whether a date filter, or its expectation, is all time: no bound, absent or null, as gen-ai reads it."""
    return date_filter.get("from") is None and date_filter.get("to") is None


def _date_key(date_filter: dict, key: str) -> object:
    """A date filter's value for ``key``, reading an absent ``granularity`` as the default day."""
    if key == "granularity":
        return date_filter.get(key, _DEFAULT_GRANULARITY)
    return date_filter.get(key)


# What a date filter does with rows that have no date. gen-ai writes `empty_values` only when it
# differs from the default, so an absent key is the default, not "unknown".
_EMPTY_VALUES = ("include", "exclude", "only")


def _effective_empty_values(date_filter: dict) -> object:
    """The filter's ``empty_values``, or the default the document leaves unsaid.

    The default mirrors gen-ai's: ``include`` for an all-time filter (no bound), ``exclude``
    for one with a range.
    """
    if "empty_values" in date_filter:
        return date_filter["empty_values"]
    return "include" if _is_all_time(date_filter) else "exclude"


def _empty_values_mismatch(label: str, date_filter: dict, expected: dict) -> list[str]:
    """Why ``date_filter`` handles empty dates differently than expected, or nothing.

    Compared only when the expectation states ``empty_values``, so a case that does not look at
    empty dates is not failed on them. Both sides are compared on their effective value: a filter
    that leaves the key out to mean the default matches an expectation that spells that default.
    """
    if "empty_values" not in expected:
        return []
    actual = _effective_empty_values(date_filter)
    if actual == expected["empty_values"]:
        return []
    return [f"{label}: date empty_values expected {expected['empty_values']!r}, got {actual!r}"]


def _validate_date_keys(label: str, date_range: dict, allowed: tuple[str, ...]) -> None:
    """A date expectation states only keys the check reads.

    Raises:
        ValueError: a key no check reads, so the case would pass whatever the dashboard holds
            there: a misspelt one (``empty_value`` would drop the empty-dates check), one a date
            filter carries but the check leaves alone, such as ``title`` or ``mode``, or a
            granularity on all time.
    """
    unknown = sorted(date_range.keys() - set(allowed))
    if unknown:
        raise ValueError(f"{label} states {unknown}, which is not one of {list(allowed)} the check compares")
    if "granularity" in date_range and _is_all_time(date_range):
        raise ValueError(f"{label} states a granularity on all time, which the check does not compare: {date_range!r}")


def _validate_empty_values(label: str, date_range: dict) -> None:
    """An expected ``empty_values`` is one gen-ai can write, and ``only`` never sits beside a range.

    Raises:
        ValueError: an unknown value, or ``only`` with a bound, which gen-ai refuses, so the case
            could never pass.
    """
    if "empty_values" not in date_range:
        return
    value = date_range["empty_values"]
    if value not in _EMPTY_VALUES:
        raise ValueError(f"{label} empty_values must be one of {list(_EMPTY_VALUES)}, got {value!r}")
    if value == "only" and not _is_all_time(date_range):
        raise ValueError(f"{label} empty_values 'only' cannot sit beside a from/to range, got {date_range!r}")


def _check_date_range(dashboard: dict, expected: dict | None, is_edit: bool) -> list[str]:
    """Check the dashboard's date range against the expectation.

    What counts as "the" date filter differs between a drafted and a saved dashboard, so the two
    are checked differently. The case says which one it is: a saved dashboard can carry tabs as
    well, so the document's shape cannot.

    A drafted dashboard carries one per tab, and the draft tool writes the same one onto every
    tab, so every tab must have it and every one must match. A tab left without a date filter is
    a failure: the expectation describes what the whole dashboard shows.

    A saved dashboard relayed for editing, tabbed or flat, can legitimately hold more than one
    date filter — a dashboard-wide one plus a dataset-scoped one. Requiring every entry to match
    would fail a dashboard for carrying a filter the fixture never described, so one matching
    entry satisfies the check and the rest are left to the notes. A case that cares which filter
    holds which range names them in ``date_filters``.
    """
    date_filters = _filters_of_type(dashboard, "date_filter")
    if not date_filters:
        return ["the dashboard carries no date filter to check the expected range against"]

    tabs = dashboard.get("tabs")
    if tabs and not is_edit:
        failures: list[str] = [
            f"tab {tab.get('id')!r} carries no date filter"
            for tab in tabs
            if not any(
                f.get("type") == "date_filter" for f in (tab.get("filters") or {}).values() if isinstance(f, dict)
            )
        ]
        for label, date_filter in date_filters:
            failures.extend(_date_filter_mismatch(label, date_filter, expected))
        return failures

    mismatches = [_date_filter_mismatch(label, date_filter, expected) for label, date_filter in date_filters]
    if any(not m for m in mismatches):
        return []
    return [reason for m in mismatches for reason in m]


def _check_filters(dashboard: dict, expected: list[dict]) -> list[str]:
    """Every expected filter must be on the dashboard, with the stated selection or condition.

    An entry is an attribute filter unless it names ``type`` as ``text_filter`` or
    ``metric_value_filter``. ``group`` requires the filter to sit in the ``filter_group`` of that
    title; without it, a grouped filter counts the same as one on its own.

    This exists because an edit can silently drop or widen the filters the user already had:
    the change asked for was a rename, and the filters coming back untouched is part of what
    "untouched" means. Filters the dashboard carries beyond the expected ones are left alone,
    the same way extra widgets are.
    """
    entries = _grouped_filter_entries(dashboard)
    failures: list[str] = []
    for exp in expected:
        filter_type = _expected_filter_type(exp)
        using = exp.get("using")
        candidates = [
            (f, group)
            for _label, f, group in entries
            if f.get("type") == filter_type and _same_object_ref(f.get("using"), using)
        ]
        noun = filter_type.replace("_", " ")
        if not candidates:
            failures.append(f"the dashboard carries no {noun} on {using!r}")
            continue
        if "group" in exp:
            grouped = [
                (f, group) for f, group in candidates if group is not None and _norm(group) == _norm(exp["group"])
            ]
            if not grouped:
                found = ", ".join(repr(group) for _f, group in candidates)
                failures.append(f"{noun} on {using!r} sits in group {found}, expected {exp['group']!r}")
                continue
            candidates = grouped
        matches = [f for f, _group in candidates]
        if filter_type != "attribute_filter":
            if not any(not _filter_value_mismatch(f, exp) for f in matches):
                failures.append(f"{noun} on {using!r}: {'; '.join(_filter_value_mismatch(matches[0], exp))}")
            continue
        if "display_as" in exp:
            # GDAI-2488: a value change on a filter shown through a secondary label moves `using`
            # to the primary label and keeps the secondary one as `display_as`. Losing it shows
            # the user ids where they had names, while `using` and the selection stay right.
            shown = [f for f in matches if _same_object_ref(f.get("display_as"), exp["display_as"])]
            if not shown:
                found = ", ".join(repr(f.get("display_as")) for f in matches)
                failures.append(f"filter on {using!r} is displayed as {found}, expected {exp['display_as']!r}")
                continue
            matches = shown
        wanted = _expected_selection(exp)
        if not any(selection_of(f) == wanted for f in matches):
            found = ", ".join(describe_selection(selection_of(f)) for f in matches)
            failures.append(f"filter on {using!r} selects {found}, expected {describe_selection(wanted)}")
    return failures


# The kinds a `filters` entry can name, and for each the keys compared beyond `using`. An entry
# without `type` is an attribute filter, which is every entry written before the others existed.
_FILTER_VALUE_KEYS: dict[str, tuple[str, ...]] = {
    "attribute_filter": (),
    "text_filter": ("condition", "value", "values", "case_sensitive"),
    "metric_value_filter": ("conditions", "dimensionality", "null_values_as_zero"),
}
# What an attribute filter entry is compared on beyond `using`: its display label and selection.
_ATTRIBUTE_FILTER_KEYS = ("display_as", "include", "exclude", "selection")


def _expected_filter_type(expected_filter: dict) -> str:
    return str(expected_filter.get("type") or "attribute_filter")


def _filter_value_mismatch(actual: dict, expected: dict) -> list[str]:
    """Why a text or metric value filter differs from the expectation, on the keys it states.

    ``values`` compares without order: the order of whole values for ``is``/``isNot`` carries no
    meaning. A key the expectation leaves out is not compared, so a case states what it guards.
    """
    mismatches: list[str] = []
    for key in _FILTER_VALUE_KEYS[_expected_filter_type(expected)]:
        if key not in expected:
            continue
        want, got = expected[key], actual.get(key)
        same = (
            same_unordered_values(want, got)
            if key == "values" and isinstance(want, list) and isinstance(got, list)
            else got == want
        )
        if not same:
            mismatches.append(f"{key} expected {want!r}, got {got!r}")
    return mismatches


def _expected_selection(expected_filter: dict) -> tuple[str, list] | None:
    """Read a fixture's filter entry into the same shape ``selection_of`` produces.

    Raises:
        ValueError: the entry states no selection the evaluator knows how to check.
            Deliberately loud -- a typo here would otherwise assert nothing and read green.
    """
    for kind in ("include", "exclude"):
        if kind in expected_filter:
            return kind, list(expected_filter[kind] or [])
    if expected_filter.get("selection") == "all":
        return None
    raise ValueError(
        f"filter expectation for {expected_filter.get('using')!r} needs 'selection': 'all', "
        f"'include' or 'exclude', got {expected_filter!r}"
    )


def _matching_widgets(widgets: list[dict], new_ids: _Charts, expected: dict) -> list[dict]:
    """The widgets an expected chart entry names: by ``id``, or among the authored charts (``_is_authored_match``).

    Every widget the id appears under counts, whatever its title -- the checks that use this
    look at what a chart is bound to, and a rename is ``charts_matched``'s business.
    """
    exp_id = expected.get("id")
    if exp_id is not None:
        return [w for w in widgets if w.get("visualization") == exp_id]
    return [w for w in widgets if _is_authored_match(w, new_ids, expected)]


def _fits_binding(widget: dict, expected: dict, bodies: Mapping[str, dict]) -> bool:
    """Whether a widget is placed as an entry's ``date_dataset`` and ``chart_type`` ask, the ones it states.

    A chart with no body in the references is taken to fit its type: ``_check_chart_types`` notes it.
    """
    if "date_dataset" in expected and widget.get("date") != expected["date_dataset"]:
        return False
    if "chart_type" in expected:
        chart_type = (bodies.get(str(widget.get("visualization"))) or {}).get("type")
        if isinstance(chart_type, str) and not same_viz_type(expected["chart_type"], chart_type):
            return False
    return True


def _bound_widgets(widgets: list[dict], new_ids: _Charts, expected: dict) -> list[dict]:
    """The widgets whose binding an entry's ``date_dataset`` and ``chart_type`` are checked on.

    Every placement of the chart the entry names. A ``match`` entry names a chart by what it shows,
    which several charts may: it is checked on the charts every placement of which fits both keys,
    and on all it found when none does, so that a bar chart on one date and a line chart on another
    each answer the entry that asks for it.
    """
    found = _matching_widgets(widgets, new_ids, expected)
    if "match" not in expected or expected.get("id") is not None:
        return found
    by_chart: dict[str, list[dict]] = {}
    for widget in found:
        by_chart.setdefault(str(widget.get("visualization")), []).append(widget)
    fitting = [
        w
        for placements in by_chart.values()
        if all(_fits_binding(p, expected, new_ids.bodies) for p in placements)
        for w in placements
    ]
    return fitting or found


def _chart_entry(chart: str | dict) -> dict:
    """A chart as ``tabs`` and ``layout`` name it, as a ``_matching_widgets`` entry.

    An id, ``{"title": ...}`` or ``{"match": ...}``.
    """
    return {"id": chart} if isinstance(chart, str) else {"id": None, **chart}


def _has_date_bindings(expected_output: dict) -> bool:
    """Whether any expected chart states the date dataset its widget must follow.

    Per chart, not per case: a chart that reaches no date dataset correctly ignores the date
    filter, so "every widget has a date" is not an expectation that holds in general.
    """
    return any(isinstance(v, dict) and "date_dataset" in v for v in expected_output.get("visualizations") or [])


def _check_date_bindings(widgets: list[dict], new_ids: _Charts, expected: list[dict]) -> list[str]:
    """Every widget of a chart that states a ``date_dataset`` must be bound to exactly that one.

    ``null`` means the widget must carry no date at all: the chart reaches no date dataset, and
    a binding there would be one the dashboard cannot honour. The widget key is AAC's ``date``,
    the declarative ``dateDataSet`` (GDAI-2391, GDAI-2462).
    """
    failures: list[str] = []
    for exp in expected:
        if not isinstance(exp, dict) or "date_dataset" not in exp:
            continue
        wanted = exp["date_dataset"]
        label = _chart_label(exp)
        candidates = _bound_widgets(widgets, new_ids, exp)
        if not candidates:
            # Not left to charts_matched alone: a check that could not look must not read as passed.
            failures.append(f"cannot check the date binding of chart {label!r}: it is not on the dashboard")
            continue
        # Every placement: the expectation names the chart, so one right placement must not hide a wrong one.
        if not all(w.get("date") == wanted for w in candidates):
            found = ", ".join(repr(w.get("date")) for w in candidates)
            failures.append(f"chart {label!r} follows date {found}, expected {wanted!r}")
    return failures


def _has_chart_types(expected_output: dict) -> bool:
    """Whether any expected chart states the type it must be placed as."""
    return any(isinstance(v, dict) and "chart_type" in v for v in expected_output.get("visualizations") or [])


def _bodies_by_id(*references: dict) -> dict[str, dict]:
    """Every chart body the response's references carry, existing and authored, by chart id."""
    bodies: dict[str, dict] = {}
    for refs in references:
        for key in ("visualizations", "new_visualizations"):
            for body in refs.get(key) or []:
                if isinstance(body, dict) and body.get("id"):
                    bodies[body["id"]] = body
    return bodies


def _shown_visualization_ids(chat_result: ChatResult) -> set[str]:
    """Ids of the charts one turn showed the user as visualization parts.

    A chart shown with ``preview_existing_visualization`` carries its object id in the part, the
    id a patch places it by. The sentinel standing in for an authored chart the reply did not show
    is not a chart anyone saw.
    """
    created = chat_result.created_visualizations
    return {viz.id for viz in (created.objects if created else []) if viz.id and viz.id != ADHOC_VIZ_ID}


def _placed_existing_visualizations(base: dict, document: dict, new_ids: _Charts) -> list[str]:
    """Existing charts the patch puts on the dashboard, in document order.

    A chart counts when the document shows it more often than the base did, so a second copy of a
    chart already on the dashboard counts and a widget moved elsewhere does not. A switcher's member
    charts count like charts of their own: the editor can build a switcher out of existing charts. A
    chart authored in this conversation is shown with the ref it was created under, never previewed.
    """

    def counts(dashboard: dict) -> Counter[str]:
        return Counter(v for w in _widgets_of(dashboard) for v in _widget_charts(w) if isinstance(v, str))

    return [viz_id for viz_id in counts(document) - counts(base) if viz_id not in new_ids]


def _widget_charts(widget: dict) -> list[object]:
    """The chart ids a widget shows: a switcher's members, or its one chart."""
    if "visualizations" in widget:
        return [m.get("visualization") for m in widget["visualizations"] or [] if isinstance(m, dict)]
    return [widget.get("visualization")]


def _placed_authored_charts(document: dict, authored: dict[str, dict]) -> dict[str, dict]:
    """The ``authored`` charts that ``document`` places, a switcher's members included, by id.

    ``authored`` holds this response's created charts and those of earlier turns: gen-ai leaves a chart an
    earlier turn created out of a later part's references, but the draft can still place it.
    """
    placed = {chart for widget in _widgets_of(document) for chart in _widget_charts(widget) if isinstance(chart, str)}
    return {chart: body for chart, body in authored.items() if chart in placed}


def _check_previewed(placed: list[str], shown_ids: frozenset[str], bodies: dict[str, dict]) -> list[str]:
    """One failure per placed existing chart that no reply showed the user, in an earlier turn or with the patch.

    A case asks for this only when its edit places an existing chart, so a patch that places none
    fails too: there was no preview to check, and the check would otherwise pass on nothing.
    """
    if not placed:
        return ["preview_before_placing is set, but the patch places no existing chart"]
    failures: list[str] = []
    for viz_id in placed:
        if viz_id in shown_ids:
            continue
        title = (bodies.get(viz_id) or {}).get("title")
        name = f"{title!r} ({viz_id})" if title else repr(viz_id)
        failures.append(
            f"the patch places {name}, but no reply up to the patch showed it as a visualization part "
            "(preview_existing_visualization)"
        )
    return failures


def _check_chart_types(
    widgets: list[dict], new_ids: _Charts, expected: list[dict], bodies: dict[str, dict]
) -> tuple[list[str], list[str]]:
    """Every widget of a chart that states a ``chart_type`` must show a chart of exactly that type.

    A widget names only the chart id, so the type is read from the chart body the references
    carry. The title alone cannot catch a chart authored as another type than the one asked
    for, which is the silent swap GDAI-2054 rules out.

    Returns the failures and the notes. A widget whose chart has no body in the references
    cannot be checked: gen-ai carries a body only when it could resolve one, so a missing
    body is a platform fault, noted as ``_check_references`` notes a missing id, and not
    scored as the agent's.
    """
    failures: list[str] = []
    notes: list[str] = []
    for exp in expected:
        if not isinstance(exp, dict) or "chart_type" not in exp:
            continue
        wanted = exp["chart_type"]
        label = _chart_label(exp)
        candidates = _bound_widgets(widgets, new_ids, exp)
        if not candidates:
            failures.append(f"cannot check the type of chart {label!r}: it is not on the dashboard")
            continue
        types: list[str] = []
        for widget in candidates:
            chart_type = (bodies.get(widget.get("visualization")) or {}).get("type")
            if isinstance(chart_type, str):
                types.append(chart_type)
            else:
                notes.append(
                    f"cannot check the type of chart {label!r}: the response's references carry no body "
                    f"for {widget.get('visualization')!r}"
                )
        # Every placement, as for date bindings: one right placement must not hide a wrong one.
        if not all(same_viz_type(wanted, t) for t in types):
            found = ", ".join(repr(t) for t in types)
            failures.append(f"chart {label!r} is {found}, expected {wanted!r}")
    return failures, notes


def _tabs_of(dashboard: dict) -> list[dict]:
    """The dashboard's tabs, reading a document with root sections as its single tab."""
    tabs = dashboard.get("tabs")
    if tabs:
        return list(tabs)
    return [{"sections": dashboard.get("sections") or [], "filters": dashboard.get("filters") or {}}]


def _check_tabs(dashboard: dict, new_ids: _Charts, expected: list[dict]) -> list[str]:
    """The dashboard must have exactly the expected tabs, in order (GDAI-2426).

    A tab entry may name a ``title``, compared like every other title, and ``visualizations``
    that must sit on that tab -- each an id, ``{"title": ...}`` for an authored chart, or
    ``{"match": ...}`` (with an optional ``source``) for a chart by what it shows. An
    empty entry asserts only that the tab exists, which is how a case says "one tab, any name".
    Each ``match`` entry of a tab needs a chart of its own there, as in ``_check_visualizations``,
    and a ``source: any`` one does not take the chart an id entry of the tab names.
    """
    tabs = _tabs_of(dashboard)
    if len(tabs) != len(expected):
        titles = ", ".join(repr(t.get("title")) for t in tabs)
        return [f"the dashboard has {len(tabs)} tab(s) ({titles}), expected {len(expected)}"]
    failures: list[str] = []
    for index, (tab, exp) in enumerate(zip(tabs, expected)):
        if "title" in exp and _norm(str(tab.get("title") or "")) != _norm(str(exp["title"] or "")):
            failures.append(f"tab {index} is titled {tab.get('title')!r}, expected {exp['title']!r}")
        tab_widgets = _leaf_widgets(tab.get("sections") or [])
        found_by_entry: list[tuple[dict, set[str]]] = []
        named_by_id: dict[str, tuple[dict, set[str]]] = {}
        for chart in exp.get("visualizations") or []:
            entry = _chart_entry(chart)
            found = _matching_widgets(tab_widgets, new_ids, entry)
            if not found:
                failures.append(f"tab {index} ({tab.get('title')!r}) does not hold chart {chart!r}")
            elif "match" in entry:
                found_by_entry.append((entry, {str(w.get("visualization")) for w in found}))
            elif entry.get("id") is not None:
                named_by_id.setdefault(str(entry["id"]), (entry, {str(entry["id"])}))
        if any(entry.get("source") == "any" for entry, _ in found_by_entry):
            found_by_entry = [*named_by_id.values(), *found_by_entry]
        failures.extend(
            f"tab {index} ({tab.get('title')!r}): {shared}" for shared in _shared_charts(found_by_entry, "chart")
        )
    return failures


# The keys a date filter is compared on. Absent on both sides is a match -- an all-time filter
# spells itself by leaving `from` and `to` out, and a dashboard-wide one by leaving `date` out.
_DATE_FILTER_KEYS = ("granularity", "from", "to", "date")


def _filter_mismatch(label: str, actual: dict, expected: dict) -> list[str]:
    """Why ``actual`` is not the ``expected`` filter, or nothing.

    A date filter is compared on its range and dataset, an attribute filter on its labels and
    selection, both with absence significant -- except that a date filter without ``granularity``
    reads as DAY, and an all-time one is not compared on granularity at all. A date filter's
    ``empty_values`` is compared only when the expectation states it. Any other kind is compared
    on the keys the expectation names.
    """
    if actual.get("type") != expected.get("type"):
        return [f"{label} is a {actual.get('type')!r}, expected a {expected.get('type')!r}"]
    if expected.get("type") == "date_filter":
        keys: tuple[str, ...] = tuple(
            k for k in _DATE_FILTER_KEYS if not (k == "granularity" and _is_all_time(expected))
        )
    elif expected.get("type") == "attribute_filter":
        if selection_of(actual) != selection_of(expected):
            return [
                f"{label} selects {describe_selection(selection_of(actual))}, "
                f"expected {describe_selection(selection_of(expected))}"
            ]
        keys = ("using", "display_as")
    else:
        keys = tuple(k for k in expected if k != "type")
    is_date = expected.get("type") == "date_filter"
    failures = [
        f"{label}: {key} expected {_date_key(expected, key) if is_date else expected.get(key)!r}, "
        f"got {_date_key(actual, key) if is_date else actual.get(key)!r}"
        for key in keys
        if not (
            _same_object_ref(actual.get(key), expected.get(key))
            if key in ("using", "display_as")
            else _date_key(actual, key) == _date_key(expected, key)
            if expected.get("type") == "date_filter"
            else actual.get(key) == expected.get(key)
        )
    ]
    if expected.get("type") == "date_filter":
        failures.extend(_empty_values_mismatch(label, actual, expected))
    return failures


def _same_object_ref(actual: object, expected: object) -> bool:
    """Whether two AAC refs name the same object, reading ``attribute/<id>`` as ``label/<id>``.

    The draft and patch tools accept either prefix on a filter's ``using``, and the model picks
    one per run. An attribute and its primary label share the id, so the two spell one filter;
    matching the prefix verbatim failed a correct run on the model's wording.
    """
    if actual == expected:
        return True
    if not (isinstance(actual, str) and isinstance(expected, str)):
        return False
    return _ref_without_attribute_prefix(actual) == _ref_without_attribute_prefix(expected)


def _ref_without_attribute_prefix(ref: str) -> str:
    return "label/" + ref.removeprefix("attribute/") if ref.startswith("attribute/") else ref


def _check_tab_filters(dashboard: dict, expected: dict[str, dict]) -> list[str]:
    """Each named tab must carry exactly the expected filters, by the filter's own id.

    Exact on purpose: GDAI-2540 is a filter that turns up on a tab it never belonged to, which a
    check of only the expected entries would pass. Keyed by the saved dashboard's local filter
    id rather than by label, so two filters on the same label stay distinguishable.

    It is ``filter_bar`` with every filter known by key, so the two read filter groups the same way.
    """
    return _check_filter_bar(dashboard, [{"tab": tab_id, "filters": filters} for tab_id, filters in expected.items()])


def _filters_by_id(dashboard: dict) -> dict[str, list[tuple[str, dict]]]:
    """Every filter by its own id, with where it was found; one id can recur across tabs."""
    found: dict[str, list[tuple[str, dict]]] = {}
    for tab in dashboard.get("tabs") or [{"filters": dashboard.get("filters") or {}}]:
        where = f"tab {tab['id']!r} " if "id" in tab else ""
        for filter_id, value in (tab.get("filters") or {}).items():
            if isinstance(value, dict):
                found.setdefault(filter_id, []).append((f"{where}filter {filter_id!r}", value))
    return found


def _check_date_filters(dashboard: dict, expected: dict[str, dict | None]) -> list[str]:
    """Every named date filter must still be there, on the expected range (GDAI-2491).

    Named by id because a dashboard can carry more than one date filter and the case states
    which one holds which range. Filters the expectation does not name are left alone.

    ``date`` is the dataset the filter itself is pinned to, not a widget's date binding, and its
    absence is significant as in ``tab_filters``: an entry without it, or ``null`` for all time,
    is the main filter, which follows each widget's own date dataset. A range kept on another
    dataset, or a main filter pinned to one, is a changed filter.
    """
    found = _filters_by_id(dashboard)
    failures: list[str] = []
    for filter_id, wanted in expected.items():
        entries = found.get(filter_id)
        if not entries:
            failures.append(f"the dashboard lost date filter {filter_id!r}")
            continue
        for label, date_filter in entries:
            if date_filter.get("type") != "date_filter":
                failures.append(f"{label} is a {date_filter.get('type')!r}, expected a date filter")
                continue
            failures.extend(_date_filter_mismatch(label, date_filter, wanted))
            dataset = None if wanted is None else wanted.get("date")
            if date_filter.get("date") != dataset:
                failures.append(f"{label}: date dataset expected {dataset!r}, got {date_filter.get('date')!r}")
    return failures


def _check_preserved_widgets(widgets: list[dict], expected: list[dict]) -> list[str]:
    """A widget the change did not target must keep every key the expectation lists (GDAI-2541).

    Compared on the keys listed and nothing else, so a case states what it guards -- AAC writes
    a hidden title as ``title: false`` and drills as ``interactions``.
    """
    failures: list[str] = []
    for exp in expected:
        viz_id = exp.get("visualization")
        keys = [k for k in exp if k != "visualization"]
        candidates = [w for w in widgets if w.get("visualization") == viz_id]
        if not candidates:
            failures.append(f"the widget showing {viz_id!r} is gone")
            continue
        # Every placement keeps the keys: one intact copy must not hide one that lost its drill.
        mismatched = [w for w in candidates if not all(w.get(k) == exp[k] for k in keys)]
        if not mismatched:
            continue
        widget = mismatched[0]
        changed = ", ".join(f"{k} {widget.get(k)!r} (expected {exp[k]!r})" for k in keys if widget.get(k) != exp[k])
        failures.append(f"the widget showing {viz_id!r} changed: {changed}")
    return failures


def _named_tab(dashboard: dict, tab_id: str | None) -> tuple[dict | None, str]:
    """The tab an entry of ``layout``, ``filter_bar`` or ``sizes`` names, and how to refer to it in a failure.

    An entry without ``tab`` is for a dashboard with one tab only, root sections included: on a
    dashboard with several it would be a guess which one the case meant, so it is a failure.
    """
    tabs = _tabs_of(dashboard)
    if tab_id is None:
        if len(tabs) != 1:
            return None, f"the dashboard has {len(tabs)} tabs, so the expectation must name one"
        return tabs[0], "the dashboard"
    tab = next((t for t in tabs if t.get("id") == tab_id), None)
    return tab, f"tab {tab_id!r}" if tab is not None else f"the dashboard has no tab {tab_id!r}"


def _check_layout(dashboard: dict, new_ids: _Charts, expected: list[dict]) -> list[str]:
    """Each named layout must hold exactly the expected sections, in order, each with exactly its widgets in order.

    Exact on purpose. A move that leaves the widget where it was, places a second copy, or puts
    it in the wrong section keeps every chart "on the dashboard", and so does a removal that
    never happened; only the whole arrangement tells them apart.

    The layout is a tab's own, or with ``container_path`` the container that path reaches from
    it, compared on ``layout_direction`` too when the entry states it. A section's ``title`` is
    compared when the entry states it, ``null`` meaning untitled. Its ``visualizations`` list the
    charts, ``[]`` for a section without any, and the widgets that show no visualization are
    left out on both sides. Its ``widgets`` instead list every child: a chart is an id, or
    ``{"title": ...}`` for one the agent authored, a note ``{"text": ...}``, a switcher
    ``{"switcher": [charts]}`` and a container ``{"container": id}``, which is how a swap of a note
    and a chart, a switcher taken apart, or a chart moved next to a container, is told from the
    arrangement asked for.

    Each ``match`` entry of one layout, a switcher's members included, needs a chart of its own:
    two placements of one combo chart do not answer two entries that ask for a chart each.
    """
    failures: list[str] = []
    for entry in expected:
        picks: list[tuple[dict, str]] = []
        tab, where = _named_tab(dashboard, entry.get("tab"))
        if tab is None:
            failures.append(where)
            continue
        sections = tab.get("sections") or []
        if "container_path" in entry:
            container, where = _container_at(sections, entry["container_path"], where)
            if container is None:
                failures.append(where)
                continue
            sections = container.get("sections") or []
            # The converter writes no direction for a row, and the dashboard lays a container out as one.
            direction = container.get("layout_direction") or "row"
            if "layout_direction" in entry and direction != entry["layout_direction"]:
                failures.append(f"{where} is laid out as a {direction}, expected a {entry['layout_direction']}")
        wanted = entry["sections"]
        if len(sections) != len(wanted):
            titles = ", ".join(repr(s.get("title")) for s in sections)
            failures.append(f"{where} has {len(sections)} section(s) ({titles}), expected {len(wanted)}")
            continue
        for index, (section, want) in enumerate(zip(sections, wanted, strict=True)):
            if "title" in want and _norm(str(section.get("title") or "")) != _norm(str(want["title"] or "")):
                failures.append(
                    f"{where} section {index} is titled {section.get('title')!r}, expected {want['title']!r}"
                )
            if "widgets" in want:
                children = section.get("widgets") or []
                if len(children) != len(want["widgets"]) or not all(
                    _holds(w, new_ids, c) for w, c in zip(children, want["widgets"], strict=True)
                ):
                    shown = [_widget_entry(w) for w in children]
                    failures.append(f"{where} section {index} holds {shown}, expected {want['widgets']}")
                else:
                    picks.extend(
                        p for w, c in zip(children, want["widgets"], strict=True) for p in _content_picks(w, c)
                    )
                continue
            charts = [w for w in section.get("widgets") or [] if w.get("visualization")]
            charts_wanted = want["visualizations"]
            if len(charts) != len(charts_wanted) or not all(
                _matching_widgets([w], new_ids, _chart_entry(c)) for w, c in zip(charts, charts_wanted, strict=True)
            ):
                shown = [w.get("visualization") for w in charts]
                failures.append(f"{where} section {index} holds {shown}, expected {charts_wanted}")
            else:
                picks.extend(p for w, c in zip(charts, charts_wanted, strict=True) for p in _content_picks(w, c))
        taken: dict[str, dict] = {}
        for exp, viz_id in picks:
            if viz_id in taken:
                failures.append(
                    f"{where}: chart {_chart_label(exp)!r} is the chart {viz_id!r} that "
                    f"{_chart_label(taken[viz_id])!r} already takes; each needs a chart of its own"
                )
            else:
                taken[viz_id] = exp
    return failures


def _content_picks(widget: dict, expected: str | dict) -> list[tuple[dict, str]]:
    """The ``match`` entries a layout child answers, each with the chart that answers it.

    A switcher pairs its members with its entries in order; other entries name no content.
    """
    if isinstance(expected, dict) and "switcher" in expected:
        members = widget.get("visualizations") or []
        return [p for m, c in zip(members, expected["switcher"], strict=False) for p in _content_picks(m, c)]
    if isinstance(expected, dict) and "match" in expected:
        return [(_chart_entry(expected), str(widget.get("visualization")))]
    return []


def _container_at(sections: list[dict], path: list[dict], where: str) -> tuple[dict | None, str]:
    """The container ``path`` reaches from ``sections``, and how to name it in a failure.

    Each hop is a section and a widget index inside the layout the previous hop reached. A hop
    that lands on nothing, or on a widget that is not a container, gives ``None`` and the reason:
    the result left no container where the case expects one, which fails the case.
    """
    container: dict | None = None
    for depth, hop in enumerate(path):
        at = f"section {hop['section']}, widget_index {hop['widget_index']}"
        widgets = (sections[hop["section"]].get("widgets") or []) if hop["section"] < len(sections) else []
        if hop["widget_index"] >= len(widgets):
            return None, f"{where} has no widget at {at}"
        container = widgets[hop["widget_index"]]
        if not _is_container(container):
            return None, f"{where} holds {_widget_entry(container)!r} at {at}, not a container"
        where = f"{where} {'container at' if depth == 0 else '>'} {at}"
        sections = container.get("sections") or []
    return container, where


def _holds(widget: dict, new_ids: _Charts, expected: str | dict) -> bool:
    """Whether ``widget`` is the child a layout section's ``widgets`` entry names.

    The widget is read as the kind ``_widget_entry`` names it, so a widget carrying the keys of
    two kinds matches only the one it renders as.
    """
    shown = _widget_entry(widget)
    if isinstance(expected, dict) and ("text" in expected or "container" in expected):
        return shown == expected
    if isinstance(expected, dict) and "switcher" in expected:
        members = widget.get("visualizations") or []
        return (
            isinstance(shown, dict)
            and "switcher" in shown
            and len(members) == len(expected["switcher"])
            and all(
                _matching_widgets([m], new_ids, _chart_entry(c))
                for m, c in zip(members, expected["switcher"], strict=True)
            )
        )
    return not isinstance(shown, dict) and bool(_matching_widgets([widget], new_ids, _chart_entry(expected)))


def _widget_entry(widget: dict) -> object:
    """A child widget written the way a layout section's ``widgets`` entry names it, for a failure message.

    Kinds are read in the converter's order, container first, so a widget is named as it renders.
    """
    if _is_container(widget):
        return {"container": widget.get("container")}
    if "visualizations" in widget:
        return {"switcher": [m.get("visualization") for m in widget["visualizations"] or []]}
    if "content" in widget:
        return {"text": widget["content"]}
    return widget.get("visualization")


# The keys a dashboard parameter carries in AAC; an expectation compares the ones it states.
_PARAMETER_KEYS = ("id", "type", "value", "title", "mode")
_PARAMETER_TYPES = ("STRING", "NUMBER")
# AAC leaves an `active` parameter's mode out, so an absent mode is the active one.
_PARAMETER_MODES = ("active", "readonly", "hidden")
_DEFAULT_PARAMETER_MODE = "active"


def _parameter_key(parameter: dict, key: str) -> object:
    """A parameter's value for ``key``, reading an absent ``mode`` as the default active one."""
    if key == "mode":
        return parameter.get(key, _DEFAULT_PARAMETER_MODE)
    return parameter.get(key)


def _check_parameters(dashboard: dict, expected: list[dict]) -> list[str]:
    """The dashboard must hold exactly the expected parameters, each on the expected tab.

    A flat dashboard keeps them at the root, a tabbed one on each tab. The expectation describes
    every parameter the dashboard holds, so a tab it does not name must hold none: a tab the agent
    adds has an id minted at run time, and a parameter copied onto it is a change the case has to
    catch. A tabbed dashboard with root parameters beside its tabs fails too, as the client refuses
    a document with both.

    A parameter is matched by ``id`` and compared on the other keys its entry states, ``null``
    asserting the key is absent -- ``"value": null`` is a parameter without its own value. An
    absent ``mode`` reads as ``active``, the mode AAC leaves out.
    """
    failures: list[str] = []
    tabbed = bool(dashboard.get("tabs"))
    if tabbed and dashboard.get("parameters"):
        failures.append("the dashboard carries root parameters beside its tabs")
    named: set[str | None] = set()
    for entry in expected:
        tab, where = _named_tab(dashboard, entry.get("tab"))
        if tab is None:
            failures.append(where)
            continue
        named.add(tab.get("id"))
        actual, held_failures = _parameters_held(tab if tabbed else dashboard, where)
        failures.extend(held_failures)
        for want in entry["parameters"]:
            got = actual.pop(want["id"], None)
            if got is None:
                failures.append(f"{where} lost parameter {want['id']!r}")
                continue
            failures.extend(
                f"{where} parameter {want['id']!r}: {key} expected {want[key]!r}, got {_parameter_key(got, key)!r}"
                for key in want
                if key != "id" and not _same_parameter_value(_parameter_key(got, key), want[key])
            )
        failures.extend(f"{where} carries unexpected parameter {pid!r}" for pid in actual)
    for tab in dashboard.get("tabs") or []:
        if tab.get("id") in named:
            continue
        actual, held_failures = _parameters_held(tab, f"tab {tab.get('id')!r}")
        failures.extend(held_failures)
        failures.extend(f"tab {tab.get('id')!r} carries unexpected parameter {pid!r}" for pid in actual)
    return failures


def _same_parameter_value(actual: object, expected: object) -> bool:
    """Equal, without Python's ``True == 1``: a bool on one side only is a different value."""
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    return actual == expected


def _parameters_held(holder: dict, where: str) -> tuple[dict[str, dict], list[str]]:
    """The parameters a tab or flat dashboard holds, by id, and why any of them is unreadable."""
    held: dict[str, dict] = {}
    failures: list[str] = []
    for parameter in holder.get("parameters") or []:
        if not isinstance(parameter, dict):
            failures.append(f"{where} carries a parameter that is not an object: {parameter!r}")
            continue
        parameter_id = parameter.get("id")
        if not (isinstance(parameter_id, str) and parameter_id):
            failures.append(f"{where} carries a parameter without a string id: {parameter!r}")
            continue
        if parameter_id in held:
            failures.append(f"{where} carries parameter {parameter_id!r} more than once")
            continue
        held[parameter_id] = parameter
    return held, failures


# How a `sizes` entry names its widget, and what it asks of the widget's size.
_SIZE_SELECTORS = ("visualization", "text", "switcher", "container", "container_path")
_SIZE_CHECKS = ("columns", "rows", "min_columns", "min_rows", "grows")
_SIZE_GROWTHS = ("rows", "columns", "size")
# The size a widget renders at when its document states none, as gen-ai reads it (`widget_columns` and
# `widget_rows` in dashboard_widget_sources.py) and the AAC converter writes it: a saved widget
# without a stored height reaches the agent without `rows`. It is not the size gen-ai gives a chart
# it adds (`DEFAULT_WIDGET_SIZE`).
_UNSTATED_WIDGET_SIZE = {"columns": 12, "rows": 22}
# The width of the dashboard grid (`MAX_WIDGET_COLUMNS` in gen-ai). A widget inside a container counts in
# the same columns, and gen-ai keeps it no wider than the container.
_GRID_COLUMNS = _UNSTATED_WIDGET_SIZE["columns"]


def _tag_set(document: dict | None) -> set[str]:
    raw = (document or {}).get("tags")
    return {tag.strip() for tag in raw if isinstance(tag, str)} if isinstance(raw, list) else set()


# The id the UI sends for a dashboard that was never saved. gen-ai gives the dashboard a new id for this
# value sent with a definition whose id is empty, and when no id comes at all
# (_relayed_or_minted_dashboard_id in gen-ai's conversation_service.py); any other id, or this one without
# that definition, it keeps. Items state the UI's shape, so only that one is accepted.
_UNSAVED_STAND_IN = "new-dashboard"


def _validate_unsaved_context(expected_output: dict, user_context: dict | None) -> None:
    """Reject an unsaved-dashboard edit whose context does not send the unsaved dashboard.

    Without it gen-ai keeps the id it is sent: a saved dashboard's id would pass the check without
    testing anything, and a stand-in without its empty definition would fail correct output.

    Raises:
        ValueError: the context is not the unsaved dashboard the expectation names.
    """
    if "unsaved_dashboard_id" not in expected_output:
        return
    view = user_context.get("view") if isinstance(user_context, dict) else None
    dashboard = view.get("dashboard") if isinstance(view, dict) else None
    definition = dashboard.get("definition") if isinstance(dashboard, dict) else None
    if not isinstance(dashboard, dict) or dashboard.get("id") != _UNSAVED_STAND_IN:
        sent = dashboard.get("id") if isinstance(dashboard, dict) else None
        raise ValueError(
            f"unsaved_dashboard_id needs a user_context whose view.dashboard.id is {_UNSAVED_STAND_IN!r}, got {sent!r}"
        )
    if not isinstance(definition, dict) or definition.get("id"):
        raise ValueError(
            "unsaved_dashboard_id needs view.dashboard.definition with an empty id, as the UI sends for a "
            f"dashboard never saved (gen-ai keeps the stand-in otherwise), got {definition!r}"
        )


def _check_unsaved_dashboard_id(addressed: tuple[tuple[str, object], ...], stand_in: str) -> list[str]:
    """Failures when an edit of an unsaved dashboard does not carry an id of its own.

    The context sends an unsaved dashboard under a stand-in id that every unsaved dashboard
    shares, so a reply that hands it back makes the client save the next one over it. gen-ai
    gives the dashboard a new id for the turn instead; it cannot be known in advance, so the
    check is that the response and the patch name the same non-empty id and that it is not
    the stand-in.
    """
    failures: list[str] = []
    for label, value in addressed:
        if not isinstance(value, str) or not value.strip():
            failures.append(f"{label} addresses no dashboard id ({value!r}), expected a new one")
        elif value.strip() == stand_in:
            failures.append(f"{label} addresses the unsaved dashboard's stand-in id {stand_in!r}, expected a new one")
    # Every value is a non-blank string once nothing failed, so the comparison cannot meet a dict or a list.
    if not failures and len({str(value).strip() for _, value in addressed}) > 1:
        failures.append(f"the response and the patch address different dashboards: {[value for _, value in addressed]}")
    return failures


def _check_dashboard_tags(dashboard: dict, base: dict | None, expected: list[str]) -> list[str]:
    """Every expected tag must be on the dashboard the response leaves behind.

    The tags are read off the document itself: gen-ai's draft tool writes them onto the
    draft (trimmed, duplicates dropped), and an edit changes them in the document the patch
    produces. Tags are compared trimmed and case-sensitively, as gen-ai's tag scope matches them; extra
    tags are allowed, so an item names the tags that must be there, not all of them. Trimming
    matches gen-ai's ``clean_tags``, which trims every tag the draft and patch tools write.

    On an edit (``base`` given) two more things must hold. An expected tag must not be on
    the saved dashboard already, or an edit that left the tags alone would pass. And every
    tag the saved dashboard carried must still be there: the editor sends the whole tag
    list, so an edit that adds a tag can drop the others. An edit that removes or renames a tag
    therefore cannot be expressed with this key.
    """
    actual = _tag_set(dashboard)
    failures: list[str] = []
    missing = [tag for tag in expected if tag.strip() not in actual]
    if missing:
        failures.append(f"the dashboard is missing tag(s) {missing}; it carries {sorted(actual)}")
    if base is not None:
        before = _tag_set(base)
        already = [tag for tag in expected if tag.strip() in before]
        if already:
            failures.append(
                f"the saved dashboard already carries tag(s) {already}, so the edit cannot show it added them"
            )
        dropped = sorted(before - actual)
        if dropped:
            failures.append(f"the edit dropped tag(s) {dropped} the saved dashboard carried")
    return failures


def _is_chart_id(value: object) -> bool:
    """A chart id the dashboard can carry: a non-empty string."""
    return isinstance(value, str) and bool(value.strip())


def _search_options(expected_output: dict) -> dict[str, list[str]] | None:
    """The ``options.search`` the case's messages carry, from its ``search_scope``, or None."""
    scope = expected_output.get("search_scope")
    if scope is None:
        return None
    options: dict[str, list[str]] = {}
    for key, wire in _SEARCH_SCOPE_KEYS.items():
        if key in scope:
            options[wire] = list(scope[key])
    return options


# ``search_scope`` key -> the field of gen-ai's ``SendMessageSearchOptions`` it is sent as.
_SEARCH_SCOPE_KEYS = {"include_tags": "includeTags", "exclude_tags": "excludeTags"}


def _validate_tag_list(where: str, value: object) -> list[str]:
    """A non-empty list of non-empty tag strings, or ValueError naming ``where``."""
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where} must be a non-empty list of tags, got {value!r}")
    if any(not isinstance(tag, str) or not tag.strip() for tag in value):
        raise ValueError(f"{where} must hold non-empty tag strings, got {value!r}")
    return value


def _check_sizes(dashboard: dict, base: dict | None, expected: list[dict]) -> list[str]:
    """Each named widget must have the expected size: exact, at least a minimum, or grown from the base.

    A widget is named by the chart it shows, a note's text (case and spacing ignored), a
    switcher's charts in order, or a container's id or ``container_path``, on the tab the entry
    names. Every placement of a named widget is checked, so a second copy cannot hide one with the
    wrong size. AAC writes the width as ``columns`` and the height as ``rows``; an absent one is the
    size the widget renders at.

    ``grows`` compares with the widget the same selector names on the dashboard before the change.
    A ``container_path`` is a position, so after a move it can name another container: name a
    container by its id there. A note reworded or a switcher whose charts changed is not found
    before the change. A container's own ``rows`` is compared, not the height its content draws.
    """
    failures: list[str] = []
    for entry in expected:
        tab, where = _named_tab(dashboard, entry.get("tab"))
        if tab is None:
            failures.append(where)
            continue
        found, label = _sized_widgets(tab, entry, where)
        if not found:
            failures.append(label)
            continue
        before: dict | None = None
        if "grows" in entry:
            base_tab, base_where = _named_tab(base or {}, entry.get("tab"))
            if base_tab is None:
                failures.append(f"{label}: growth is unknown, because before the change {base_where}")
                continue
            base_found, _ = _sized_widgets(base_tab, entry, where)
            if len(base_found) != 1:
                failures.append(f"{label} is not one widget on the dashboard before the change, so growth is unknown")
                continue
            before = base_found[0]
        for widget in found:
            failures.extend(_size_mismatch(label, widget, entry, before))
    return failures


def _sized_widgets(tab: dict, entry: dict, where: str) -> tuple[list[dict], str]:
    """The widgets on ``tab`` that a ``sizes`` entry names, and how to name them in a failure.

    An empty list comes with the reason as the label.
    """
    sections = tab.get("sections") or []
    if "container_path" in entry:
        container, label = _container_at(sections, entry["container_path"], where)
        return ([container], label) if container is not None else ([], label)
    widgets = _all_widgets(sections)
    if "container" in entry:
        label = f"{where} container {entry['container']!r}"
        found = [w for w in widgets if _is_container(w) and w.get("container") == entry["container"]]
    elif "visualization" in entry:
        label = f"{where} chart {entry['visualization']!r}"
        found = [w for w in widgets if not _is_container(w) and w.get("visualization") == entry["visualization"]]
    elif "text" in entry:
        label = f"{where} note {entry['text']!r}"
        found = [
            w
            for w in widgets
            if not _is_container(w)
            and "visualizations" not in w
            and isinstance(w.get("content"), str)
            and _norm(w["content"]) == _norm(entry["text"])
        ]
    else:
        label = f"{where} switcher {entry['switcher']!r}"
        found = [
            w
            for w in widgets
            if not _is_container(w)
            and "visualizations" in w
            and [m.get("visualization") for m in w["visualizations"] or []] == entry["switcher"]
        ]
    return (found, label) if found else ([], f"{label} is not on the dashboard")


def _all_widgets(sections: list[dict]) -> list[dict]:
    """Every widget of ``sections`` in document order, each container followed by the widgets inside it."""
    widgets: list[dict] = []
    for section in sections:
        for widget in section.get("widgets") or []:
            widgets.append(widget)
            if _is_container(widget):
                widgets.extend(_all_widgets(widget.get("sections") or []))
    return widgets


def _widget_size(widget: dict, key: str) -> float:
    """The ``columns`` or ``rows`` a widget renders at: the one it states, or the default.

    Read as gen-ai reads it. ``columns`` counts only as a whole number, so ``6.0`` reads as absent.
    ``rows`` may be a float, because gen-ai writes a container's computed height as one. Any other
    value reads as absent.
    """
    value = widget.get(key)
    kinds = (int, float) if key == "rows" else (int,)
    if isinstance(value, kinds) and not isinstance(value, bool):
        return value
    return _UNSTATED_WIDGET_SIZE[key]


def _size_mismatch(label: str, widget: dict, entry: dict, before: dict | None) -> list[str]:
    """Why ``widget`` does not have the size ``entry`` asks for, or nothing."""
    failures: list[str] = []
    for key in ("columns", "rows"):
        actual = _widget_size(widget, key)
        if key in entry and actual != entry[key]:
            failures.append(f"{label}: {key} expected {entry[key]!r}, got {actual!r}")
        minimum = entry.get(f"min_{key}")
        if minimum is not None and actual < minimum:
            failures.append(f"{label}: {key} expected at least {minimum!r}, got {actual!r}")
    if before is not None:
        failures.extend(_growth_mismatch(label, widget, before, entry["grows"]))
    return failures


def _growth_mismatch(label: str, widget: dict, before: dict, grows: str) -> list[str]:
    """Why ``widget`` did not grow from ``before`` the way ``grows`` asks, or nothing.

    Neither dimension may shrink. ``rows`` or ``columns`` must then increase, and ``size`` at least one of
    them: a chart made taller by making it narrower did not grow.
    """
    sizes = {key: (_widget_size(before, key), _widget_size(widget, key)) for key in ("columns", "rows")}
    grew = {key: after > old for key, (old, after) in sizes.items()}
    shrank = any(after < old for old, after in sizes.values())
    ok = not shrank and (any(grew.values()) if grows == "size" else grew[grows])
    if ok:
        return []
    changes = ", ".join(f"{key} {old} -> {after}" for key, (old, after) in sizes.items())
    return [f"{label}: expected it to grow in {grows}, got {changes}"]


def _check_filter_bar(dashboard: dict, expected: list[dict]) -> list[str]:
    """Each named tab must carry exactly the expected filters: the kept ones by key, the new ones by content.

    ``filters`` names a filter the case knows the key of, the saved one or one the change keeps.
    ``added`` holds a filter whose key the agent mints at run time -- a new one, or one it
    replaced by removing and re-adding it -- each matched to a different filter that ``filters``
    did not claim. Anything left over fails: a filter that should have been removed, a duplicate,
    or one copied in from elsewhere. Unlike ``tab_filters``, it reads a dashboard without tabs too.

    A grouped filter is read by its own key. Its entry names the group's title as ``group``, and
    an entry without one must sit outside every group, so a filter moved into or out of a group
    fails. A group none of the expected filters sits in fails like a leftover filter -- an empty
    one, or one whose members should have been ungrouped -- and so does a key the tab carries twice.
    """
    failures: list[str] = []
    for entry in expected:
        tab, where = _named_tab(dashboard, entry.get("tab"))
        if tab is None:
            failures.append(where)
            continue
        filters = tab.get("filters") or {}
        groups = {
            key: str(value.get("title") or "")
            for key, value in filters.items()
            if isinstance(value, dict) and value.get("type") == "filter_group"
        }
        # Each filter by its own key, with the key of the group it sits in.
        actual: dict[str, tuple[dict, str | None]] = {}
        for entry_key, key, value, group in _members_of(filters):
            if key in actual:
                failures.append(f"{where} carries filter {key!r} more than once")
                continue
            actual[key] = (value, None if group is None else entry_key)
        claimed: set[str | None] = set()
        for filter_id, want in (entry.get("filters") or {}).items():
            got = actual.pop(filter_id, None)
            if got is None:
                failures.append(f"{where} lost filter {filter_id!r}")
                continue
            value, group_key = got
            failures.extend(_filter_mismatch(f"{where} filter {filter_id!r}", value, _without_group(want)))
            if _in_wanted_group(groups, group_key, want):
                claimed.add(group_key)
            else:
                sits = "no group" if group_key is None else f"group {groups[group_key]!r}"
                wanted = f"group {want['group']!r}" if "group" in want else "no group"
                failures.append(f"{where} filter {filter_id!r} sits in {sits}, expected {wanted}")
        added = entry.get("added") or []
        keys = list(actual)
        fits = [
            [
                not _filter_mismatch("", actual[key][0], _without_group(want))
                and _in_wanted_group(groups, actual[key][1], want)
                for key in keys
            ]
            for want in added
        ]
        for want, index in zip(added, _one_to_one(fits), strict=True):
            if index is None:
                failures.append(f"{where} carries no new filter matching {want!r}")
                continue
            claimed.add(actual.pop(keys[index])[1])
        failures.extend(f"{where} carries filter {key!r}, which it should not" for key in sorted(actual))
        failures.extend(
            f"{where} carries filter group {key!r} ({title!r}), which holds none of the expected filters"
            for key, title in sorted(groups.items())
            if key not in claimed
        )
    return failures


def _without_group(expected: dict) -> dict:
    return {k: v for k, v in expected.items() if k != "group"}


def _in_wanted_group(groups: dict[str, str], group_key: str | None, expected: dict) -> bool:
    """Whether a filter in the group keyed ``group_key`` (``None`` for none) sits where ``expected`` puts it."""
    if group_key is None or "group" not in expected:
        return group_key is None and "group" not in expected
    return _norm(groups[group_key]) == _norm(expected["group"])


def _one_to_one(fits: list[list[bool]]) -> list[int | None]:
    """For each row, a column it fits, no column taken twice, with as many rows matched as there can be.

    First fit is not enough: an expectation that names fewer keys can take the filter a stricter
    one needed and fail a correct dashboard on the order the entries are listed in. Each row
    that finds every fitting column taken tries to move that column's owner to another one.
    """
    owner: dict[int, int] = {}

    def claim(row: int, seen: set[int]) -> bool:
        for column, fit in enumerate(fits[row]):
            if fit and column not in seen:
                seen.add(column)
                if column not in owner or claim(owner[column], seen):
                    owner[column] = row
                    return True
        return False

    for row in range(len(fits)):
        claim(row, set())
    matched: list[int | None] = [None] * len(fits)
    for column, row in owner.items():
        matched[row] = column
    return matched


def _date_range_text(date_range: dict | None) -> str:
    """Render a date range the way a user would say it, for the simulated reply.

    Raises:
        ValueError: the range is a shape no case has needed yet. Deliberately loud — a
            silently mis-rendered range would be answered as a passing run on the wrong
            dashboard.
    """
    if date_range is None:
        return "all time"
    granularity = str(_date_key(date_range, "granularity")).lower()
    start, end = date_range.get("from"), date_range.get("to")
    empty = {
        "include": ", including rows with no date",
        "exclude": ", excluding rows with no date",
        "only": ", only rows with no date",
    }.get(str(date_range.get("empty_values")), "")
    if _is_all_time(date_range) and "empty_values" in date_range:
        return f"all time{empty}"
    if start == 0 and end == 0:
        return f"this {granularity}{empty}"
    if start == -1 and end == -1:
        return f"last {granularity}{empty}"
    raise ValueError(f"unsupported date_range for the simulated user: {date_range!r}")


def _described_chart(entry: dict) -> str:
    """A ``match`` entry as the user would ask for it: by what it shows, and by its title when it states one.

    "A new chart" unless its ``source`` is ``any``: only the charts the conversation authored
    answer it, so a reply that let the agent pick an existing one would fail it for following the
    user. ``source: any`` is as well answered by an existing chart, so its reply does not say new.
    """
    chart = "a chart" if entry.get("source") == "any" else "a new chart"
    match = entry.get("match") or {}
    titled = f" titled {entry['title']!r}" if entry.get("title") else ""

    def words(requirements: list) -> str:
        # "either net sales or total sales and orders": alternatives of one requirement are each acceptable.
        names: list[str] = []
        for requirement in requirements:
            options = [requirement] if isinstance(requirement, str) else requirement
            spoken = [o.split("/", 1)[-1].replace("_", " ").replace(".", " ") for o in options]
            names.append(spoken[0] if len(spoken) == 1 else "either " + " or ".join(spoken))
        return " and ".join(names)

    metrics = words(match.get("metrics") or [])
    dimensions = words(match.get("dimensions") or [])
    return f"{chart} of {metrics or 'the data'}" + (f" by {dimensions}" if dimensions else "") + titled


def _tab_chart_name(chart: str | dict, titles_by_id: Mapping[object, str]) -> str:
    """A chart a tab entry names, as the reply says it: a quoted title, or what a ``match`` shows."""
    if isinstance(chart, str):
        return f'"{titles_by_id.get(chart, chart)}"'
    if "match" in chart:
        return _described_chart(chart)
    return f'"{chart.get("title", "")}"'


def build_simulated_reply(expected_output: dict) -> str:
    """Build the reply the simulated user sends when the agent asks back instead of drafting.

    Deterministic and LLM-free: the only things the agent still needs are the charts and the
    date range, and the expectation states both whenever the case checks them. A fixed reply
    also keeps a failure attributable to the agent rather than to a simulated user that
    phrased things differently each run.

    The date range is said only when the case states one, ``null`` included. A case without
    the key does not look at the date filter, so naming a period would be the reply asserting
    something the case never did -- and "all time" can contradict the date filters of the
    existing charts the case expects to be reused.
    """
    visualizations = expected_output.get("visualizations") or []
    existing = [str(v.get("title", "")) for v in visualizations if v.get("id") is not None]
    authored = [str(v.get("title", "")) for v in visualizations if v.get("id") is None and "match" not in v]
    described = [_described_chart(v) for v in visualizations if v.get("id") is None and "match" in v]

    segments: list[str] = []
    if existing:
        segments.append(", ".join(existing))
    segments.extend(f'a new chart titled "{title}"' for title in authored)
    segments.extend(described)
    # Only titled tabs are said: an untitled entry asserts a tab count, and asking for "one tab"
    # out loud would be the reply leading the agent rather than the question. Each tab names its
    # charts, since `_check_tabs` requires every chart on its own tab and the agent cannot guess.
    titles_by_id = {v.get("id"): str(v.get("title", "")) for v in visualizations if v.get("id") is not None}
    placements = []
    for tab in expected_output.get("tabs") or []:
        if not tab.get("title"):
            continue
        charts = [_tab_chart_name(c, titles_by_id) for c in tab.get("visualizations") or []]
        on_tab = f'the "{tab["title"]}" tab'
        quoted = " and ".join(charts)
        placements.append(f"{quoted} on {on_tab}" if charts else on_tab)
    tabs = f"Use these tabs: {'; '.join(placements)}. " if placements else ""
    date = (
        f"Date range: {_date_range_text(expected_output.get('date_range'))}. "
        if _has_date_range(expected_output)
        else ""
    )

    return (
        f"Please use these charts: {', and '.join(segments)}. "
        f"{tabs}"
        f"{date}"
        f"Anything else is up to you. Please create the dashboard now."
    )


def _min_new_visualizations(expected_output: dict) -> int:
    """Lower bound on the number of charts the agent must author.

    Read here and nowhere else, so the value the fixture check accepts and the value the
    score compares against cannot drift apart.

    Raises:
        ValueError: the bound is not a number, or is negative — a negative bound would make
            the comparison true for any count and switch the check off without saying so.
    """
    raw = expected_output.get("min_new_visualizations") or 0
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"min_new_visualizations is not a number: {raw!r}") from exc
    if value < 0:
        raise ValueError(f"min_new_visualizations must not be negative, got {value}")
    return value


def _max_new_visualizations(expected_output: dict) -> int | None:
    """Upper bound on the number of charts the agent may author, or ``None`` for no bound.

    The bound that was missing. ``min_new_visualizations`` alone cannot express "use what is
    already there", which is the central requirement wherever a curated catalog exists: with
    only a floor, ``0`` is satisfied by any number of authored charts, so a case meant to
    assert that the agent reused existing work passes however much it invented. Pairing it
    with ``max_new_visualizations: 0`` is what turns that into an assertion.

    Absent means unbounded, which is the behaviour every fixture written before this had.
    ``0`` is a real bound and must not be read as absence.

    Raises:
        ValueError: the bound is not a number, is negative, or is below the floor — a ceiling
            under the floor cannot be satisfied by any run, so the fixture is unscoreable
            rather than strict.
    """
    raw = expected_output.get("max_new_visualizations")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_new_visualizations is not a number: {raw!r}") from exc
    if value < 0:
        raise ValueError(f"max_new_visualizations must not be negative, got {value}")
    minimum = _min_new_visualizations(expected_output)
    if value < minimum:
        raise ValueError(f"max_new_visualizations ({value}) is below min_new_visualizations ({minimum})")
    return value


def _forbidden_visualizations(expected_output: dict) -> list[dict]:
    """The ``must_not_contain`` entries, as a list."""
    return expected_output.get("must_not_contain") or []


def _answer_assertions(expected_output: dict) -> tuple[list[str], list[str], list[str]]:
    """The answer-text assertions, as ``(must_include, must_not_match, must_not_match_any_turn)``."""
    return (
        list(expected_output.get("answer_must_include") or []),
        list(expected_output.get("answer_must_not_match") or []),
        list(expected_output.get("answer_must_not_match_any_turn") or []),
    )


def _compile_pattern(pattern: object, key: str = "answer_must_not_match") -> re.Pattern[str]:
    """Compile one ``answer_must_not_match`` or ``answer_must_not_match_any_turn`` entry, naming the key on failure.

    Raises:
        ValueError: the pattern does not compile.
    """
    try:
        return re.compile(str(pattern))
    except re.error as exc:
        raise ValueError(f"{key} carries an invalid regular expression {pattern!r}: {exc}") from exc


def _expects_dashboard(expected_output: dict) -> bool:
    """Whether the case expects a dashboard at all.

    ``false`` is the refusal shape: the agent was asked for something it cannot build, and the
    right outcome is that it says so and drafts nothing. Those cases could not be authored
    before, because an expectation with no ``visualizations`` is rejected as vacuous -- and
    correctly so, since every chart check would pass against nothing. What makes a refusal
    scoreable is not relaxing that rule but replacing the assertion: the answer carries the
    whole of what the run is judged on, so a refusal fixture has to state it.
    """
    return expected_output.get("expects_dashboard", True) is not False


def _has_filters(expected_output: dict) -> bool:
    """Whether the expectation says anything about the attribute filters.

    Absent means the case does not look at them, exactly as for ``date_range``. Only the
    cases that are about preserving filters carry the key, so the others stay unaffected.
    """
    return "filters" in expected_output


def _has_date_range(expected_output: dict) -> bool:
    """Whether the expectation says anything about the date filter at all.

    Absence and ``null`` are different answers and must not be collapsed: ``null`` means the
    dashboard has to be on all time, while a missing key means the case does not look at the
    filter. Edit cases omit it because a dashboard the user has not opened carries no filter
    context, so ``patch_dashboard`` refuses filter changes outright.
    """
    return "date_range" in expected_output


# Keys the dataset loader reads from an expectation to route the item here; no check reads them.
_ROUTING_KEYS = frozenset({"test_kind"})
# Every key an expectation may state. A key outside it is read by no check, so a misspelt one,
# or one an older evaluator does not know yet, would let the case pass without the check it names.
_EXPECTATION_KEYS = (
    frozenset(
        {
            "type",
            "saved_dashboard_id",
            "unsaved_dashboard_id",
            "visualizations",
            "min_new_visualizations",
            "max_new_visualizations",
            "expects_dashboard",
            "date_range",
            "filters",
            "date_filters",
            "tab_filters",
            "tabs",
            "filter_bar",
            "layout",
            "preserved_widgets",
            "parameters",
            "sizes",
            "preview_before_placing",
            "must_not_contain",
            "answer_must_include",
            "answer_must_not_match",
            "answer_must_not_match_any_turn",
            "clarification_reply",
            "dashboard_tags",
            "search_scope",
            "new_chart_filters",
        }
    )
    | _ROUTING_KEYS
)


def _validate_expectation(expected_output: dict) -> None:
    """Reject a fixture the run could not score meaningfully, before the first API call.

    An empty ``visualizations`` would make every chart check pass vacuously, and a date range
    the simulated user cannot phrase would otherwise surface only on the branch where the
    agent asks back — passing or crashing depending on what the model chose to do that run.

    Raises:
        ValueError: the expectation is unusable, or states a key no check reads.
    """
    unknown = sorted(expected_output.keys() - _EXPECTATION_KEYS)
    if unknown:
        raise ValueError(
            f"expected_output states {unknown}, which no check reads; known keys: {sorted(_EXPECTATION_KEYS)}"
        )
    if "new_chart_filters" in expected_output:
        validate_new_chart_filters(expected_output["new_chart_filters"])
        if _max_new_visualizations(expected_output) == 0:
            raise ValueError("new_chart_filters checks created charts, but max_new_visualizations allows none")
    for key in ("answer_must_include", "answer_must_not_match", "answer_must_not_match_any_turn"):
        value = expected_output.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ValueError(f"{key} must be a list of strings, got {value!r}")
        # isinstance, not str(entry): `- no` in YAML loads as the bool False, which str()
        # turns into the assertion "false" -- a fixture that looks strict while checking
        # text the question never mentions. Same for a bare number.
        if any(not isinstance(entry, str) for entry in value):
            raise ValueError(f"{key} must be a list of strings, got {value!r}")
        if any(not entry.strip() for entry in value):
            raise ValueError(f"{key} carries an empty entry, which asserts nothing: {value!r}")
    must_include, must_not_match, must_not_match_any_turn = _answer_assertions(expected_output)
    # Compiled here so an unparseable pattern fails the fixture before the first API call,
    # rather than raising mid-scoring with a run already spent.
    for pattern in must_not_match:
        _compile_pattern(pattern)
    for pattern in must_not_match_any_turn:
        _compile_pattern(pattern, "answer_must_not_match_any_turn")

    if "clarification_reply" in expected_output:
        reply = expected_output["clarification_reply"]
        if not isinstance(reply, str) or not reply.strip():
            raise ValueError(f"clarification_reply must be a non-empty reply, got {reply!r}")
        if not _is_edit(expected_output):
            raise ValueError(
                "clarification_reply is for an edit case; a creation case is answered with the reply "
                "built from its charts and date range"
            )

    if "preview_before_placing" in expected_output:
        if expected_output["preview_before_placing"] is not True:
            raise ValueError(
                "preview_before_placing must be true when present; leave it out to skip the check, "
                f"got {expected_output['preview_before_placing']!r}"
            )
        if not _is_edit(expected_output):
            raise ValueError("preview_before_placing is for an edit case; a new draft places nothing it showed")

    if "dashboard_tags" in expected_output:
        _validate_tag_list("dashboard_tags", expected_output["dashboard_tags"])
    if "search_scope" in expected_output:
        scope = expected_output["search_scope"]
        if not isinstance(scope, dict) or not scope:
            raise ValueError(f"search_scope must name include_tags and/or exclude_tags, got {scope!r}")
        unknown_scope = sorted(scope.keys() - _SEARCH_SCOPE_KEYS.keys())
        if unknown_scope:
            raise ValueError(f"search_scope cannot state {unknown_scope}; it takes {sorted(_SEARCH_SCOPE_KEYS)}")
        lists = {key: _validate_tag_list(f"search_scope.{key}", scope[key]) for key in scope}
        both = sorted(
            {t.strip() for t in lists.get("include_tags", [])} & {t.strip() for t in lists.get("exclude_tags", [])}
        )
        if both:
            raise ValueError(f"search_scope includes and excludes the same tag(s) {both}")
        scoped_out = _forbidden_visualizations(expected_output)
        if not scoped_out:
            raise ValueError(
                "search_scope needs must_not_contain naming the charts the scope keeps out; without it the "
                "item passes whether or not the scope is applied"
            )
        if isinstance(scoped_out, list) and any(
            not isinstance(e, dict) or not _is_chart_id(e.get("id")) for e in scoped_out
        ):
            raise ValueError(
                "with search_scope, every must_not_contain entry needs the chart's id (a non-empty string): a title also matches a "
                f"new chart the agent builds under that name, got {scoped_out!r}"
            )

    forbidden = _forbidden_visualizations(expected_output)
    if not isinstance(forbidden, list):
        raise ValueError(f"must_not_contain must be a list of chart expectations, got {forbidden!r}")
    for entry in forbidden:
        if not isinstance(entry, dict):
            raise ValueError(f"a must_not_contain entry must be an object, got {entry!r}")
        if "match" in entry:
            _validate_match("must_not_contain", entry)
            if entry.get("title"):
                raise ValueError(
                    "a must_not_contain entry finds its chart by its match, and a title beside it would be "
                    f"compared with nothing; leave the title out, got {entry!r}"
                )
            if "source" not in entry:
                raise ValueError(
                    "a must_not_contain entry with a match needs a source: 'any' to keep the chart off whichever "
                    "chart shows it, existing ones on the dashboard before the turn too, or 'authored' to keep "
                    f"off only a chart the conversation authored, got {entry!r}"
                )
        elif entry.keys() & {"source", "allow_ranking"}:
            raise ValueError(
                "source says where a match may find its chart; this must_not_contain entry has no match, and an "
                f"id or a title finds every chart it names, got {entry!r}"
            )
        elif entry.get("id") is None and not str(entry.get("title") or "").strip():
            raise ValueError(f"a must_not_contain entry needs an id or a title, or a match, got {entry!r}")
        if entry.get("id") is not None and not _is_chart_id(entry["id"]):
            raise ValueError(
                f"a must_not_contain id must be a non-empty string; another value matches no chart, got {entry!r}"
            )
        unknown = sorted(entry.keys() - _FORBIDDEN_ENTRY_KEYS)
        if unknown:
            raise ValueError(
                f"a must_not_contain entry cannot state {unknown}; it takes {sorted(_FORBIDDEN_ENTRY_KEYS)}, "
                f"got {entry!r}"
            )

    if not _expects_dashboard(expected_output):
        # The refusal shape. Each of these would otherwise produce a fixture that looks strict
        # and asserts nothing, which is the failure mode the vacuity check below exists to stop.
        if expected_output.get("visualizations"):
            raise ValueError("expects_dashboard is false, so the case must not list visualizations to find")
        if _is_edit(expected_output):
            raise ValueError("expects_dashboard is false is a creation shape; an edit always produces a patch")
        if not must_include and not must_not_match and not must_not_match_any_turn:
            raise ValueError(
                "expects_dashboard is false needs an answer assertion; without one the case scores nothing "
                "beyond the absence of a draft, which an agent that fell over satisfies too"
            )
        if "sizes" in expected_output:
            raise ValueError("expects_dashboard is false, so there is no dashboard whose sizes could be checked")
        if "dashboard_tags" in expected_output:
            raise ValueError("expects_dashboard is false, so there is no dashboard whose tags could be checked")
        if "new_chart_filters" in expected_output:
            raise ValueError("expects_dashboard is false, so no created chart could be checked for its filters")
        if "search_scope" in expected_output:
            raise ValueError(
                "expects_dashboard is false, so no chart is placed and must_not_contain cannot show the "
                "search_scope was applied"
            )
    elif not expected_output.get("visualizations"):
        raise ValueError("expected_output lists no visualizations; every chart check would pass vacuously")
    if _has_date_range(expected_output):
        date_range = expected_output.get("date_range")
        # Shape first, and on both kinds of case. Only a creation case goes on to check that
        # the reply can phrase the period -- an edit records whatever range the saved dashboard
        # carries, which `_check_date_range` compares by number rather than reading aloud, so
        # demanding a phrasable one there would cap what the preserved-filter cases can cover.
        # Without the shape check a string slips through to scoring and dies there instead,
        # after the run has already been spent.
        if date_range is not None and not isinstance(date_range, dict):
            raise ValueError(f"date_range must be an object or null, got {date_range!r}")
        if date_range == {}:
            raise ValueError("date_range is empty; use null for all time or state granularity/from/to/empty_values")
        if date_range is not None:
            _validate_date_keys("date_range", date_range, ("granularity", "from", "to", "empty_values"))
            _validate_empty_values("date_range", date_range)
        if not _is_edit(expected_output):
            _date_range_text(date_range)

    filters = expected_output.get("filters")
    if filters is not None and not isinstance(filters, list):
        raise ValueError(f"filters must be a list of filter expectations, got {filters!r}")
    for entry in filters or []:
        if not isinstance(entry, dict):
            raise ValueError(f"a filter expectation must be an object, got {entry!r}")
        if not entry.get("using"):
            raise ValueError(f"a filter expectation needs the label it filters on, got {entry!r}")
        if "display_as" in entry and not (isinstance(entry["display_as"], str) and entry["display_as"]):
            raise ValueError(f"a filter's display_as must name a label, got {entry!r}")
        if "group" in entry and not (isinstance(entry["group"], str) and entry["group"]):
            raise ValueError(f"a filter's group must name the group's title, got {entry!r}")
        filter_type = _expected_filter_type(entry)
        if filter_type not in _FILTER_VALUE_KEYS:
            raise ValueError(f"a filter expectation's type must be one of {sorted(_FILTER_VALUE_KEYS)}, got {entry!r}")
        # A key outside the compared ones, a misspelling included, would assert nothing.
        compared = _ATTRIBUTE_FILTER_KEYS if filter_type == "attribute_filter" else _FILTER_VALUE_KEYS[filter_type]
        unknown = sorted(entry.keys() - {"type", "using", "group", *compared})
        if unknown:
            raise ValueError(f"a {filter_type.replace('_', ' ')} expectation cannot state {unknown}, got {entry!r}")
        if filter_type == "attribute_filter":
            _expected_selection(entry)
        elif filter_type == "text_filter":
            if not entry.get("condition") or ("value" in entry) == ("values" in entry):
                raise ValueError(f"a text filter expectation needs a condition and one of value/values, got {entry!r}")
            if "values" in entry and not isinstance(entry["values"], list):
                raise ValueError(f"a text filter's values must be a list, got {entry!r}")
            if "value" in entry and not isinstance(entry["value"], str):
                raise ValueError(f"a text filter's value must be a string, got {entry!r}")
        elif not (isinstance(entry.get("conditions"), list) and entry["conditions"]):
            raise ValueError(f"a metric value filter expectation needs its conditions, got {entry!r}")
    _validate_layout_expectations(expected_output)
    saved_id = expected_output.get("saved_dashboard_id")
    stand_in = expected_output.get("unsaved_dashboard_id")
    if "unsaved_dashboard_id" in expected_output:
        if not _is_edit(expected_output):
            raise ValueError(
                "unsaved_dashboard_id is for an edit expectation (a new draft reports no saved id at all), "
                f"got it on {_expected_type(expected_output)!r}"
            )
        if stand_in != _UNSAVED_STAND_IN:
            raise ValueError(
                f"unsaved_dashboard_id must be {_UNSAVED_STAND_IN!r}, the stand-in the UI sends and gen-ai "
                f"gives a new id; it keeps any other id it is sent, got {stand_in!r}"
            )
        if saved_id is not None:
            raise ValueError(
                "an edit expectation names either the saved dashboard (saved_dashboard_id) or the unsaved one "
                f"(unsaved_dashboard_id), got both: {saved_id!r} and {stand_in!r}"
            )
    elif _is_edit(expected_output):
        if not isinstance(saved_id, str) or not saved_id:
            raise ValueError(f"an edit expectation needs the edited dashboard's saved_dashboard_id, got {saved_id!r}")
    elif saved_id is not None:
        raise ValueError(f"a creation expectation must not name a saved_dashboard_id, got {saved_id!r}")
    _min_new_visualizations(expected_output)
    _max_new_visualizations(expected_output)


def _validate_layout_expectations(expected_output: dict) -> None:
    """Shape checks for the opt-in keys on charts, tabs, filters, preserved widgets, layout, parameters and sizes.

    Raises:
        ValueError: one of them is unusable. Loud for the same reason as the rest of the
            fixture checks: a typo would otherwise assert nothing and read green.
    """
    for chart in expected_output.get("visualizations") or []:
        unknown = sorted(chart.keys() - _CHART_ENTRY_KEYS) if isinstance(chart, dict) else []
        if unknown:
            raise ValueError(
                f"a visualizations entry cannot state {unknown}; it takes {sorted(_CHART_ENTRY_KEYS)}, got {chart!r}"
            )
        if isinstance(chart, dict) and "match" in chart:
            _validate_match("visualizations", chart)
        elif isinstance(chart, dict) and chart.keys() & {"source", "allow_ranking"}:
            raise ValueError(
                f"source and allow_ranking say where a match may find its chart; this entry has no match, got {chart!r}"
            )
        if isinstance(chart, dict) and "date_dataset" in chart and not _is_dataset_or_null(chart["date_dataset"]):
            raise ValueError(f"date_dataset must name a date dataset or be null, got {chart!r}")
        if (
            isinstance(chart, dict)
            and "chart_type" in chart
            and (not isinstance(chart["chart_type"], str) or chart["chart_type"] not in AAC_VISUALIZATION_TYPES)
        ):
            raise ValueError(f"chart_type must be an AAC visualization type, got {chart!r}")

    if "tabs" in expected_output:
        tabs = expected_output["tabs"]
        if not isinstance(tabs, list) or not tabs or not all(isinstance(t, dict) for t in tabs):
            raise ValueError(f"tabs must be a non-empty list of tab objects, got {tabs!r}")
        for tab in tabs:
            charts = tab.get("visualizations") or []
            if not isinstance(charts, list) or not all(
                (isinstance(c, str) and c)
                # A title with other keys is still a title entry, unless it carries a match, which
                # _is_chart_entry validates and which then finds the chart instead of the title.
                or (isinstance(c, dict) and c.get("title") and not c.keys() & {"match", "source", "allow_ranking"})
                or _is_chart_entry(c)
                for c in charts
            ):
                raise ValueError(
                    f"a tab's visualizations must be chart ids, {{'title': ...}} or {{'match': ...}}, got {tab!r}"
                )

    if "tab_filters" in expected_output:
        tab_filters = expected_output["tab_filters"]
        if not isinstance(tab_filters, dict) or not tab_filters:
            raise ValueError(f"tab_filters must map tab ids to their filters, got {tab_filters!r}")
        for tab_id, filters in tab_filters.items():
            if not isinstance(filters, dict) or not all(
                isinstance(f, dict) and f.get("type") for f in filters.values()
            ):
                raise ValueError(f"tab_filters[{tab_id!r}] must map filter ids to typed filters, got {filters!r}")
            for filter_id, entry in filters.items():
                _validate_bar_filter(f"tab_filters[{tab_id!r}][{filter_id!r}]", entry)

    if "date_filters" in expected_output:
        date_filters = expected_output["date_filters"]
        if not isinstance(date_filters, dict) or not date_filters:
            raise ValueError(f"date_filters must map filter ids to a range or null, got {date_filters!r}")
        for filter_id, date_range in date_filters.items():
            if date_range is not None and not isinstance(date_range, dict):
                raise ValueError(f"date_filters[{filter_id!r}] must be an object or null, got {date_range!r}")
            if date_range == {}:
                # Says nothing: null already means all time, so an empty object would only hide
                # a typo or a forgotten range.
                raise ValueError(
                    f"date_filters[{filter_id!r}] is empty; use null for all time or state granularity/from/to/empty_values"
                )
            if date_range:
                _validate_date_keys(f"date_filters[{filter_id!r}]", date_range, (*_DATE_FILTER_KEYS, "empty_values"))
                _validate_empty_values(f"date_filters[{filter_id!r}]", date_range)
            if date_range and "date" in date_range and not _is_dataset_or_null(date_range["date"]):
                raise ValueError(
                    f"date_filters[{filter_id!r}] date must name a date dataset or be null, got {date_range['date']!r}"
                )

    if "preserved_widgets" in expected_output:
        preserved = expected_output["preserved_widgets"]
        if not isinstance(preserved, list) or not preserved:
            raise ValueError(f"preserved_widgets must be a non-empty list, got {preserved!r}")
        for widget in preserved:
            if not isinstance(widget, dict) or not widget.get("visualization") or len(widget) < 2:
                raise ValueError(f"a preserved widget needs its visualization and a key to guard, got {widget!r}")

    if "layout" in expected_output:
        for entry in _layout_entries(expected_output):
            sections = entry.get("sections")
            if not isinstance(sections, list):
                raise ValueError(f"a layout entry needs its sections as a list, got {entry!r}")
            for section in sections:
                if not isinstance(section, dict) or section.keys() - {"title", "visualizations", "widgets"}:
                    raise ValueError(
                        f"a layout section takes only title and visualizations or widgets, got {section!r}"
                    )
                if section.get("title") is not None and not isinstance(section["title"], str):
                    raise ValueError(f"a layout section's title must be a string or null, got {section!r}")
                if ("visualizations" in section) == ("widgets" in section):
                    # Missing would read as "no charts" here but as "any charts" in `tabs`.
                    raise ValueError(
                        f"a layout section must list either its visualizations or its widgets, [] for none, "
                        f"got {section!r}"
                    )
                if "widgets" in section:
                    if not isinstance(section["widgets"], list) or not all(
                        _is_widget_entry(w) for w in section["widgets"]
                    ):
                        raise ValueError(
                            "a layout section's widgets must be chart ids, {'title': ...}, {'match': ...}, "
                            "{'text': ...}, "
                            f"{{'switcher': [charts]}} or {{'container': id}}, got {section!r}"
                        )
                    continue
                charts = section["visualizations"]
                if not isinstance(charts, list) or not all(_is_chart_entry(c) for c in charts):
                    raise ValueError(
                        "a layout section's visualizations must be chart ids, {'title': ...} or {'match': ...}, "
                        f"got {section!r}"
                    )

    if "filter_bar" in expected_output:
        for entry in _tab_entries(expected_output, "filter_bar", {"tab", "filters", "added"}):
            where = f"filter_bar[{entry.get('tab')!r}]"
            kept = entry.get("filters", {})
            added = entry.get("added", [])
            if not isinstance(kept, dict) or not isinstance(added, list):
                raise ValueError(f"{where} needs filters as a map of keys and added as a list, got {entry!r}")
            named = [(f"{where}[{key!r}]", f) for key, f in kept.items()]
            named += [(f"{where} added[{index}]", f) for index, f in enumerate(added)]
            for label, body in named:
                _validate_bar_filter(label, body)

    if "parameters" in expected_output:
        for entry in _tab_entries(expected_output, "parameters", {"tab", "parameters"}):
            _validate_parameter_entry(entry)
    if "sizes" in expected_output:
        _validate_size_entries(expected_output)


def _validate_size_entries(expected_output: dict) -> None:
    """Each ``sizes`` entry names one widget one way and asks at least one thing of its size.

    Raises:
        ValueError: not a non-empty list of objects, an unknown key, not exactly one selector,
            no size check, a size that is not a positive whole number or wider than the grid, a
            dimension stated both exactly and as a minimum, ``grows`` on a creation case, which has
            no dashboard before the change to grow from, a widget named twice the same way, or entries
            with and without ``tab`` side by side: one of the two always fails, on a flat dashboard or
            a tabbed one. A container named by its id in one entry and by its ``container_path`` in
            another is not caught: the path resolves only against the dashboard.
    """
    entries = expected_output["sizes"]
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"sizes must be a non-empty list of widget size objects, got {entries!r}")
    tabs = {entry.get("tab") for entry in entries}
    if None in tabs and len(tabs) > 1:
        raise ValueError(f"sizes entries either all name a tab or none does, got {entries!r}")
    named: list[tuple[str | None, str, str]] = []
    for entry in entries:
        unknown = sorted(entry.keys() - {"tab", *_SIZE_SELECTORS, *_SIZE_CHECKS})
        if unknown:
            raise ValueError(f"a sizes entry cannot state {unknown}, got {entry!r}")
        selectors = [key for key in _SIZE_SELECTORS if key in entry]
        if len(selectors) != 1:
            raise ValueError(f"a sizes entry names its widget by exactly one of {list(_SIZE_SELECTORS)}, got {entry!r}")
        tab = entry.get("tab")
        if tab is not None and not (isinstance(tab, str) and tab):
            raise ValueError(f"a sizes entry's tab must be a tab id, got {entry!r}")
        selector = selectors[0]
        if selector == "container_path":
            try:
                _container_path(entry)
            except ValueError:
                raise ValueError(
                    f"a sizes entry's container_path must be a non-empty list of {{'section', 'widget_index'}} hops, "
                    f"got {entry!r}"
                ) from None
        elif selector == "container":
            if not (isinstance(entry["container"], str) and entry["container"]):
                raise ValueError(f"a sizes entry's container must be a container id, got {entry!r}")
        elif selector == "switcher":
            members = entry["switcher"]
            if not isinstance(members, list) or not members or not all(isinstance(m, str) and m for m in members):
                raise ValueError(f"a sizes entry's switcher must list the ids of its charts in order, got {entry!r}")
        elif not (isinstance(entry[selector], str) and entry[selector].strip()):
            raise ValueError(f"a sizes entry's {selector} must be a non-empty string, got {entry!r}")
        if not any(key in entry for key in _SIZE_CHECKS):
            raise ValueError(f"a sizes entry must state one of {list(_SIZE_CHECKS)}, got {entry!r}")
        for key in ("columns", "rows", "min_columns", "min_rows"):
            if key not in entry:
                continue
            value = entry[key]
            # A height may be fractional, as gen-ai writes a container's computed height; a width may not.
            kinds = (int, float) if key.endswith("rows") else (int,)
            if not (isinstance(value, kinds) and not isinstance(value, bool) and math.isfinite(value) and value > 0):
                whole = "whole " if key.endswith("columns") else ""
                raise ValueError(f"a sizes entry's {key} must be a positive {whole}number, got {entry!r}")
            if key.endswith("columns") and value > _GRID_COLUMNS:
                raise ValueError(f"a sizes entry's {key} cannot exceed the {_GRID_COLUMNS}-column grid, got {entry!r}")
        for dimension in ("columns", "rows"):
            if dimension in entry and f"min_{dimension}" in entry:
                raise ValueError(f"a sizes entry states {dimension} both exactly and as a minimum, got {entry!r}")
        if "grows" in entry:
            if entry["grows"] not in _SIZE_GROWTHS:
                raise ValueError(f"a sizes entry's grows must be one of {list(_SIZE_GROWTHS)}, got {entry!r}")
            if not _is_edit(expected_output):
                raise ValueError(f"grows needs an edit case: a new draft has no size to grow from, got {entry!r}")
        if selector == "container_path":
            value: object = _container_path(entry)
        elif selector == "text":
            value = _norm(entry["text"])
        else:
            value = entry[selector]
        widget = (entry.get("tab"), selector, repr(value))
        if widget in named:
            raise ValueError(f"a sizes entry names a widget another entry names already; merge them, got {entry!r}")
        named.append(widget)


def _validate_parameter_entry(entry: dict) -> None:
    """A ``parameters`` entry lists the tab's parameters, each by a unique id and only AAC keys.

    Raises:
        ValueError: the list is missing, a parameter has no id, states a key AAC does not carry,
            names a type or mode AAC does not have, has a title that is not a string or a value
            its type cannot hold, or repeats an id.
    """
    where = f"parameters[{entry.get('tab')!r}]"
    parameters = entry.get("parameters")
    if not isinstance(parameters, list):
        raise ValueError(f"{where} needs parameters as a list, [] for none, got {entry!r}")
    seen: set[str] = set()
    for parameter in parameters:
        if not isinstance(parameter, dict) or not (isinstance(parameter.get("id"), str) and parameter["id"]):
            raise ValueError(f"{where} parameter must be an object with an id, got {parameter!r}")
        unknown = sorted(parameter.keys() - set(_PARAMETER_KEYS))
        if unknown:
            raise ValueError(
                f"{where} parameter {parameter['id']!r} states {unknown}, not one of {list(_PARAMETER_KEYS)}"
            )
        if "type" in parameter and parameter["type"] not in _PARAMETER_TYPES:
            raise ValueError(
                f"{where} parameter {parameter['id']!r} type must be one of {list(_PARAMETER_TYPES)}, "
                f"got {parameter['type']!r}"
            )
        if parameter.get("title") is not None and not isinstance(parameter["title"], str):
            raise ValueError(
                f"{where} parameter {parameter['id']!r} title must be a string, got {parameter['title']!r}"
            )
        if "mode" in parameter and parameter["mode"] not in _PARAMETER_MODES:
            raise ValueError(
                f"{where} parameter {parameter['id']!r} mode must be one of {list(_PARAMETER_MODES)}, "
                f"got {parameter['mode']!r}"
            )
        if parameter.get("value") is not None and not _value_fits(parameter["value"], parameter.get("type")):
            raise ValueError(
                f"{where} parameter {parameter['id']!r} value {parameter['value']!r} "
                f"does not fit type {parameter.get('type', 'STRING or NUMBER')}"
            )
        if parameter["id"] in seen:
            raise ValueError(f"{where} names parameter {parameter['id']!r} more than once")
        seen.add(parameter["id"])


def _value_fits(value: object, parameter_type: object) -> bool:
    """Whether AAC can hold ``value`` for a parameter of ``parameter_type`` (any type when unstated).

    A NUMBER parameter holds a number, a STRING one a string, so ``"10"`` on a NUMBER parameter
    could never match what the dashboard stores.
    """
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if parameter_type == "NUMBER":
        return is_number
    if parameter_type == "STRING":
        return isinstance(value, str)
    return is_number or isinstance(value, str)


def _validate_bar_filter(label: str, body: object) -> None:
    """A filter ``tab_filters`` or ``filter_bar`` expects: typed, in the AAC shape, and never a group.

    A group is not a filter there: both checks read its members by their own keys, so an
    expected ``filter_group`` could never match. Its members say which group they sit in.

    Raises:
        ValueError: the filter is unusable.
    """
    if not isinstance(body, dict) or not body.get("type"):
        raise ValueError(f"{label} must be a typed filter, got {body!r}")
    if body["type"] == "filter_group":
        raise ValueError(f"{label} is a filter_group; list its members instead, each with group set to its title")
    if "group" in body and not (isinstance(body["group"], str) and body["group"]):
        raise ValueError(f"{label} group must be the title of the filter group, got {body['group']!r}")
    if body["type"] == "attribute_filter":
        _validate_tab_attribute_filter(label, body)
    if body["type"] == "date_filter":
        _validate_date_keys(label, body, ("type", "group", *_DATE_FILTER_KEYS, "empty_values"))
        _validate_empty_values(label, body)


def _layout_entries(expected_output: dict) -> list[dict]:
    """The entries of ``layout``, each naming one layout: a tab's own, or a container on it by path.

    Raises:
        ValueError: not a non-empty list of objects, an unknown key, a malformed tab, path or
            direction, or one layout named twice. A layout is its tab and its path, the tab's own
            layout having none, so one tab can hold several entries. An entry without ``tab`` is
            for a dashboard with one tab, so it cannot sit beside an entry that names a tab: both
            could name that one tab.
    """
    entries = expected_output["layout"]
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"layout must be a non-empty list of layout objects, got {entries!r}")
    seen: set[tuple[str | None, tuple[tuple[int, int], ...]]] = set()
    for entry in entries:
        unknown = sorted(entry.keys() - {"tab", "container_path", "layout_direction", "sections"})
        if unknown:
            raise ValueError(f"a layout entry cannot state {unknown}, got {entry!r}")
        tab = entry.get("tab")
        if tab is not None and not (isinstance(tab, str) and tab):
            raise ValueError(f"a layout entry's tab must be a tab id, got {entry!r}")
        path = _container_path(entry)
        if "layout_direction" in entry and (not path or entry["layout_direction"] not in ("row", "column")):
            raise ValueError(f"a layout entry's layout_direction is 'row' or 'column' on a container, got {entry!r}")
        if (tab, path) in seen:
            target = f"the container at {entry['container_path']}" if path else "the layout"
            owner = "the dashboard" if tab is None else f"tab {tab!r}"
            raise ValueError(f"layout names {target} of {owner} more than once")
        seen.add((tab, path))
    tabs = {tab for tab, _ in seen}
    if None in tabs and len(tabs) > 1:
        raise ValueError(f"a layout entry without tab cannot sit beside one that names a tab, got {entries!r}")
    return entries


def _container_path(entry: dict) -> tuple[tuple[int, int], ...]:
    """A layout entry's ``container_path`` as ``(section, widget_index)`` hops, ``()`` for the tab's own layout.

    Raises:
        ValueError: present, but not a non-empty list of hops that each carry exactly a
            non-negative ``section`` and ``widget_index``. ``null`` and ``[]`` are refused rather
            than read as the tab's own layout: leaving the key out says that.
    """
    if "container_path" not in entry:
        return ()
    path = entry["container_path"]
    # bool is an int, so `True` would otherwise read as index 1.
    if (
        not isinstance(path, list)
        or not path
        or not all(
            isinstance(hop, dict)
            and hop.keys() == {"section", "widget_index"}
            and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in hop.values())
            for hop in path
        )
    ):
        raise ValueError(
            f"a layout entry's container_path must be a non-empty list of {{'section', 'widget_index'}} hops, "
            f"got {entry!r}"
        )
    return tuple((hop["section"], hop["widget_index"]) for hop in path)


def _is_chart_entry(entry: object) -> bool:
    """A chart as a layout section names it.

    An id, or ``{"title": ...}`` or ``{"match": ...}`` for one the agent authored.
    """
    if isinstance(entry, str):
        return bool(entry)
    if not isinstance(entry, dict):
        return False
    if entry.keys() == {"title"}:
        return isinstance(entry["title"], str) and bool(entry["title"])
    if "match" in entry and entry.keys() <= {"match", "source", "allow_ranking"}:
        try:
            _validate_match("layout", entry)
        except ValueError:
            return False
        return True
    return False


def _is_widget_entry(entry: object) -> bool:
    """A child as a layout section's ``widgets`` names it.

    That is a chart, ``{"text": ...}``, ``{"switcher": [charts]}`` or ``{"container": id}``.
    """
    if _is_chart_entry(entry):
        return True
    if not isinstance(entry, dict) or len(entry) != 1:
        return False
    if "text" in entry:
        return isinstance(entry["text"], str)
    if "container" in entry:
        return isinstance(entry["container"], str) and bool(entry["container"])
    charts = entry.get("switcher")
    return isinstance(charts, list) and bool(charts) and all(_is_chart_entry(c) for c in charts)


def _tab_entries(expected_output: dict, key: str, allowed: set[str]) -> list[dict]:
    """The entries of a per-tab expectation such as ``filter_bar``, checked for the shape they share.

    Raises:
        ValueError: not a non-empty list of objects, a key outside ``allowed``, or a tab named
            twice. An entry without ``tab`` is for a dashboard with one tab, so it must be the
            only entry: beside another, both could name that one tab.
    """
    entries = expected_output[key]
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"{key} must be a non-empty list of per-tab objects, got {entries!r}")
    seen: set[str | None] = set()
    for entry in entries:
        unknown = sorted(entry.keys() - allowed)
        if unknown:
            raise ValueError(f"a {key} entry cannot state {unknown}, got {entry!r}")
        tab = entry.get("tab")
        if tab is not None and not (isinstance(tab, str) and tab):
            raise ValueError(f"a {key} entry's tab must be a tab id, got {entry!r}")
        if tab in seen:
            raise ValueError(f"{key} names tab {tab!r} more than once")
        seen.add(tab)
    if None in seen and len(entries) > 1:
        raise ValueError(f"a {key} entry without tab must be the only entry, got {entries!r}")
    return entries


def _is_dataset_or_null(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(value))


def _validate_tab_attribute_filter(where: str, entry: dict) -> None:
    """An attribute filter in ``tab_filters`` uses the AAC shape: the selection sits under ``state``.

    The ``filters`` shorthand (``include``/``exclude``/``selection`` on the entry) does not apply
    here. Read as AAC, it would compare as "all" and pass a case that checks nothing.

    Raises:
        ValueError: the entry is not in the AAC shape.
    """
    shorthand = sorted({"include", "exclude", "selection"} & entry.keys())
    if shorthand:
        raise ValueError(f"{where} puts {shorthand} on the filter; tab_filters takes the AAC `state` object")
    state = entry.get("state")
    if state is None:
        return
    if not isinstance(state, dict):
        raise ValueError(f"{where} state must be an object, got {state!r}")
    for kind in ("include", "exclude"):
        if kind in state and not isinstance(state[kind], list):
            raise ValueError(f"{where} state.{kind} must be a list, got {state[kind]!r}")


# Every check a document case publishes only when it applies, by its score name. A report that
# gates on the dashboard skill reads these as conditional: present on a trace, it must hold.
DASHBOARD_CONDITIONAL_SCORES = (
    "patch_applies",
    "date_range_correct",
    "dashboard_filters_correct",
    "dashboard_date_bindings_correct",
    "dashboard_tabs_correct",
    "dashboard_tab_filters_correct",
    "dashboard_date_filters_correct",
    "dashboard_widgets_preserved",
    "dashboard_chart_types_correct",
    "dashboard_layout_correct",
    "dashboard_filter_bar_correct",
    "dashboard_parameters_correct",
    "dashboard_previewed_before_placing",
    "dashboard_sizes_correct",
    "dashboard_tags_correct",
    "dashboard_new_chart_filters_correct",
    "forbidden_charts_absent",
    "answer_matched",
)


@dataclass(frozen=True)
class _Applies:
    """Which of the conditional checks the case applies.

    They are published only when they do. A check that could not fail is not evidence, and
    publishing it as passed lifts `quality_score` -- the fraction of true booleans in the
    detail -- above what the run earned, which would make a creation case read better than the
    same case scored before editing existed.
    """

    patch: bool
    date: bool
    filters: bool
    date_bindings: bool = False
    tabs: bool = False
    tab_filters: bool = False
    date_filters: bool = False
    preserved_widgets: bool = False
    chart_types: bool = False
    layout: bool = False
    filter_bar: bool = False
    parameters: bool = False
    sizes: bool = False
    tags: bool = False
    new_chart_filters: bool = False
    forbidden: bool = False
    answer: bool = False
    preview: bool = False
    # Not a check of its own but a switch over the whole set: a refusal case is scored on the
    # absence of a draft and on what the answer said, so publishing the document checks beside
    # it would report six passes for a document that was never produced.
    refusal: bool = False

    @classmethod
    def of(
        cls,
        expected_output: dict,
        *,
        forbidden: bool = False,
        answer: bool = False,
        refusal: bool = False,
    ) -> _Applies:
        return cls(
            patch=_is_edit(expected_output),
            date=_has_date_range(expected_output),
            filters=_has_filters(expected_output),
            date_bindings=_has_date_bindings(expected_output),
            tabs="tabs" in expected_output,
            tab_filters="tab_filters" in expected_output,
            date_filters="date_filters" in expected_output,
            preserved_widgets="preserved_widgets" in expected_output,
            chart_types=_has_chart_types(expected_output),
            layout="layout" in expected_output,
            filter_bar="filter_bar" in expected_output,
            parameters="parameters" in expected_output,
            preview=expected_output.get("preview_before_placing") is True,
            sizes="sizes" in expected_output,
            tags="dashboard_tags" in expected_output,
            new_chart_filters="new_chart_filters" in expected_output,
            forbidden=forbidden,
            answer=answer,
            refusal=refusal,
        )


@dataclass
class DashboardEvaluation:
    """Per-run outcome of the dashboard-skill checks.

    ``strict_checks`` is what the run is scored on. ``skill_activated`` is in it because the
    expectation's type names one skill and only one: a creation fixture answered by the editor,
    or an edit fixture answered by the builder, is a routing failure even if the dashboard that
    came back looks plausible.

    ``references_carried`` stays out of the gate: gen-ai rejects a response naming an
    unresolvable chart before it can succeed, so a widget missing from the references means
    reference building degraded on the way out -- a platform fault, not the model's.
    ``titles_matched`` is also out for creation, where the title is the model's own wording;
    on an edit the expectation states the title the change must leave behind, so there it is
    scored through ``charts_matched`` instead.
    """

    drafted: bool
    part_present: bool
    charts_matched: bool
    date_range_correct: bool
    new_visualizations_met: bool
    applies: _Applies
    filters_correct: bool = True
    skill_activated: bool = False
    saved_dashboard_id_correct: bool = True
    patch_applies: bool = True
    references_carried: bool = True
    titles_matched: bool = True
    # False by default, unlike the older checks above: every early return then scores them as
    # failed without having to name them, and only the run that reached a document sets them.
    # They are published only where the case applies them, so a default never shows otherwise.
    date_bindings_correct: bool = False
    tabs_correct: bool = False
    tab_filters_correct: bool = False
    date_filters_correct: bool = False
    widgets_preserved: bool = False
    chart_types_correct: bool = False
    layout_correct: bool = False
    filter_bar_correct: bool = False
    parameters_correct: bool = False
    previewed_before_placing: bool = False
    sizes_correct: bool = False
    tags_correct: bool = False
    new_chart_filters_correct: bool = False
    forbidden_absent: bool = True
    answer_matched: bool = True
    # Whether EITHER dashboard-producing tool was called at all, successful or not. Only a
    # refusal case reads it: everywhere else a failed call is a retry the agent recovered
    # from, which is why `_extract_tool_result` skips it.
    producing_tool_called: bool = False
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def strict_pass(self) -> bool:
        return all(self.strict_checks.values())

    @property
    def strict_checks(self) -> dict[str, bool]:
        if self.applies.refusal:
            # Named for what has to be true, not negated at read time: `dashboard_not_drafted`
            # false means a dashboard came back from a case that asked for none, which is the
            # failure. A successful tool call with no part, or a part with no successful call,
            # are each a dashboard the user would be shown.
            #
            # The third term is the one that is easy to miss: an agent that CALLED the tool and
            # had the call rejected leaves no result and no part, so the first two would read it
            # as a clean refusal. It is not one -- the agent tried to build and the tool stopped
            # it, and scoring that as correct credits the model for a guardrail.
            checks = {
                "dashboard_not_drafted": (
                    not self.drafted and not self.part_present and not self.producing_tool_called
                ),
                "dashboard_skill_activated": self.skill_activated,
            }
            if self.applies.answer:
                checks["answer_matched"] = self.answer_matched
            return checks
        checks = {
            # Kept as-is through the editing work: every Langfuse view, saved filter and
            # combo-report field list already refers to it, and a rename would break them for
            # a word. It means "the tool that had to succeed did", patch or draft.
            "dashboard_drafted": self.drafted,
            "dashboard_part_present": self.part_present,
            "dashboard_skill_activated": self.skill_activated,
            "saved_dashboard_id_correct": self.saved_dashboard_id_correct,
            "charts_matched": self.charts_matched,
            "new_visualizations_met": self.new_visualizations_met,
        }
        if self.applies.patch:
            checks["patch_applies"] = self.patch_applies
        if self.applies.date:
            checks["date_range_correct"] = self.date_range_correct
        if self.applies.filters:
            # Prefixed: alert_skill already publishes a `filters_correct` score, and the combo
            # report resolves a trace's skill by which score names it carries.
            checks["dashboard_filters_correct"] = self.filters_correct
        # All prefixed, for the same reason as the filters check: the combo report tells skills
        # apart by the score names a trace carries.
        if self.applies.date_bindings:
            checks["dashboard_date_bindings_correct"] = self.date_bindings_correct
        if self.applies.tabs:
            checks["dashboard_tabs_correct"] = self.tabs_correct
        if self.applies.tab_filters:
            checks["dashboard_tab_filters_correct"] = self.tab_filters_correct
        if self.applies.date_filters:
            checks["dashboard_date_filters_correct"] = self.date_filters_correct
        if self.applies.preserved_widgets:
            checks["dashboard_widgets_preserved"] = self.widgets_preserved
        if self.applies.chart_types:
            checks["dashboard_chart_types_correct"] = self.chart_types_correct
        if self.applies.layout:
            checks["dashboard_layout_correct"] = self.layout_correct
        if self.applies.filter_bar:
            checks["dashboard_filter_bar_correct"] = self.filter_bar_correct
        if self.applies.parameters:
            checks["dashboard_parameters_correct"] = self.parameters_correct
        if self.applies.preview:
            checks["dashboard_previewed_before_placing"] = self.previewed_before_placing
        if self.applies.sizes:
            checks["dashboard_sizes_correct"] = self.sizes_correct
        if self.applies.tags:
            checks["dashboard_tags_correct"] = self.tags_correct
        if self.applies.new_chart_filters:
            checks["dashboard_new_chart_filters_correct"] = self.new_chart_filters_correct
        if self.applies.forbidden:
            checks["forbidden_charts_absent"] = self.forbidden_absent
        if self.applies.answer:
            checks["answer_matched"] = self.answer_matched
        return checks

    @property
    def diagnostics(self) -> dict[str, bool]:
        """Observed but not scored — see the class docstring.

        ``titles_matched`` reports the titles on both kinds of case, but only creation leaves
        it out of the gate -- an edit scores the same mismatches through ``charts_matched``,
        because there the expectation states the title the change must leave behind. Keeping
        the score in both cases is what makes the creation decision reviewable later.

        Both chart-level observations are omitted whenever no document was scored -- no part
        read, or a patch that would not apply. Reporting them as true would claim references
        and titles were fine on a run that never produced anything to look at.
        """
        observed: dict[str, bool] = {}
        if self.part_present and self.patch_applies:
            observed["references_carried"] = self.references_carried
            observed["titles_matched"] = self.titles_matched
        return observed


@dataclass
class DashboardRunResult:
    """Outcome of one K-run conversation, creating or editing."""

    conversation_id: str
    evaluation: DashboardEvaluation
    tool_result: dict | None = None
    dashboard_part: dict | None = None
    patch_part: dict | None = None
    total_turns: int = 0
    total_steps: int = 0
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    # The set_skills calls of attempts the chat client retried, read back from the stored
    # conversation: kept only for a send whose answer declared no skills, since those calls
    # are then what routed the agent.
    failed_attempt_skill_calls: list[ToolCallEvent] = field(default_factory=list)
    # The draft_dashboard or patch_dashboard call graded in place of one of the kept turns: a call of an
    # attempt the chat client retried, read back with its stored result, whose dashboard or patch a later
    # reply showed (see ``_recovered_producing_result``). None when the graded call is a kept turn's own.
    graded_failed_attempt_call: ToolCallEvent | None = None
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    timings: PhaseTimings = field(default_factory=PhaseTimings)
    # This run's own wall time, from just before its chat call to the end of its scoring.
    run_latency_s: float = 0.0
    # Why the loop stopped -- see LoopExit. A dashboard not produced alone cannot tell a
    # refusal from a run that hit max_iterations while still on track (matches
    # kda_skill.py/alert_skill.py). The chat failure exits are reachable (see
    # chat_failure_exit); SIMULATED_USER_FAILED is not --
    # this loop's follow-up is built from the expectation by build_simulated_reply, with no
    # judge call that could fail.
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED


@dataclass
class AgenticDashboardSummary:
    """Aggregated outcome of K runs, creating or editing."""

    run_results: list[DashboardRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: DashboardRunResult


def evaluate_dashboard_response(
    tool_result: dict | None,
    dashboard_part: dict | None,
    expected_output: dict,
    skill_activated: bool,
    patch_part: dict | None = None,
    answer_text: str = "",
    producing_tool_called: bool = False,
    shown_visualization_ids: frozenset[str] = frozenset(),
    earlier_answers: tuple[str, ...] = (),
    earlier_authored: Mapping[str, dict] | None = None,
) -> DashboardEvaluation:
    """Score one dashboard response against its expectation.

    Creation reads the drafted dashboard straight off the ``dashboard`` part. Editing reads
    two parts -- the saved dashboard as it stood, and the patch against it -- and scores the
    document that results from applying one to the other, never the base.

    ``earlier_authored`` are the charts earlier turns of the conversation authored, body by id:
    a response carries only the bodies of the charts it authored itself, and an ``id: null``
    entry must still find a chart an earlier turn put on the dashboard.

    Pure: no network, no conversation state, so the whole assertion surface is unit-testable
    without an agent.
    """
    is_edit = _is_edit(expected_output)
    forbidden = _forbidden_visualizations(expected_output)
    must_include, must_not_match, must_not_match_any_turn = _answer_assertions(expected_output)
    expects_dashboard = _expects_dashboard(expected_output)
    applies = _Applies.of(
        expected_output,
        forbidden=bool(forbidden),
        answer=bool(must_include or must_not_match or must_not_match_any_turn),
        refusal=not expects_dashboard,
    )
    tool = _producing_tool(expected_output)
    answer_failures = _check_answer(answer_text, must_include, must_not_match, must_not_match_any_turn, earlier_answers)

    if not expects_dashboard:
        # The whole of a refusal case: nothing was drafted, and the answer said the right
        # thing. Scored before the branches below so the absence of a tool result reads as the
        # outcome asked for rather than as "the agent never produced a successful draft".
        drafted = tool_result is not None
        return DashboardEvaluation(
            drafted=drafted,
            part_present=dashboard_part is not None,
            charts_matched=True,
            date_range_correct=True,
            filters_correct=True,
            new_visualizations_met=True,
            applies=applies,
            skill_activated=skill_activated,
            producing_tool_called=producing_tool_called,
            answer_matched=not answer_failures,
            failures=[
                *(
                    [f"the case expects no dashboard, but the agent produced a successful {tool} call"]
                    if drafted
                    else []
                ),
                *(
                    ["the case expects no dashboard, but the response carries a 'dashboard' part"]
                    if dashboard_part is not None
                    else []
                ),
                *(
                    [
                        "the case expects no dashboard, but the agent called a dashboard-producing "
                        "tool (the call did not succeed, or its reply was lost)"
                    ]
                    if producing_tool_called and not drafted
                    else []
                ),
                *answer_failures,
            ],
        )

    if tool_result is None:
        return DashboardEvaluation(
            drafted=False,
            part_present=False,
            charts_matched=False,
            date_range_correct=False,
            filters_correct=False,
            new_visualizations_met=False,
            applies=applies,
            skill_activated=skill_activated,
            saved_dashboard_id_correct=False,
            patch_applies=False,
            answer_matched=not answer_failures,
            failures=[f"the agent never produced a successful {tool} call", *answer_failures],
        )

    min_new = _min_new_visualizations(expected_output)
    max_new = _max_new_visualizations(expected_output)
    actual_new = tool_result.get("new_visualization_count")
    if isinstance(actual_new, int):
        over = max_new is not None and actual_new > max_new
        new_met = actual_new >= min_new and not over
        # Naming the shortfall, never "expected at least 0" -- see the envelope branch below.
        # The ceiling is reported as its own sentence: "too few" and "too many" are opposite
        # diagnoses and a single range message would make whoever reads the failure work out
        # which end was missed.
        new_failures: list[str] = []
        if actual_new < min_new:
            new_failures.append(f"expected at least {min_new} authored chart(s), tool reported {actual_new}")
        if over:
            new_failures.append(f"expected at most {max_new} authored chart(s), tool reported {actual_new}")
    else:
        # Not a shortfall: the tool result no longer carries the key. Said plainly, because
        # "expected at least 0 authored chart(s), tool reported None" reads as a broken test
        # and would send whoever is on nightly duty looking at the model instead.
        new_met = False
        new_failures = [f"the {tool} result carries no new_visualization_count (got {actual_new!r})"]

    missing_parts: list[str] = []
    if dashboard_part is None:
        missing_parts.append("dashboard")
    if is_edit and patch_part is None:
        missing_parts.append(_PATCH_TYPE)
    if missing_parts:
        return DashboardEvaluation(
            drafted=True,
            part_present=False,
            charts_matched=False,
            date_range_correct=False,
            filters_correct=False,
            new_visualizations_met=new_met,
            applies=applies,
            skill_activated=skill_activated,
            saved_dashboard_id_correct=False,
            patch_applies=False,
            answer_matched=not answer_failures,
            failures=[
                f"the response carries no {' and no '.join(repr(p) for p in missing_parts)} part",
                *new_failures,
                *answer_failures,
            ],
        )

    assert dashboard_part is not None  # noqa: S101  narrowed by missing_parts above
    base = dashboard_part.get("dashboard") or {}
    base_references = dashboard_part.get("references") or {}
    expected_saved_id = expected_output.get("saved_dashboard_id")
    actual_saved_id = dashboard_part.get("saved_dashboard_id")

    saved_failures: list[str] = []
    patch_failures: list[str] = []

    if is_edit:
        patch = (patch_part or {}).get("patch") or {}
        patch_references = patch.get("references") or {}
        # The patch names the dashboard it addresses; the part names the one it shipped with.
        # Both have to be the dashboard the fixture asked to edit, or the change landed
        # somewhere nobody looked.
        addressed = (("the response", actual_saved_id), ("the patch", patch.get("dashboard_id")))
        if "unsaved_dashboard_id" in expected_output:
            saved_failures.extend(_check_unsaved_dashboard_id(addressed, expected_output["unsaved_dashboard_id"]))
        else:
            for label, value in addressed:
                if value != expected_saved_id:
                    saved_failures.append(f"{label} addresses dashboard {value!r}, expected {expected_saved_id!r}")
        document, patch_error = _apply_patch(base, patch.get("operations") or [])
        if patch_error is not None:
            patch_failures.append(patch_error)
            document = None
        # A chart an earlier turn authored is in neither part: gen-ai keeps only the ids it can verify in
        # the workspace in a base's references, and an unsaved chart is not there yet. It is known, not lost.
        authored = {**(earlier_authored or {}), **authored_charts(patch_references)}
        known_ids = (
            {v.get("id") for v in base_references.get("visualizations") or [] if v.get("id")}
            | {v.get("id") for v in patch_references.get("visualizations") or [] if v.get("id")}
            | authored.keys()
        )
        bodies = {**(earlier_authored or {}), **_bodies_by_id(base_references, patch_references)}
    else:
        if actual_saved_id is not None:
            saved_failures.append(f"a new draft must not be saved yet, but it reports id {actual_saved_id!r}")
        document = base
        authored = {**(earlier_authored or {}), **authored_charts(base_references)}
        known_ids = {v.get("id") for v in base_references.get("visualizations") or [] if v.get("id")} | authored.keys()
        bodies = {**(earlier_authored or {}), **_bodies_by_id(base_references)}
    new_ids = _Charts(authored, bodies)

    if document is None:
        return DashboardEvaluation(
            drafted=True,
            part_present=True,
            charts_matched=False,
            date_range_correct=False,
            filters_correct=False,
            new_visualizations_met=new_met,
            applies=applies,
            skill_activated=skill_activated,
            saved_dashboard_id_correct=not saved_failures,
            patch_applies=False,
            answer_matched=not answer_failures,
            failures=[*patch_failures, *saved_failures, *new_failures, *answer_failures],
        )

    widgets = _widgets_of(document)
    chart_failures, title_mismatches = _check_visualizations(
        widgets, new_ids, expected_output.get("visualizations") or []
    )
    # On an edit the title is part of what was asked for, so it fails the case; on creation it
    # is only recorded. Either way `titles_matched` reads the mismatches themselves, never the
    # list they were routed into -- a score that says "titles fine" beside a failed rename is
    # worse than no score at all.
    if is_edit:
        chart_failures = [*chart_failures, *title_mismatches]
        title_notes: list[str] = []
    else:
        title_notes = title_mismatches
    forbidden_failures = _check_forbidden(widgets, forbidden, new_ids)
    if forbidden_failures and "search_scope" in expected_output:
        scope = _search_options(expected_output)
        already_placed = {w.get("visualization") for w in _widgets_of(base)} if is_edit else set()
        stuck = [e["id"] for e in forbidden if e.get("id") in already_placed]
        forbidden_failures = [f"{failure} (the request carried search scope {scope})" for failure in forbidden_failures]
        if stuck:
            forbidden_failures.append(
                f"fixture error, not a scope failure: must_not_contain names {stuck}, already on the saved "
                "dashboard; gen-ai keeps a chart the dashboard already places, so this item cannot pass"
            )
    reference_notes = _check_references(widgets, known_ids)
    date_failures = (
        _check_date_range(document, expected_output.get("date_range"), applies.patch)
        if _has_date_range(expected_output)
        else []
    )
    filter_failures = (
        _check_filters(document, expected_output.get("filters") or []) if _has_filters(expected_output) else []
    )
    binding_failures = (
        _check_date_bindings(widgets, new_ids, expected_output.get("visualizations") or [])
        if applies.date_bindings
        else []
    )
    tab_failures = _check_tabs(document, new_ids, expected_output["tabs"]) if applies.tabs else []
    tab_filter_failures = _check_tab_filters(document, expected_output["tab_filters"]) if applies.tab_filters else []
    date_filter_failures = (
        _check_date_filters(document, expected_output["date_filters"]) if applies.date_filters else []
    )
    preserved_failures = (
        _check_preserved_widgets(widgets, expected_output["preserved_widgets"]) if applies.preserved_widgets else []
    )
    chart_type_failures, chart_type_notes = (
        _check_chart_types(widgets, new_ids, expected_output.get("visualizations") or [], bodies)
        if applies.chart_types
        else ([], [])
    )
    layout_failures = _check_layout(document, new_ids, expected_output["layout"]) if applies.layout else []
    filter_bar_failures = _check_filter_bar(document, expected_output["filter_bar"]) if applies.filter_bar else []
    parameter_failures = _check_parameters(document, expected_output["parameters"]) if applies.parameters else []
    preview_failures = (
        _check_previewed(_placed_existing_visualizations(base, document, new_ids), shown_visualization_ids, bodies)
        if applies.preview
        else []
    )
    size_failures = _check_sizes(document, base if is_edit else None, expected_output["sizes"]) if applies.sizes else []
    tag_failures = (
        _check_dashboard_tags(document, base if is_edit else None, expected_output["dashboard_tags"])
        if applies.tags
        else []
    )
    new_chart_filter_failures = (
        new_chart_filter_misses(
            expected_output["new_chart_filters"],
            _placed_authored_charts(document, authored),
        )
        if applies.new_chart_filters
        else []
    )

    return DashboardEvaluation(
        drafted=True,
        part_present=True,
        charts_matched=not chart_failures,
        date_range_correct=not date_failures,
        filters_correct=not filter_failures,
        new_visualizations_met=new_met,
        applies=applies,
        skill_activated=skill_activated,
        saved_dashboard_id_correct=not saved_failures,
        patch_applies=True,
        references_carried=not reference_notes,
        titles_matched=not title_mismatches,
        date_bindings_correct=not binding_failures,
        tabs_correct=not tab_failures,
        tab_filters_correct=not tab_filter_failures,
        date_filters_correct=not date_filter_failures,
        widgets_preserved=not preserved_failures,
        chart_types_correct=not chart_type_failures,
        layout_correct=not layout_failures,
        filter_bar_correct=not filter_bar_failures,
        parameters_correct=not parameter_failures,
        previewed_before_placing=not preview_failures,
        sizes_correct=not size_failures,
        tags_correct=not tag_failures,
        new_chart_filters_correct=not new_chart_filter_failures,
        forbidden_absent=not forbidden_failures,
        answer_matched=not answer_failures,
        failures=[
            *chart_failures,
            *forbidden_failures,
            *saved_failures,
            *date_failures,
            *filter_failures,
            *binding_failures,
            *tab_failures,
            *tab_filter_failures,
            *date_filter_failures,
            *preserved_failures,
            *chart_type_failures,
            *layout_failures,
            *filter_bar_failures,
            *parameter_failures,
            *preview_failures,
            *size_failures,
            *tag_failures,
            *new_chart_filter_failures,
            *new_failures,
            *answer_failures,
        ],
        notes=[*title_notes, *reference_notes, *chart_type_notes],
    )


# Long enough for a question with its options, short enough to keep the assertion message readable.
_QUOTED_QUESTION_CHARS = 300


def _asked_question(chat_result: ChatResult, response_text: str) -> str:
    """What the agent asked: the ``clarifyingQuestions`` part's questions when it sent one, else its text.

    The structured part is what ``classify_reply`` reads as the question, and prose sent beside it
    ("I need more details.") would quote the lead-in rather than what was asked.
    """
    questions = [str(q.get("text") or "").strip() for q in all_questions(chat_result)]
    return " ".join(q for q in questions if q) or response_text


def _quote(text: str) -> str:
    """The agent's words cut to a readable length and quoted, or a marker when it said nothing."""
    clipped = clip(text, _QUOTED_QUESTION_CHARS)
    return repr(clipped) if clipped else "(no text)"


def _unacted_edit_note(response_text: str) -> str:
    """Say what an edit run stopped on when the agent neither patched nor asked.

    Not scored, like ``_unanswered_edit_note``: it tells a reply that gave up apart from one that asked.
    """
    return f"the agent replied on an edit without a patch or a question, so the run stopped: {_quote(response_text)}"


def _unanswered_edit_note(question: str, *, replied: bool, has_reply: bool) -> str:
    """Say which question an edit run stopped on, so triage can tell a fixture gap from the agent.

    Not scored: the run already fails on the missing patch, and this only says why it never got one.
    """
    quoted = _quote(question)
    if replied:
        return f"the agent asked again after the case's clarification_reply, and the run stopped: {quoted}"
    if has_reply:
        return f"the turn budget ran out before the case's clarification_reply could be sent: {quoted}"
    return f"the agent asked back on an edit and the case has no clarification_reply, so the run stopped: {quoted}"


def _execute_single_dashboard_run(
    client: ChatClient,
    conversation_id: str,
    question: str,
    expected_output: dict,
    max_iterations: int,
) -> DashboardRunResult:
    """Drive one conversation until the agent produces a dashboard, then evaluate it.

    Nothing is cleaned up on the way out by design: gen-ai keeps the draft and any authored
    chart in conversation state and persists neither until a user saves from the UI.
    """
    tool = _producing_tool(expected_output)
    is_edit = _is_edit(expected_output)
    expects_dashboard = _expects_dashboard(expected_output)
    answer_text = ""
    # The prose of the turn behind answer_text. An earlier turn reaches answer_must_not_match_any_turn by
    # its prose only: a clarifyingQuestions part carries chart refs as gen-ai's prompt asks, which the UI shows
    # as chips, so a token in it is no raw token the user reads. The last turn that spoke is answer_text
    # as rendered, structured parts included, since it states the outcome the answer checks are about.
    answer_prose = ""
    earlier_answers: list[str] = []
    tool_result: dict | None = None
    dashboard_part: dict | None = None
    patch_part: dict | None = None
    turns = 0
    steps = 0
    current_question = question
    # Validated to be on an edit case only, and a non-empty string when present.
    clarification_reply: str | None = expected_output.get("clarification_reply")
    reply_sent = False
    # Why an edit stopped without a patch, appended to the evaluation as an unscored note.
    edit_note: str | None = None
    reasoning_steps: list[str] = []
    response_id: str | None = None
    all_tool_call_events: list[ToolCallEvent] = []
    failed_attempt_skill_calls: list[ToolCallEvent] = []
    # Every call of the retried attempts read back with a stored result, from every turn so far: a reply
    # can show a draft made by an earlier turn's lost attempt.
    recovered_calls: list[ToolCallEvent] = []
    graded_failed_attempt_call: ToolCallEvent | None = None
    # Time spent reading retried attempts back, taken out of the run's wall time: it is the
    # harness's, not the agent's.
    harness_read_s = 0.0
    all_reasoning_step_events: list[ReasoningStepEvent] = []
    # Every chart shown to the user as a visualization part, in any turn up to and including the one
    # that produced the patch: the editor usually shows a chart and places it after the user's yes, and
    # sometimes shows and places it in one turn. Both put the chart in front of the user.
    shown_visualization_ids: set[str] = set()
    timings = PhaseTimings()
    turn_offset = 0.0
    tool_index_offset = 0
    reasoning_index_offset = 0
    # Defaults to BUDGET_EXHAUSTED: every other exit assigns explicitly, so a loop that
    # simply runs out of range() is labelled correctly with no trailing else.
    exit_reason = LoopExit.BUDGET_EXHAUSTED

    run_started = time.monotonic()
    for iteration in range(max_iterations):
        turns += 1
        agent_started = time.monotonic()
        try:
            chat_result = client.send_message(conversation_id, current_question)
        except ChatError as exc:
            # Recorded rather than left to escape: this runs inside one of K runs, so an
            # uncaught ChatError discarded every run already completed along with this one's
            # exit_reason, and the item surfaced as a bare error with no per-run diagnosis.
            # Matches metric_skill.py and conversation.py, which record it the same way.
            timings.agent_s += time.monotonic() - agent_started
            print(f"[CHAT] send_message failed for conversation {conversation_id}: {exc}")
            partial = exc.partial_result
            if partial is not None:
                # The last answer bounds the walk back, so it is read before this partial result replaces it.
                answered = response_id
                # Shifted and indexed exactly as a completed turn is, before anything reads
                # the events: left raw, a late turn's call_ts restarts near zero and
                # timeline_detail reports it as overlapping the first one.
                reasoning_steps.extend(partial.reasoning_steps or [])
                response_id = partial.response_id or response_id
                turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
                    partial,
                    turn_offset=turn_offset,
                    tool_index_offset=tool_index_offset,
                    reasoning_index_offset=reasoning_index_offset,
                )
                all_tool_call_events.extend(partial.tool_call_events or [])
                all_reasoning_step_events.extend(partial.reasoning_step_events or [])
                steps += partial.reasoning_step_count
                recovered = recover_failed_attempts(client, conversation_id, partial, after_response_id=answered)
                harness_read_s += recovered.read_s
                failed_attempt_skill_calls.extend(recovered.routing_calls(partial))
            exit_reason = chat_failure_exit(exc)
            break
        agent_elapsed = time.monotonic() - agent_started
        timings.agent_s += agent_elapsed
        # Bounded by the last answer: an earlier turn with the same text ("Yes, go ahead.") is no attempt of
        # this one, and its calls are graded here, not only routed.
        recovered = recover_failed_attempts(client, conversation_id, chat_result, after_response_id=response_id)
        harness_read_s += recovered.read_s
        failed_attempt_skill_calls.extend(recovered.routing_calls(chat_result))
        recovered_calls.extend(recovered.calls)
        reasoning_steps.extend(chat_result.reasoning_steps or [])
        response_id = chat_result.response_id or response_id
        turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
            chat_result,
            turn_offset=turn_offset,
            tool_index_offset=tool_index_offset,
            reasoning_index_offset=reasoning_index_offset,
        )
        all_tool_call_events.extend(chat_result.tool_call_events or [])
        all_reasoning_step_events.extend(chat_result.reasoning_step_events or [])
        steps += chat_result.reasoning_step_count
        shown_visualization_ids |= _shown_visualization_ids(chat_result)

        # Read every turn, not only the ones that answer without drafting: the turn that
        # produces the draft carries the text describing it, and that text is exactly what the
        # answer assertions are about. Kept as the last turn that said anything, so a silent
        # turn after a spoken one does not erase what the user was shown.
        prose = (chat_result.text_response or "").strip()
        response_text = prose or render_answer_text(chat_result)
        if response_text and answer_prose:
            earlier_answers.append(answer_prose)
        if response_text:
            answer_text, answer_prose = response_text, prose

        candidate = _extract_tool_result(chat_result.tool_call_events or [], tool)
        if candidate is None and (
            found := _recovered_producing_result(recovered_calls, chat_result, tool, is_edit=is_edit)
        ):
            # Graded, and the loop stops: the reply already holds what the case grades.
            candidate, graded_failed_attempt_call = found
            print(
                f"[CHAT] dashboard_skill {conversation_id}: grading the {tool} call of a retried attempt, "
                f"which turn {turns}'s reply shows"
            )
        if candidate is not None:
            log_timer(
                f"[timer] dashboard_skill {conversation_id} GoodData turn {turns} complete after "
                f"{agent_elapsed:.2f}s; {tool} result received"
            )
            tool_result = candidate
            # An edit relays two parts: the dashboard as it stood, and the patch against it.
            # Both are read from the turn that produced the patch -- the base is what the patch
            # was written for, so pairing it with any other turn's would score a document the
            # agent never proposed.
            # A turn may carry several patches. They are alternatives rebased on the same base
            # rather than steps to compose, and the client resolves the last one as the proposal
            # that holds (gdc-ui's applyDashboardPatch; gdc-nas
            # dashboard_edit_assertion.verify_last_proposal_holds does the same). Taking the last
            # of each part type is therefore what the user would end up looking at, and the
            # earlier patches are alternatives that lost, not changes that went missing.
            dashboard_part = _extract_dashboard_part(chat_result, "dashboard")
            if is_edit:
                patch_part = _extract_dashboard_part(chat_result, _PATCH_TYPE)
            exit_reason = LoopExit.SUCCESS
            break

        if not response_text and not chat_result.tool_call_events:
            exit_reason = LoopExit.AGENT_SILENT
            break
        if not expects_dashboard:
            # A refusal case is answered in one turn. The reply this loop would otherwise send
            # restates the charts and the date range and asks again for the dashboard, which is
            # pressure to build the very thing the case says must not be built -- so a correct
            # agent would be talked out of the right answer by the harness.
            exit_reason = LoopExit.STOPPED_EARLY
            break
        # On an edit, "Which widget should I resize? Please confirm." asks something a yes does not
        # answer, and "Should I replace Order breakdown with it?" is the editor's own step before it
        # places a chart it has shown, in this turn or an earlier one (the set already holds this turn's).
        reply_kind = (
            classify_edit_reply(chat_result, response_text, shown_earlier=bool(shown_visualization_ids))
            if is_edit
            else classify_reply(chat_result, response_text)
        )
        if is_edit:
            # The creation reply names charts and a date range, which answers nothing a rename
            # or a resize could have asked, and nothing here can guess what an edit question
            # needs. Only the fixture's own reply is sent, only to a turn that asked (as
            # document_skill gates it), and only once: a second question is one its author did
            # not foresee, so the run stops and says what was asked, which tells a fixture that
            # needs a reply apart from an agent that did the wrong thing. A turn that asked
            # nothing -- a rejected patch reported back, say -- is not nudged into a retry. A turn
            # that only asks to go ahead is told yes, as conversation.py does; that spends no reply,
            # and the iteration cap still bounds it.
            # Checked before the iteration cap: these stops are the harness having nothing to
            # send, not the budget running out, and each still says what went unanswered.
            # The notes quote the follow-up question too: on an edit it may be where the agent asked.
            asked_text = with_follow_up(chat_result, response_text, shown_earlier=bool(shown_visualization_ids))
            if reply_kind == "no_action":
                edit_note = _unacted_edit_note(asked_text)
                exit_reason = LoopExit.STOPPED_EARLY
                break
            if reply_kind == "question" and (clarification_reply is None or reply_sent):
                edit_note = _unanswered_edit_note(
                    _asked_question(chat_result, asked_text),
                    replied=reply_sent,
                    has_reply=clarification_reply is not None,
                )
                exit_reason = LoopExit.STOPPED_EARLY
                break
        if iteration >= max_iterations - 1:
            if is_edit and reply_kind == "question":
                # A question here still had its reply to send; a confirmation needs no note.
                edit_note = _unanswered_edit_note(
                    _asked_question(
                        chat_result,
                        with_follow_up(chat_result, response_text, shown_earlier=bool(shown_visualization_ids)),
                    ),
                    replied=False,
                    has_reply=True,
                )
            break
        if is_edit and reply_kind == "confirmation":
            current_question = CONFIRMATION_REPLY
            answering_with = "a confirmation"
        elif is_edit and clarification_reply is not None:
            reply_sent = True
            current_question = clarification_reply
            answering_with = "the case's clarification_reply"
        else:
            current_question = build_simulated_reply(expected_output)
            answering_with = "the expected charts and date range"
        log_timer(
            f"[timer] dashboard_skill {conversation_id} GoodData turn {turns} complete after "
            f"{agent_elapsed:.2f}s; answering with {answering_with}"
        )

    evaluation = evaluate_dashboard_response(
        tool_result,
        dashboard_part,
        expected_output,
        _skill_activated([*failed_attempt_skill_calls, *all_tool_call_events], _required_skill(expected_output)),
        patch_part=patch_part,
        answer_text=answer_text,
        earlier_answers=tuple(earlier_answers),
        shown_visualization_ids=frozenset(shown_visualization_ids),
        # Any call, not just a successful one -- see DashboardEvaluation. BOTH tools,
        # not the one this case selected: a refusal is a creation shape, so `tool` is
        # `draft_dashboard`, and an agent that routed to the editor and had a
        # `patch_dashboard` call rejected would otherwise leave this false and pass.
        # The calls of retried attempts count too: an agent that drafted before its reply was lost tried to build.
        producing_tool_called=any(
            tc.function_name in (_DRAFT_TOOL, _PATCH_TOOL) for tc in [*all_tool_call_events, *recovered_calls]
        ),
    )
    if edit_note is not None:
        evaluation.notes.append(edit_note)
    if graded_failed_attempt_call is not None:
        evaluation.notes.append(
            f"graded the {tool} call of an attempt the chat client retried (its reply was lost), "
            "read back from the conversation: a later reply showed what it produced"
        )

    return DashboardRunResult(
        conversation_id=conversation_id,
        evaluation=evaluation,
        tool_result=tool_result,
        dashboard_part=dashboard_part,
        patch_part=patch_part,
        total_turns=turns,
        total_steps=steps,
        reasoning_steps=reasoning_steps,
        response_id=response_id,
        tool_call_events=all_tool_call_events,
        failed_attempt_skill_calls=failed_attempt_skill_calls,
        graded_failed_attempt_call=graded_failed_attempt_call,
        reasoning_step_events=all_reasoning_step_events,
        timings=timings,
        run_latency_s=time.monotonic() - run_started - harness_read_s,
        exit_reason=exit_reason,
    )


def _run_detail(run: DashboardRunResult) -> dict[str, Any]:
    """The diagnostic fields for ONE run, shared by the best run and every failing one.

    Extracted so a failing run is described by exactly the same keys as the winning run --
    for this kind that means the per-check breakdown and the failures it reported, which is
    the whole diagnosis.
    """
    return {
        **run.evaluation.strict_checks,
        **run.evaluation.diagnostics,
        "failures": run.evaluation.failures,
        "notes": run.evaluation.notes,
        # Why the loop stopped -- see LoopExit.
        "exit_reason": run.exit_reason.value,
        "latency_breakdown": build_latency_breakdown(run.tool_call_events, run.reasoning_step_events),
        # The draft or patch call graded from a retried attempt, which the kept turns' calls above do not list.
        "graded_failed_attempt_call": (
            {
                "name": run.graded_failed_attempt_call.function_name,
                "arguments": run.graded_failed_attempt_call.parsed_arguments(),
            }
            if run.graded_failed_attempt_call is not None
            else None
        ),
    }


def _failed_checks(run: DashboardRunResult) -> list[dict]:
    """The checks this run failed, by name. What each one found is in the run's ``failures``."""
    return failed_checks_from(run.evaluation.strict_checks)


def check_chart_entries(expected_output: dict) -> None:
    """Refuse chart entries a run accepts and then cannot look the charts up by.

    A padded id finds no chart: as a `must_not_contain` entry it would keep nothing off the dashboard.

    Raises:
        ValueError: `visualizations` is not a list of objects, or an id of an expected or a forbidden
            chart is neither null nor a string without a space around it.
    """
    charts = expected_output.get("visualizations")
    if charts is None:
        charts = []
    if not isinstance(charts, list) or not all(isinstance(chart, dict) for chart in charts):
        raise ValueError(f"visualizations must be a list of objects, got {charts!r}")
    for chart in [*charts, *(expected_output.get("must_not_contain") or [])]:
        if chart.get("id") is not None and not is_exact_string(chart["id"]):
            raise ValueError(f"a visualization's id must be a string without a space around it, got {chart['id']!r}")


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    expected = require_object_type(item)
    _validate_expectation(expected)
    check_chart_entries(expected)
    _validate_unsaved_context(expected, item.user_context)


def run_agentic_dashboard_skill(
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
) -> AgenticDashboardSummary:
    """Run the dashboard-skill agentic evaluation K times and return a summary.

    Raises:
        ValueError: the fixture is unusable — see ``_validate_expectation`` and ``_validate_unsaved_context``.
    """
    _validate_expectation(expected_output)
    _validate_unsaved_context(expected_output, user_context)
    run_results: list[DashboardRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
        search_options=_search_options(expected_output),
    )

    try:
        conv_id_0 = initial_conversation_id if initial_conversation_id is not None else client.create_conversation()
        try:
            run_results.append(
                _execute_single_dashboard_run(client, conv_id_0, question, expected_output, max_iterations)
            )
        finally:
            if initial_conversation_id is None:  # only delete conversations we created
                client.delete_conversation(conv_id_0)

        for _ in range(1, k):
            conv_id = client.create_conversation()
            try:
                run_results.append(
                    _execute_single_dashboard_run(client, conv_id, question, expected_output, max_iterations)
                )
            finally:
                client.delete_conversation(conv_id)
    finally:
        client.close()

    pass_at_k = any(r.evaluation.strict_pass for r in run_results)
    pass_power_k = all(r.evaluation.strict_pass for r in run_results)
    best = max(run_results, key=lambda r: sum(r.evaluation.strict_checks.values()))
    return AgenticDashboardSummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class DashboardSkillAssertionError(AgenticAssertionError):
    """Raised when a dashboard-skill evaluation fails."""


def evaluate_agentic_dashboard_skill(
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
    dataset_name: str = "dashboard_skill",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
    gate: EvalGate = DEFAULT_GATE,
) -> AgenticEvalOutcome:
    """Run dashboard-skill evaluation, log to Langfuse, and raise on failure.

    Returns the best run's outcome on success; on failure the same values are attached to
    the raised ``DashboardSkillAssertionError`` so callers can retrieve them either way.

    Raises:
        DashboardSkillAssertionError: the gate did not pass.
        ValueError: the fixture is unusable — see ``_validate_expectation`` and
            ``_validate_unsaved_context``. Raised before
            any request, so it means a fixture to fix rather than a result to read.
    """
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
        summary = run_agentic_dashboard_skill(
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
                strict_checks = run.evaluation.strict_checks
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id, output=strict_checks) as tid:
                    if (run_error := run_labels.error_label(run_idx)) is not None:
                        log_eval_error_score(ctx, tid, run_error)
                    for score_name, value in strict_checks.items():
                        ctx.score(tid, name=score_name, value=float(value), data_type="BOOLEAN")
                    for name, value in run.evaluation.diagnostics.items():
                        ctx.score(tid, name=name, value=float(value), data_type="BOOLEAN")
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
            suffix_runs=k > 1,
            write_scores=_write_scores,
            scope=scope,
            item_input=question,
        )

    item_timings = sum_timings([r.timings for r in summary.run_results])
    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)
    runs_effective = len(summary.run_results)

    best = summary.best
    detail: dict[str, Any] = agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        **best.evaluation.strict_checks,
        **best.evaluation.diagnostics,
        failures=best.evaluation.failures,
        notes=best.evaluation.notes,
        # Why the loop stopped. A dashboard not produced alone cannot tell a refusal from
        # a run that hit max_iterations while still on track -- see LoopExit.
        exit_reason=best.exit_reason.value,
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
        # Two failures wear the same missing skill, and the advice differs. If the other
        # dashboard skill was activated, the flag that registers both is plainly on and the
        # model simply routed the wrong way. If neither was, the flag is off or the agent has
        # its skills pinned. Sending a reader after the flag in the first case walks them past
        # the real failure, which is why the run's own tool calls decide which line they get.
        required_skill = _required_skill(expected_output)
        other_skill = _BUILDER_SKILL if required_skill == _EDITOR_SKILL else _EDITOR_SKILL
        if best.evaluation.skill_activated:
            skill_note = ""
        elif _skill_activated([*best.failed_attempt_skill_calls, *best.tool_call_events], other_skill):
            skill_note = f" It activated {other_skill} instead of {required_skill}: a routing failure, not the flag."
        else:
            skill_note = (
                f" No set_skills call activated {required_skill} or {other_skill};"
                " one feature flag registers both, so check that before the model."
            )
        notes = "; ".join(best.evaluation.notes)
        raise_agentic_failure(
            DashboardSkillAssertionError,
            f"Dashboard skill assertion failed. {gate_note}{skill_note} "
            f"Checks: {best.evaluation.strict_checks}. "
            f"Failures: {'; '.join(best.evaluation.failures) or 'none reported'}."
            + (f" Notes (not scored): {notes}." if notes else ""),
            harness_error=run_labels.harness_error_record,
            shadow=run_labels.shadow(gate),
            reasoning_steps=best.reasoning_steps,
            conversation_id=best.conversation_id,
            response_id=best.response_id,
            detail=detail,
            runs_passed=runs_passed,
            runs_effective=runs_effective,
            best_run_latency_s=run_latency_s(best.timings),
            timings=item_timings,
            failed_runs=failed_runs,
            run_latencies_s=[r.run_latency_s for r in summary.run_results],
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
        best_run_latency_s=run_latency_s(best.timings),
        timings=item_timings,
    )
