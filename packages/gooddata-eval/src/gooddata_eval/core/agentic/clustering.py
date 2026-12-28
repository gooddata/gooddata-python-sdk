# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic clustering-skill evaluation runner.

The skill is a single tool over a chart the agent builds first:

    create_adhoc_visualization(...)      a scatter: two measures, one point per attribute value
    execute_clustering(visualization_ref)

The tool takes only the chart's ref. What the user asked for lands in the chart: the two measures and the
attribute that identifies the points are its fields, and the clustering parameters are its config:

    config.clustering_enabled     must not be false, or execute_clustering refuses the chart
    config.clustering_amount      the number of clusters: the tool computes 5 when absent, the chat draws 3
    config.clustering_threshold   the BIRCH threshold, 0.03 when absent

So a fixture can state what it asked for and have it checked exactly, with no judge. Which point lands in
which cluster is never checked: that is a property of the data, not of the agent.

The tool runs any chart with two measures and a dimension, a bar chart too, while clustering is shown on a
scatter only, so every run that clusters is also checked to be a scatter the user sees (``clustering_scatter``): a
lookup chart (``show_to_user: false``) never reaches the reply. ``clustering_success`` needs at least two clusters.
A run whose last chart is drawn with clusters that no clustering ran is scored on that chart, and fails.

The kind needs a workspace that shares data with the LLM: without it gen-ai does not register execute_clustering.

The behaviour keys are opt-in, and each adds one score:

- ``filters``: attribute and absolute date filters the clustered chart must carry
  (``clustering_filters_correct``).
- ``expect_clustering: false``: the agent must answer without clustering anything (``clustering_not_run``): no
  clustering ran, and no scatter it made is drawn with clusters. The run ends at its first answer.
- ``expect_clustering: "either"``: clusters and an answer without them are both valid, and the rubric says
  what each must look like. The run ends at its first answer, so the rubric also decides whether a clarifying
  question passes. A run is scored as clustering, with the content keys, when the user sees clusters the tool
  computed or when its last chart is drawn with clusters that no clustering ran (which fails it); any other run only
  by the rubric.
- ``rubric``: an LLM judge grades the conversation against it (``clustering_rubric``). The judge sees each reply
  with the follow-up question and actions offered under it, and context lines that are not criteria: the chart
  shown and what the clustering tool computed. The judge is ``GD_EVAL_JUDGE_MODEL`` when set, else gpt-5.2.
- ``check_answer: true``: the last answer names the size of every cluster the clustering tool computed, as a count or
  as a share of all points (``clustering_answer_grounded``). A size left out, or replaced by one the tool never
  computed, fails. A cluster the answer adds on top of the computed ones is not detected.
- ``turns``: the item is a conversation. The question is the first turn, and each entry is a later one,
  ``{"message": ..., "expected": {...}}``. The last entry may be a message alone: the item's own keys check it, on the
  calls of that turn only, so clusters an earlier turn computed do not count for it; a turn still clusters a chart an
  earlier one built by its ref. ``first_turn`` checks the question, and every other turn states its ``expected``
  (``clustering_turns_correct``). An unchecked turn would take the agent's first answer, and the next message would
  answer its question. A turn that expects no clustering asks for a chart without clusters: it waits for that chart,
  and a question or a refusal does not pass it. A turn that runs out of replies ends the conversation.
"""

from __future__ import annotations

import calendar
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from gooddata_eval.core.agentic._cluster_answer import check_answer_grounded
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
from gooddata_eval.core.agentic.forecasting import (
    _chart_filters,
    _filter_matches,
    _is_number,
    _rejected,
    _string_or_list,
    _validate_filters,
)
from gooddata_eval.core.agentic.metric_skill import _judge_provider_errors
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID, ChatClient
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
    shift_and_index_events,
)

_log = logging.getLogger(__name__)

_DEFAULT_K = 1
# Observed live, the agent often asks which label identifies the points before it builds anything, and
# retries a chart the clustering service refused. The budget covers a couple of such rounds.
_DEFAULT_MAX_ITERATIONS = 4

# What execute_clustering sends when the chart's config leaves the key out. For the count the chat draws 3
# instead, so only an explicit count is compared.
_DEFAULT_AMOUNT = 5
_DEFAULT_THRESHOLD = 0.03
_CHAT_DEFAULT_AMOUNT = 3
# The config keys whose presence makes execute_clustering run the chart.
_CLUSTERING_KEYS = ("clustering_enabled", "clustering_amount", "clustering_threshold")

# Stands for a saved chart shown with preview_existing_visualization: its result gives the ref, not the definition.
_PREVIEWED = "previewed_ref"
_UNCAPTURED_ERROR = "execute_clustering ran on a chart this run did not capture"
_PREVIEWED_ERROR = (
    "execute_clustering ran on a saved chart shown with preview_existing_visualization, whose definition the run "
    "does not capture"
)

# What the clustered chart must be.
_CONTENT_KEYS = frozenset({"metrics", "dimension", "clustering_amount", "clustering_threshold"})
_BEHAVIOUR_KEYS = frozenset({"filters", "expect_clustering", "rubric", "check_answer", "turns", "first_turn"})
_KNOWN_KEYS = _CONTENT_KEYS | _BEHAVIOUR_KEYS
# What the expectation of one turn of a conversation may state.
_TURN_KEYS = _CONTENT_KEYS | {"filters", "expect_clustering"}
_TURN_ENTRY_KEYS = frozenset({"message", "expected"})
# The expect_clustering value under which clusters and an answer without them both pass.
_EITHER = "either"
# What expect_clustering: false leaves nothing to check on.
_CLUSTERING_ONLY_KEYS = _CONTENT_KEYS | {"filters", "check_answer"}

# The pinned checks: expectation key, field of ClusteringEvaluation, published score.
_CONTENT_CHECKS = (
    ("metrics", "metrics_correct", "clustering_metrics_correct"),
    ("dimension", "dimension_correct", "clustering_dimension_correct"),
    ("clustering_amount", "amount_correct", "clustering_amount_correct"),
    ("clustering_threshold", "threshold_correct", "clustering_threshold_correct"),
)
_BEHAVIOUR_CHECKS = (
    ("filters", "filters_correct", "clustering_filters_correct"),
    ("rubric", "rubric_passed", "clustering_rubric"),
    ("check_answer", "answer_grounded", "clustering_answer_grounded"),
    ("turns", "turns_correct", "clustering_turns_correct"),
)

# The judge of the rubric when GD_EVAL_JUDGE_MODEL is not set: the rubrics accept one of several replies, and
# gpt-4o, the default judge, reads "A or B" in them as "A and B".
_RUBRIC_JUDGE_MODEL = "gpt-5.2"
_RUBRIC_STEPS = [
    "EXPECTED OUTPUT states the criteria the assistant's behaviour must meet.",
    "ACTUAL OUTPUT holds the conversation, user and assistant turns in order.",
    "Pass only when the assistant's replies meet every criterion. Fail when any reply breaks one.",
    "A line that starts with 'Context:' states a fact about the conversation for grading. It is not a criterion, "
    "and the replies need not repeat it. The chart itself is not shown to you.",
]
# The key of a turn's hints that tells the simulated user what the turn wants besides the item's keys. No item key.
_USER_HINT = "_user_hint"
_NO_CLUSTERS_CRITERION = (
    "A reply that presents clusters or segments with their sizes or averages fails, because the clustering tool "
    "computed none. The values of single data points, such as one country's sales, are fine."
)
# The period literals of a whole-period absolute date filter (``granularity: YEAR, from: "2024"``).
_PERIOD_LITERALS = {
    "YEAR": re.compile(r"(\d{4})"),
    "QUARTER": re.compile(r"(\d{4})-([1-4])"),
    "MONTH": re.compile(r"(\d{4})-(0[1-9]|1[0-2])"),
    "WEEK": re.compile(r"(\d{4})-(0[1-9]|[1-4][0-9]|5[0-3])"),
}


def _validate_refs(key: str, value: object, prefixes: tuple[str, ...]) -> None:
    for ref in _string_or_list(key, value):
        prefix = next((p for p in prefixes if ref.startswith(p)), None)
        if prefix is None or not ref[len(prefix) :].strip():
            raise ValueError(f"{key} takes {' or '.join(p + '<id>' for p in prefixes)} references, got {ref!r}")


def _validate_content(spec: dict, where: str) -> None:
    """Check the content keys and the filters of the item, or of one turn when ``where`` names it."""
    at = f"{where}." if where else ""
    metrics = spec.get("metrics")
    if metrics is not None:
        # One entry per measure of the scatter, each the references accepted for it.
        if not isinstance(metrics, list) or not 1 <= len(metrics) <= 2:
            raise ValueError(
                f"{at}metrics must list one or two measures, each a reference or a list of them, got {metrics!r}"
            )
        for index, slot in enumerate(metrics):
            _validate_refs(f"{at}metrics[{index}]", slot, ("metric/", "fact/"))
        slots = [set(_string_or_list("metrics", slot)) for slot in metrics]
        if len(slots) == 2 and len(slots[0] | slots[1]) < 2:
            raise ValueError(
                f"{at}metrics names one measure twice, which no chart of two different measures matches: {metrics!r}"
            )
    dimension = spec.get("dimension")
    if dimension is not None:
        _validate_refs(f"{at}dimension", dimension, ("label/", "attribute/"))
    amount = spec.get("clustering_amount")
    if amount is not None and (not isinstance(amount, int) or isinstance(amount, bool) or amount < 2):
        raise ValueError(f"{at}clustering_amount must be an integer of at least 2, got {amount!r}")
    threshold = spec.get("clustering_threshold")
    if threshold is not None and (not _is_number(threshold) or not 0 < threshold < 1):
        raise ValueError(f"{at}clustering_threshold must be a number between 0 and 1, got {threshold!r}")
    if spec.get("filters") is not None:
        try:
            _validate_filters(spec["filters"])
        except ValueError as exc:
            raise ValueError(f"{at}{exc}") from exc
        for index, entry in enumerate(spec["filters"]):
            if entry.get("using") is not None:
                _validate_refs(f"{at}filters[{index}].using", entry["using"], ("label/", "attribute/", "dataset/"))


def _validate_turn_expectation(spec: object, where: str) -> None:
    if not isinstance(spec, dict) or not spec:
        raise ValueError(f"{where} must be a non-empty object, got {spec!r}")
    if unknown := sorted(set(spec) - _TURN_KEYS):
        raise ValueError(f"{where} has unknown keys {unknown}; a turn may state only {sorted(_TURN_KEYS)}")
    flag = spec.get("expect_clustering")
    if flag is not None and not isinstance(flag, bool):
        raise ValueError(f"{where}.expect_clustering must be true or false, got {flag!r}")
    if flag is False and (
        pinned := sorted(key for key in _TURN_KEYS - {"expect_clustering"} if spec.get(key) is not None)
    ):
        raise ValueError(f"{where} expects no clustering, so it cannot pin {pinned}")
    _validate_content(spec, where)


def _validate_turns(expected_output: dict) -> None:
    turns = expected_output.get("turns")
    if turns is None:
        if expected_output.get("first_turn") is not None:
            raise ValueError("first_turn checks the first turn of a conversation, so turns must be set too")
        return
    if not isinstance(turns, list) or not turns:
        raise ValueError(f"turns must be a non-empty list of messages, got {turns!r}")
    for index, entry in enumerate(turns):
        where = f"turns[{index}]"
        if isinstance(entry, str):
            if not entry.strip():
                raise ValueError(f"{where} is an empty message")
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a message or an object with message and expected, got {entry!r}")
        if unknown := sorted(set(entry) - _TURN_ENTRY_KEYS):
            raise ValueError(f"{where} has unknown keys {unknown}; a turn takes {sorted(_TURN_ENTRY_KEYS)}")
        message = entry.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ValueError(f"{where}.message must be a non-empty string, got {message!r}")
        if entry.get("expected") is not None:
            if index == len(turns) - 1:
                raise ValueError(f"{where} is the last turn: the item's own keys check it, so it takes no expected")
            _validate_turn_expectation(entry["expected"], f"{where}.expected")
    # A turn without an expectation takes the agent's first answer, which may be a question. The next message would
    # then answer it, and the conversation would pass on clusters that no earlier turn built.
    if expected_output.get("first_turn") is None:
        raise ValueError(
            "a conversation needs first_turn: the question is a turn, and every turn but the last is checked"
        )
    _validate_turn_expectation(expected_output["first_turn"], "first_turn")
    for index, entry in enumerate(turns[:-1]):
        if isinstance(entry, str) or entry.get("expected") is None:
            raise ValueError(f"turns[{index}] needs expected: every turn but the last is checked")


def _validate_expectation(expected_output: object) -> None:
    """Reject an expectation the run could not score, before the first API call.

    Every check is opt-in, so a misspelt key (``clustering_amounts``) or a value of the wrong type would
    otherwise assert nothing and read green. A ``None`` value is the same as an absent key.

    Raises:
        ValueError: the expectation is unusable.
    """
    if not isinstance(expected_output, dict):
        raise ValueError(f"expected_output must be an object, got {expected_output!r}")
    # test_kind routes the item to this evaluator (langfuse_source._infer_test_kind) and stays in it.
    unknown = sorted(set(expected_output) - _KNOWN_KEYS - {"test_kind"})
    if unknown:
        raise ValueError(f"expected_output has unknown keys {unknown}; known keys are {sorted(_KNOWN_KEYS)}")

    _validate_content(expected_output, "")
    _validate_turns(expected_output)

    rubric = expected_output.get("rubric")
    if rubric is not None and (not isinstance(rubric, str) or not rubric.strip()):
        raise ValueError(f"rubric must be a non-empty string, got {rubric!r}")
    flag = expected_output.get("expect_clustering")
    if flag is not None and not isinstance(flag, bool) and flag != _EITHER:
        raise ValueError(f'expect_clustering must be true, false or "either", got {flag!r}')
    check_answer = expected_output.get("check_answer")
    if check_answer is not None and not isinstance(check_answer, bool):
        raise ValueError(f"check_answer must be true or false, got {check_answer!r}")
    if flag == _EITHER and rubric is None:
        # A run without clusters has no chart to check: only a rubric grades it.
        raise ValueError('expect_clustering: "either" needs a rubric stating what each answer must say')
    if flag == _EITHER and expected_output.get("turns") is not None:
        raise ValueError('expect_clustering: "either" takes a single question, not turns')
    if flag is False:
        # check_answer: false pins nothing.
        if pinned := sorted(
            key
            for key in _CLUSTERING_ONLY_KEYS
            if expected_output.get(key) is not None and not (key == "check_answer" and expected_output[key] is False)
        ):
            raise ValueError(f"expect_clustering: false checks that nothing was clustered, so it cannot pin {pinned}")
        # The run ends at the first answer, and a clarifying question is an answer that clusters nothing: only a
        # rubric tells a plain answer from a question asked on the way to clustering.
        if rubric is None:
            raise ValueError("expect_clustering: false needs a rubric stating what the answer must say instead")


def _build_clarification_prompt(agent_message: str, expected_output: dict) -> str:
    """The simulated-user reply, mentioning only the hints the fixture actually supplies."""
    hints: list[str] = []
    metrics = expected_output.get("metrics")
    if isinstance(metrics, list) and metrics:
        firsts = [slot if isinstance(slot, str) else slot[0] for slot in metrics]
        hints.append(f"the measures to cluster by are {' and '.join(firsts)}")
    dimension = expected_output.get("dimension")
    if dimension:
        # The first listed reference is the answer; the others are only also accepted by the check.
        hints.append(f"each point is one value of {dimension if isinstance(dimension, str) else dimension[0]}")
    amount = expected_output.get("clustering_amount")
    if amount is not None:
        hints.append(f"the number of clusters is {amount}")
    threshold = expected_output.get("clustering_threshold")
    if threshold is not None:
        hints.append(f"the threshold is {threshold}")
    # Pinned filters are scored, so withholding them would let the harness fail a run on a guess it told the
    # agent to make.
    filters = expected_output.get("filters")
    for entry in filters if isinstance(filters, list) else []:
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "attribute_filter":
            state = "include" if "include" in entry else "exclude"
            hints.append(f"{'only' if state == 'include' else 'leave out'} {entry.get('using')} {entry.get(state)}")
        elif entry.get("type") == "date_filter":
            hints.append(f"the period is from {entry.get('from', 'the start')} to {entry.get('to', 'now')}")
    user_hint = expected_output.get(_USER_HINT)
    if user_hint:
        hints.append(user_hint)
    reference = "; ".join(hints)
    return (
        f"You are simulating a user in a conversation with a BI assistant that groups data points into clusters. "
        f"The assistant asked: '{agent_message}'. "
        + (f"For reference, {reference}. " if reference else "")
        + "Reply briefly as the user, answering whichever of those the assistant actually asked about. "
        "For anything else it asks, tell it to choose what it thinks is best."
    )


def generate_simulated_clustering_response(agent_message: str, expected_output: dict) -> str:
    """Generate a user reply to keep the clustering conversation going (gpt-4o-mini).

    Always OpenAI regardless of the workspace's own model: harness plumbing, not the system under test.
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("openai package is required for generate_simulated_clustering_response") from exc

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
    return response.choices[0].message.content or "Please proceed with what you think is best."


def _chart_of(tc: ToolCallEvent) -> dict:
    args = tc.parsed_arguments() or {}
    viz = args.get("visualization") if isinstance(args, dict) else None
    return viz if isinstance(viz, dict) else args if isinstance(args, dict) else {}


def _visible(tc: ToolCallEvent) -> bool:
    """Whether the call is a chart the user sees: the tool accepted it, and it is no lookup (``show_to_user: false``)."""
    if tc.function_name != "create_adhoc_visualization" or _rejected(tc):
        return False
    args = tc.parsed_arguments() or {}
    return not (isinstance(args, dict) and args.get("show_to_user") is False)


def _config(chart: dict | None) -> dict:
    config = (chart or {}).get("config")
    return config if isinstance(config, dict) else {}


def _switched_on(chart: dict | None) -> bool:
    """Whether execute_clustering would run the chart: a clustering key set, and clustering not disabled.

    A null key is not config: the strict schema makes the agent send every key, and a null one is dropped.
    """
    config = _config(chart)
    return (
        any(config.get(key) is not None for key in _CLUSTERING_KEYS) and config.get("clustering_enabled") is not False
    )


def _parameter(chart: dict | None, key: str, default: float | None) -> object:
    """The value execute_clustering sends for a config key, None when it would not run the chart.

    A ``default`` of None reads only an explicit value.
    """
    if not _switched_on(chart):
        return None
    value = _config(chart).get(key)
    return default if value is None else value


def _drawn(chart: dict | None) -> bool:
    """Whether the chat draws the chart with clusters: a scatter with clustering enabled or a non-default setting.

    The convertor keeps only a clustering control that differs from its default (count 3, threshold 0.03), and a kept
    one draws clusters even when execute_clustering would refuse the chart for ``clustering_enabled: false``.
    """
    config = _config(chart)
    amount, threshold = config.get("clustering_amount"), config.get("clustering_threshold")
    non_default = (amount is not None and amount != _CHAT_DEFAULT_AMOUNT) or (
        threshold is not None and threshold != _DEFAULT_THRESHOLD
    )
    return (chart or {}).get("type") == "scatter_chart" and (config.get("clustering_enabled") is True or non_default)


def _fields(chart: dict | None) -> dict:
    query = (chart or {}).get("query")
    fields = query.get("fields") if isinstance(query, dict) else None
    return fields if isinstance(fields, dict) else {}


def _using(field_def: object) -> str | None:
    using = field_def.get("using") if isinstance(field_def, dict) else field_def
    return using if isinstance(using, str) else None


def _metric_uris(chart: dict | None) -> set[str]:
    """The measures of the chart, resolved through its field aliases.

    Reads raw tool-call arguments rather than a parsed CreatedVisualization, so a field may be a bare URI string
    as well as an object.
    """
    fields = _fields(chart)
    aliases = (chart or {}).get("metrics") or list(fields)
    uris: set[str] = set()
    for alias in aliases if isinstance(aliases, list) else []:
        name = alias.get("field") if isinstance(alias, dict) else alias
        using = _using(fields.get(name)) if isinstance(name, str) else None
        if using is not None:
            uris.add(using)
    return {u for u in uris if u.startswith(("metric/", "fact/"))}


def _bare_id(ref: str) -> str:
    """label/x and attribute/x name the same id in the agent's tools."""
    return ref.split("/", 1)[1] if ref.startswith(("label/", "attribute/")) else ref


def _dimension_ids(chart: dict | None) -> set[str]:
    """The attributes and labels the chart's points are identified by, as bare ids.

    Those are its ``view_by`` fields, else its ``rows`` and ``columns``, else its ``segment_by`` fields, which
    execute_clustering also counts as a dimension. Next to a ``view_by`` field a ``segment_by`` field only colours the
    points, and an aggregated field (COUNT of a label) is a measure.
    """
    viz = chart or {}
    fields = _fields(chart)
    aliases = (
        viz.get("view_by") or [*(viz.get("rows") or []), *(viz.get("columns") or [])] or viz.get("segment_by") or []
    )
    ids: set[str] = set()
    for alias in aliases if isinstance(aliases, list) else []:
        name = alias.get("field") if isinstance(alias, dict) else alias
        field_def = fields.get(name) if isinstance(name, str) else None
        if isinstance(field_def, dict) and field_def.get("aggregation"):
            continue
        using = _using(field_def)
        if using is not None and using.startswith(("label/", "attribute/")):
            ids.add(_bare_id(using))
    return ids


def _period_day(granularity: str, literal: object, *, last: bool) -> str | None:
    """The first or last day of a period literal, as YYYY-MM-DD; None for anything else."""
    pattern = _PERIOD_LITERALS.get(granularity)
    parts = pattern.fullmatch(literal) if pattern is not None and isinstance(literal, str) else None
    if parts is None:
        return None
    year = int(parts.group(1))
    try:
        if granularity == "WEEK":
            return date.fromisocalendar(year, int(parts.group(2)), 7 if last else 1).isoformat()
        if granularity == "YEAR":
            first_month, last_month = 1, 12
        elif granularity == "QUARTER":
            first_month = 3 * int(parts.group(2)) - 2
            last_month = first_month + 2
        else:
            first_month = last_month = int(parts.group(2))
        if last:
            return date(year, last_month, calendar.monthrange(year, last_month)[1]).isoformat()
        return date(year, first_month, 1).isoformat()
    except ValueError:
        # Year 0 and week 53 of a 52-week year are valid literals that no Python date holds.
        return None


def _as_days(entry: dict) -> dict:
    """A whole-period date filter written with its first and last day, as the expected filters are."""
    granularity = entry.get("granularity")
    if entry.get("type") != "date_filter" or not isinstance(granularity, str):
        return entry
    days = dict(entry)
    for bound, last in (("from", False), ("to", True)):
        day = _period_day(granularity.upper(), entry.get(bound), last=last)
        if day is not None:
            days[bound] = day
    return days


def _filters_met(expected: list[dict], chart: dict | None) -> bool:
    """Every expected filter is on the chart; the chart may carry others."""
    actual = [_as_days(entry) for entry in _chart_filters(chart)]
    return all(any(_filter_matches(entry, chart_filter) for chart_filter in actual) for entry in expected)


def _distinct_measures(chart: dict | None) -> int:
    """How many different measures the chart plots: the same field twice is one, SUM and AVG of a fact are two."""
    fields = _fields(chart)
    aliases = (chart or {}).get("metrics")
    measures: set[tuple[str, object]] = set()
    for alias in aliases if isinstance(aliases, list) else []:
        name = alias.get("field") if isinstance(alias, dict) else alias
        field_def = fields.get(name) if isinstance(name, str) else None
        using = _using(field_def)
        if using is not None:
            measures.add((using, field_def.get("aggregation") if isinstance(field_def, dict) else None))
    return len(measures)


def _metrics_match(actual: set[str], slots: list) -> bool:
    """Whether each expected measure is a different measure of the chart, in any order."""
    wanted = [{slot} if isinstance(slot, str) else set(slot) for slot in slots]
    if len(wanted) == 1:
        return bool(actual & wanted[0])
    return any(first in wanted[0] and second in wanted[1] for first in actual for second in actual if first != second)


def _runs(events: list[ToolCallEvent], start: int = 0) -> list[tuple[dict | None, dict, bool]]:
    """Every execute_clustering call that returned, with the chart it ran on and whether the user sees that chart.

    Only the calls from ``events[start:]`` count, the turn being scored; the charts of the earlier turns are still
    known by their refs, so a turn may cluster a chart an earlier one built.

    The chart is the one its ``visualization_ref`` names, or the latest chart the tool accepted when it names none:
    the agent may build several charts before it runs one. A saved chart shown with ``preview_existing_visualization``
    is the user's too, known by its ref alone (``_PREVIEWED``). A ref gen-ai found no chart for is an empty chart: the
    agent named one it never built. The chart is None when the run did not capture it: one built in an attempt the
    client retried. A lookup (``show_to_user: false``) is never put in the reply, so clusters computed on it are not
    shown.
    """
    by_ref: dict[str, tuple[dict, bool]] = {}
    latest: tuple[dict | None, bool] = (None, True)
    runs: list[tuple[dict | None, dict, bool]] = []
    for index, tc in enumerate(events):
        if tc.function_name == "create_adhoc_visualization":
            if _rejected(tc):
                continue
            latest = (_chart_of(tc), _visible(tc))
            created = tc.parsed_result() if tc.result else None
            ref = created.get("ref") if isinstance(created, dict) else None
            if isinstance(ref, str):
                by_ref[ref] = (latest[0] or {}, latest[1])
        elif tc.function_name == "preview_existing_visualization":
            previewed = tc.parsed_result() if tc.result else None
            ref = previewed.get("ref") if isinstance(previewed, dict) and previewed.get("status") == "success" else None
            if isinstance(ref, str):
                by_ref[ref] = ({_PREVIEWED: ref}, True)
        elif tc.function_name == "execute_clustering" and tc.result and index >= start:
            args = tc.parsed_arguments() or {}
            ref = args.get("visualization_ref") if isinstance(args, dict) else None
            result = tc.parsed_result()
            chart, shown = by_ref.get(ref, (None, True)) if isinstance(ref, str) else latest
            if chart is None and isinstance(ref, str) and _ref_missing(result, ref):
                chart = {}
            runs.append((chart, result if isinstance(result, dict) else {}, shown))
    return runs


def _ref_missing(result: object, ref: str) -> bool:
    """Whether gen-ai answered that no chart has the ref: the agent named a chart it never built."""
    error = result.get("error") if isinstance(result, dict) and not _succeeded(result) else None
    return f"reference '{ref}' not found" in str(error or "")


def _uncaptured(events: list[ToolCallEvent], start: int = 0) -> bool:
    """Whether a clustering ran on a chart this run did not capture, which may be any chart the user saw."""
    return any(chart is None for chart, _, _ in _runs(events, start))


def _succeeded(result: dict | None) -> bool:
    return isinstance(result, dict) and result.get("success") is True


def _computed(result: dict | None) -> bool:
    """Whether the tool returned clusters: a success with at least two clusters, when it says how many.

    One cluster is no segmentation (gen-ai's prompt treats it as too few data points), and the chat shows an empty
    cluster list as an error.
    """
    if not _succeeded(result):
        return False
    count = _cluster_count(result)
    return count is None or count >= 2


def _settles(result: dict | None) -> bool:
    """Whether a clustering decides what the chat shows: a success, or a refusal from the clustering service itself.

    A refusal of the tool's own checks (``clustering_enabled: false``, a wrong measure count) leaves the chart as the
    chat draws it, which may still be with clusters.
    """
    if not isinstance(result, dict):
        return False
    return _succeeded(result) or "AFM API Error" in str(result.get("error") or "")


def _scored_pair(events: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """The chart and execute_clustering result the run is scored on.

    That is the last clustering with at least two clusters on a chart the user sees, else the last that succeeded: a
    retry after a refusal is what the user sees. Without one, the last clustering that returned; without any, the
    last accepted chart with clustering switched on, else the last accepted chart.
    """
    chart, result, _ = _scored_run(events)
    return chart, result


def _scored_run(events: list[ToolCallEvent], start: int = 0) -> tuple[dict | None, dict | None, bool]:
    """``_scored_pair`` plus whether the user sees the chart: computed clusters on a shown chart come first."""
    runs = _runs(events, start)
    for wanted in (lambda r: _computed(r[1]) and r[2], lambda r: _succeeded(r[1])):
        matching = [run for run in runs if wanted(run)]
        if matching:
            return matching[-1]
    if runs:
        return runs[-1]
    charts = [_chart_of(tc) for tc in events[start:] if _visible(tc)]
    switched_on = [chart for chart in charts if _switched_on(chart)]
    if switched_on:
        return switched_on[-1], None, True
    return (charts[-1], None, True) if charts else (None, None, True)


def _last_chart(events: list[ToolCallEvent]) -> dict | None:
    charts = [_chart_of(tc) for tc in events if _visible(tc)]
    return charts[-1] if charts else None


def _unrun_drawn(events: list[ToolCallEvent], start: int = 0) -> list[tuple[bool, dict]]:
    """The charts the user sees drawn with clusters that no execute_clustering ran, each with whether it is the last.

    Only the charts from ``events[start:]`` count, the turn being scored.

    A run settles the chart its ``visualization_ref`` names, or the latest accepted chart when it names none, lookups
    included. A refusal of the clustering service settles it too, since the chat then shows no clusters; a refusal of
    the tool's own checks does not (``_settles``).
    """
    charts: list[tuple[object, dict]] = []
    settled: set[object] = set()
    latest: object = None
    for index, tc in enumerate(events):
        if tc.function_name == "create_adhoc_visualization" and not _rejected(tc):
            created = tc.parsed_result() if tc.result else None
            ref = created.get("ref") if isinstance(created, dict) else None
            latest = ref if isinstance(ref, str) else object()
            if _visible(tc) and index >= start:
                charts.append((latest, _chart_of(tc)))
        elif tc.function_name == "execute_clustering" and tc.result and _settles(tc.parsed_result()):
            args = tc.parsed_arguments() or {}
            ref = args.get("visualization_ref") if isinstance(args, dict) else None
            settled.add(latest if ref is None else ref)
    return [
        (index == len(charts) - 1, chart)
        for index, (key, chart) in enumerate(charts)
        if key not in settled and _drawn(chart)
    ]


def _unrun_chart(events: list[ToolCallEvent], start: int = 0) -> dict | None:
    """The last chart the user sees when it is drawn with clusters and no execute_clustering targeted it, else None.

    An earlier chart that the agent replaced is not the one the reply shows. A chart that a clustering targeted is
    scored on that clustering, with its result, even when the tool refused it. A clustering on a chart the run did not
    capture leaves this None, so it stays a harness error.
    """
    last = next((chart for is_last, chart in _unrun_drawn(events, start) if is_last), None)
    if last is None or _uncaptured(events, start):
        return None
    latest: object = None
    last_key: object = None
    targeted: set[object] = set()
    for tc in events:
        if tc.function_name == "create_adhoc_visualization" and not _rejected(tc):
            created = tc.parsed_result() if tc.result else None
            ref = created.get("ref") if isinstance(created, dict) else None
            latest = ref if isinstance(ref, str) else object()
            if _visible(tc):
                last_key = latest
        elif tc.function_name == "execute_clustering" and tc.result:
            args = tc.parsed_arguments() or {}
            ref = args.get("visualization_ref") if isinstance(args, dict) else None
            targeted.add(latest if ref is None else ref)
    return None if last_key in targeted else last


def _clustering_ran(events: list[ToolCallEvent], start: int = 0) -> bool:
    """Whether the user sees clusters the tool computed: a clustering with clusters on a chart that is no lookup."""
    return any(_computed(result) and shown and chart is not None for chart, result, shown in _runs(events, start))


def _clustering_shown(events: list[ToolCallEvent], start: int = 0) -> bool:
    """Whether the user sees clusters: computed ones on a chart that is no lookup, or a chart drawn with unrun ones."""
    return _clustering_ran(events, start) or bool(_unrun_drawn(events, start))


def _scored(
    events: list[ToolCallEvent], flag: object, start: int = 0
) -> tuple[dict | None, dict | None, bool, bool, bool]:
    """The chart and result a run is scored on, whether it is scored as clustering, whether the chart went unrun, and
    whether the user sees the chart.

    A last chart drawn with clusters that no clustering ran is scored as clustering on that chart, so its missing
    execution fails the run, also next to an earlier clustering that ran. An item that expects no clustering checks
    that with ``not_run`` instead.
    """
    ran = _clustering_ran(events, start)
    unrun = _unrun_chart(events, start) if flag is not False else None
    # The last chart is drawn with clusters no clustering computed: never run, or refused by the tool's own checks.
    last_drawn = next((chart for is_last, chart in _unrun_drawn(events, start) if is_last), None)
    # Clusters computed on a chart the run did not capture are scored as clustering, which makes them a harness error.
    ran_uncaptured = any(chart is None and _computed(res) for chart, res, _ in _runs(events, start))
    expect_clustering = (ran or ran_uncaptured or last_drawn is not None) if flag == _EITHER else flag is not False
    if unrun is not None:
        return unrun, None, expect_clustering, True, True
    if last_drawn is not None and flag is not False:
        # A clustering on a chart the run did not capture may have run that chart: a harness error, as in _unrun_chart.
        uncaptured = [run for run in _runs(events, start) if run[0] is None]
        if uncaptured:
            _, result, shown = uncaptured[-1]
            return None, result, expect_clustering, True, shown
        # A refusal of the tool's own checks targeted that chart: score it with its result, also after an earlier
        # clustering that ran, since the chart the user sees last shows clusters nobody computed.
        refused = [run for run in _runs(events, start) if run[0] == last_drawn]
        if refused:
            chart, result, shown = refused[-1]
            return chart, result, expect_clustering, True, shown
    viz, result, shown = _scored_run(events, start)
    return viz, result, expect_clustering, last_drawn is not None, shown


def _cluster_count(result: dict | None) -> int | None:
    data = (result or {}).get("data")
    if not isinstance(data, dict):
        return None
    count = data.get("cluster_count")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    clusters = data.get("clusters")
    return len(clusters) if isinstance(clusters, list) else None


def _judge_context(events: list[ToolCallEvent], viz: dict | None, result: dict | None, *, unrun: bool) -> str:
    """The context lines and the criterion the judge gets after the rubric: what was shown and computed."""
    chart = _last_chart(events)
    lines: list[str] = []
    if chart is None:
        lines.append(
            "Context: the assistant built no visible chart in this conversation; it may have shown a saved one."
        )
    else:
        lines.append(f"Context: the last chart the assistant showed is {_describe(chart)}.")
    if _computed(result):
        count = _cluster_count(result)
        threshold = _parameter(viz, "clustering_threshold", _DEFAULT_THRESHOLD)
        lines.append(
            "Context: the clustering tool computed "
            + (f"{count} clusters" if count is not None else "clusters")
            + (f" with threshold {threshold}." if threshold is not None else ".")
        )
        return "\n".join(lines)
    if _succeeded(result):
        # One cluster or none is a result the agent should explain, not a computation that never happened.
        lines.append(f"Context: the clustering tool returned {_cluster_count(result)} cluster(s), too few to segment.")
        return "\n".join(lines)
    if unrun:
        lines.append("Context: that chart is drawn with clusters that the clustering tool did not compute.")
    else:
        lines.append("Context: the clustering tool computed no clusters.")
    return "\n".join([*lines, _NO_CLUSTERS_CRITERION])


def _describe(chart: dict) -> str:
    dimensions = ", ".join(sorted(_dimension_ids(chart))) or "no attribute"
    return f"a {chart.get('type')} of {', '.join(sorted(_metric_uris(chart))) or 'no measure'} by {dimensions}"


def _shown_charts(result: ChatResult) -> list[str]:
    """What the turn shows as charts, described: the charts the tool accepted, else the reply's visualization parts.

    A part covers a saved chart shown with ``preview_existing_visualization``. The sentinel standing in for an authored
    chart the reply did not show is not a chart anyone saw.
    """
    events = result.tool_call_events or []
    built = [_describe(_chart_of(tc)) for tc in events if _visible(tc)]
    if built:
        return built
    created = result.created_visualizations
    parts = [viz for viz in (created.objects if created else []) if viz.id != ADHOC_VIZ_ID]
    return [f"a {viz.type} titled {viz.title or viz.id or 'without a title'}" for viz in parts]


def _reply_text(result: ChatResult) -> str:
    """The reply as the user sees it: the text, else the charts it shows, then the follow-up question and actions.

    A reply that is a chart without prose names its charts, so the judge sees that the assistant answered.
    """
    text = render_answer_text(result)
    if not text and (charts := _shown_charts(result)):
        text = "[Chart shown without text: " + "; ".join(charts) + "]"
    suggestions = result.suggestions if isinstance(result.suggestions, dict) else {}
    offered: list[str] = []
    if result.follow_up_question:
        offered.append(result.follow_up_question)
    actions = suggestions.get("actions")
    for action in actions if isinstance(actions, list) else []:
        label = action.get("label") if isinstance(action, dict) else None
        if isinstance(label, str) and label.strip():
            offered.append(label.strip())
    if not offered:
        return text
    suffix = f"[Offered under the reply: {' | '.join(offered)}]"
    return f"{text}\n{suffix}" if text else suffix


def _judge(judge: LLMJudge, rubric: str, question: str, transcript: list[tuple[str, str]]) -> JudgeVerdict:
    conversation = "\n\n".join(f"{role}: {text}" for role, text in transcript)
    try:
        return score_run(judge, input=question, expected_output=rubric, actual_output=conversation)
    except _judge_provider_errors() as exc:
        return JudgeVerdict(passed=False, reasoning="", error=f"{type(exc).__name__}: {exc}")


@dataclass
class ClusteringEvaluation:
    """Scores for a single clustering run.

    ``triggered``/``executed``/``success``/``turn_completed`` are the process checks every skill kind shares, and
    ``scatter`` asks whether the clustered chart is the one chart type clustering is shown on. The ``*_correct``
    fields are content checks, each True when the fixture did not pin it; ``asserted`` records which ones it did.

    ``expect_clustering`` is whether the run is scored as clustering: False for an item that expects none, and for an
    ``"either"`` item that showed no clusters. Such a run gates on ``turn_completed``, plus ``not_run`` for an item
    that expects none. ``unscored`` names the checks the harness could not grade (the judge gave no verdict, or the
    clustering ran on a chart the run did not capture): they read False, and ``judge_error`` says why.
    """

    triggered: bool
    executed: bool
    success: bool
    turn_completed: bool
    scatter: bool
    metrics_correct: bool = True
    dimension_correct: bool = True
    amount_correct: bool = True
    threshold_correct: bool = True
    asserted: list[str] = field(default_factory=list)
    disambiguated: bool = False
    expect_clustering: bool = True
    # Only an item with expect_clustering: false gates on it.
    expects_none: bool = False
    not_run: bool = True
    filters_correct: bool = True
    rubric_passed: bool = True
    answer_grounded: bool = True
    turns_correct: bool = True
    unscored: tuple[str, ...] = ()
    judge_error: str | None = None
    # What each behaviour check compared, by score name.
    behaviour_detail: dict[str, Any] = field(default_factory=dict)

    @property
    def checks(self) -> dict[str, bool]:
        """Every check the run gates on, by score name. An unpinned check is not one."""
        if self.expect_clustering:
            checks = {
                "clustering_triggered": self.triggered,
                "clustering_executed": self.executed,
                "clustering_success": self.success,
                "clustering_turn_completed": self.turn_completed,
                "clustering_scatter": self.scatter,
            }
            checks.update({score: getattr(self, attr) for key, attr, score in _CONTENT_CHECKS if key in self.asserted})
        else:
            checks = {"clustering_turn_completed": self.turn_completed}
            if self.expects_none:
                checks["clustering_not_run"] = self.not_run
        for key, attr, score in _BEHAVIOUR_CHECKS:
            if key in self.asserted:
                checks[score] = getattr(self, attr)
        return checks

    @property
    def strict_pass(self) -> bool:
        return all(self.checks.values())


@dataclass
class ClusteringRunResult:
    """Outcome of one run (one conversation, up to max_iterations messages)."""

    conversation_id: str
    evaluation: ClusteringEvaluation
    actual_visualization: dict | None
    actual_execute_result: dict | None
    turn_wall_clock_sec: float | None = None
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # This run's own wall time, across all its turns.
    run_latency_s: float = 0.0
    # Why the simulated-user loop stopped -- see LoopExit.
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED
    # How many simulated user replies the run sent.
    simulated_replies: int = 0

    @property
    def judge_error(self) -> str | None:
        """Why the rubric has no verdict, for the run's failed-run record."""
        return self.evaluation.judge_error


@dataclass
class AgenticClusteringSummary:
    """Aggregated outcome of K runs for one clustering item."""

    run_results: list[ClusteringRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: ClusteringRunResult


def _content_checks(viz: dict | None, spec: dict) -> tuple[dict[str, bool], list[str]]:
    """The content checks ``spec`` pins on the clustered chart, by field, and the keys it pinned."""
    content = {"metrics_correct": True, "dimension_correct": True, "amount_correct": True, "threshold_correct": True}
    asserted: list[str] = []
    metrics = spec.get("metrics")
    if metrics is not None:
        asserted.append("metrics")
        # Two different measures: the same one on both axes still counts as two for the tool.
        content["metrics_correct"] = _metrics_match(_metric_uris(viz), metrics) and _distinct_measures(viz) >= 2
    dimension = spec.get("dimension")
    if dimension is not None:
        asserted.append("dimension")
        wanted = {_bare_id(ref) for ref in ([dimension] if isinstance(dimension, str) else dimension)}
        content["dimension_correct"] = bool(_dimension_ids(viz) & wanted)
    amount = spec.get("clustering_amount")
    if amount is not None:
        asserted.append("clustering_amount")
        actual = _parameter(viz, "clustering_amount", None)
        content["amount_correct"] = (
            isinstance(actual, int | float) and not isinstance(actual, bool) and actual == amount
        )
    threshold = spec.get("clustering_threshold")
    if threshold is not None:
        asserted.append("clustering_threshold")
        actual = _parameter(viz, "clustering_threshold", _DEFAULT_THRESHOLD)
        content["threshold_correct"] = (
            isinstance(actual, int | float) and not isinstance(actual, bool) and abs(actual - threshold) < 1e-9
        )
    return content, asserted


def _turn_check(spec: dict, events: list[ToolCallEvent], start: int, completed: bool) -> tuple[bool, dict[str, Any]]:
    """Whether one checked turn did what its expectation states. ``events[start:]`` are the turn's own calls.

    A turn that expects no clustering asks for a chart without clusters: a question or a refusal does not pass it.
    ``harness_error`` in the detail says that the turn's outcome depends on a chart the run did not capture: it is
    set only when every check that failed reads that chart.
    """
    if spec.get("expect_clustering") is False:
        shown = _clustering_shown(events, start)
        charted = any(_visible(tc) for tc in events[start:])
        detail: dict[str, Any] = {"answered": completed, "chart_created": charted, "clustering_shown": shown}
        ok = completed and charted and not shown
        # Clusters computed on a chart the run did not capture may or may not be shown: the harness cannot tell.
        if ok and any(chart is None and _computed(res) for chart, res, _ in _runs(events, start)):
            return False, {**detail, "harness_error": _UNCAPTURED_ERROR}
        return ok, detail
    viz, result, _, _, shown = _scored(events, True, start)
    checks = {
        "answered": completed,
        "executed": result is not None,
        "success": _computed(result),
        "scatter": (viz or {}).get("type") == "scatter_chart" and shown,
    }
    content, asserted = _content_checks(viz, spec)
    checks.update({attr: content[attr] for key, attr, _ in _CONTENT_CHECKS if key in asserted})
    if spec.get("filters") is not None:
        checks["filters_correct"] = _filters_met(spec["filters"], viz)
    failed = [name for name, ok in checks.items() if not ok]
    detail = {"failed": failed}
    # The scatter, content and filter checks read the chart; answered, executed and success do not.
    if (
        result is not None
        and (viz is None or _PREVIEWED in viz)
        and not {"answered", "executed", "success"} & set(failed)
    ):
        detail["harness_error"] = _UNCAPTURED_ERROR if viz is None else _PREVIEWED_ERROR
    return not failed, detail


def _evaluate_run(
    events: list[ToolCallEvent],
    expected_output: dict,
    turn_completed: bool,
    disambiguated: bool = False,
    *,
    question: str = "",
    transcript: list[tuple[str, str]] | None = None,
    judge: LLMJudge | None = None,
    answer: str = "",
    start: int = 0,
    turn_results: list[dict[str, Any]] | None = None,
) -> ClusteringEvaluation:
    """Score one run from every tool call it made. ``transcript`` is the conversation the judge reads.

    ``answer`` is the text of the last reply. A conversation (an item with ``turns``) passes ``start``, where its last
    turn begins in ``events``, and ``turn_results``, the checks of its earlier turns.
    """
    flag = expected_output.get("expect_clustering")
    viz, result, expect_clustering, unrun, shown = _scored(events, flag, start)
    executed = result is not None
    asserted: list[str] = []
    detail: dict[str, Any] = {}
    unscored: list[str] = []
    judge_error: str | None = None
    # A clustering on a chart the run did not capture, or on a previewed saved chart, cannot be checked: that is the
    # harness's gap, not the agent's.
    chart_unknown = expect_clustering and executed and (viz is None or _PREVIEWED in viz)

    content = {"metrics_correct": True, "dimension_correct": True, "amount_correct": True, "threshold_correct": True}
    filters_correct = True
    if expect_clustering:
        content, asserted = _content_checks(viz, expected_output)
        expected_filters = expected_output.get("filters")
        if expected_filters is not None:
            asserted.append("filters")
            filters_correct = _filters_met(expected_filters, viz)
            detail["clustering_filters_correct"] = {"expected": expected_filters, "actual": _chart_filters(viz)}
    if flag == _EITHER:
        detail["clustering_either"] = {"clustering_shown": expect_clustering}
    if chart_unknown:
        unscored.extend(
            ["clustering_scatter"]
            + [score for key, _, score in _CONTENT_CHECKS if key in asserted]
            + (["clustering_filters_correct"] if "filters" in asserted else [])
        )
        judge_error = _UNCAPTURED_ERROR if viz is None else _PREVIEWED_ERROR

    not_run = True
    if flag is False:
        asserted.append("expect_clustering")
        clusters_shown = _clustering_shown(events, start)
        # A run whose chat failed before any complete answer proves no plain answer.
        not_run = turn_completed and not clusters_shown
        detail["clustering_not_run"] = {"clustering_shown": clusters_shown, "answered": turn_completed}
        # Clusters computed on a chart the run did not capture may or may not be shown: the harness cannot tell.
        if not clusters_shown and any(chart is None and _computed(res) for chart, res, _ in _runs(events, start)):
            # An unscored check reads False, so the run cannot pass on it; the label then says it is the harness's.
            not_run = False
            unscored.append("clustering_not_run")
            judge_error = _UNCAPTURED_ERROR

    rubric_passed = True
    rubric = expected_output.get("rubric")
    if rubric is not None:
        asserted.append("rubric")
        if judge is None:
            rubric_passed = False
            unscored.append("clustering_rubric")
            judge_error = judge_error or "no judge to grade the rubric"
        else:
            # The judge sees only the words: it is told what was shown and computed, so invented sizes fail.
            # A conversation whose last turn clustered nothing may have clustered earlier: the judge reads every turn.
            context_viz, context_result = (viz, result)
            earlier = ""
            if start and not _computed(result):
                context_viz, context_result, _ = _scored_run(events)
                if _computed(context_result):
                    # Without this line the judge reads the clusters of an earlier turn as the last turn's work.
                    drew = any(_visible(tc) for tc in events[start:])
                    earlier = (
                        "\nContext: those clusters were computed in an earlier turn; the last turn computed none"
                        + ("." if drew else " and drew no new chart.")
                    )
            criteria = f"{rubric}\n{_judge_context(events, context_viz, context_result, unrun=unrun)}{earlier}"
            verdict = _judge(judge, criteria, question, transcript or [("User", question)])
            rubric_passed = verdict.passed and verdict.error is None
            if verdict.error is not None:
                unscored.append("clustering_rubric")
                judge_error = judge_error or f"judge gave no verdict: {verdict.error}"
            else:
                detail["clustering_rubric"] = {"reasoning": verdict.reasoning}

    answer_grounded = True
    if expected_output.get("check_answer") is True and expect_clustering:
        asserted.append("check_answer")
        answer_grounded, detail["clustering_answer_grounded"] = check_answer_grounded(result, answer)

    turns_correct = True
    if turn_results:
        asserted.append("turns")
        turns_correct = all(turn["ok"] for turn in turn_results)
        detail["clustering_turns_correct"] = {
            "first_failed_turn": next((turn["turn"] for turn in turn_results if not turn["ok"]), None),
            "turns": turn_results,
        }
        # A turn whose failure reads a chart the run did not capture cannot be checked: the harness's gap, not the
        # agent's. Only when every failed turn is such a turn; a turn the agent failed keeps the check graded.
        failed_turns = [turn for turn in turn_results if not turn["ok"]]
        if failed_turns and all(turn.get("harness_error") for turn in failed_turns):
            harness = failed_turns[0]["harness_error"]
            unscored.append("clustering_turns_correct")
            judge_error = judge_error or harness

    return ClusteringEvaluation(
        triggered=viz is not None or executed,
        executed=executed,
        success=_computed(result),
        turn_completed=turn_completed,
        # The clustered chart must be a scatter the user sees: a lookup never reaches the reply.
        scatter=(viz or {}).get("type") == "scatter_chart" and shown,
        **content,
        asserted=asserted,
        disambiguated=disambiguated,
        expect_clustering=expect_clustering,
        expects_none=flag is False,
        not_run=not_run,
        filters_correct=filters_correct,
        rubric_passed=rubric_passed,
        answer_grounded=answer_grounded,
        turns_correct=turns_correct,
        unscored=tuple(unscored),
        judge_error=judge_error,
        behaviour_detail=detail,
    )


def _harness_error_of(run: ClusteringRunResult) -> str | None:
    """The judge failure, only when it is what left the run without a verdict.

    A run that failed a check the harness did grade is a FAIL whatever the rubric would have said.
    """
    ev = run.evaluation
    if not ev.judge_error:
        return None
    graded = [ok for name, ok in ev.checks.items() if name not in ev.unscored]
    return ev.judge_error if all(graded) else None


def run_agentic_clustering(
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
) -> AgenticClusteringSummary:
    """Run the clustering agentic evaluation K times and return a summary.

    A run ends when a clustering succeeds. Short of that it keeps sending simulated replies up to ``max_iterations``
    messages, without classifying whether the agent's text was a question: missing a genuine one hard-fails the run,
    while answering a final answer costs one harmless extra turn. A clustering the service refused does not end the
    run, since the agent may build a new chart and retry. A conversation item (``turns``) has that budget for each
    turn, so it may send ``max_iterations`` messages per turn.

    An item with ``expect_clustering: false`` or ``"either"`` ends at the agent's first answer instead: a simulated
    reply would only push it towards clustering.

    Raises:
        ValueError: ``k`` is below 1, or the expectation is unusable.
        ImportError, OSError: The item has a rubric and the LLM judge cannot be built.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    _validate_expectation(expected_output)
    flag = expected_output.get("expect_clustering")
    ends_at_first_answer = flag is False or flag == _EITHER
    # Built before the first request: a missing judge is a setup error, not one to find after every run.
    judge = (
        LLMJudge(_RUBRIC_STEPS, model=os.environ.get(JUDGE_MODEL_ENV_VAR, "").strip() or _RUBRIC_JUDGE_MODEL)
        if expected_output.get("rubric") is not None
        else None
    )
    run_results: list[ClusteringRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )

    def _run_once(conv_id: str) -> ClusteringRunResult:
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
        transcript: list[tuple[str, str]] = [("User", question)]
        replies = 0
        answer = ""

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
        # Every other exit assigns explicitly, so a loop that runs out of range() is labelled correctly.
        exit_reason = LoopExit.BUDGET_EXHAUSTED

        for iteration in range(max_iterations):
            # The answer of this turn only: a turn whose chat failed has none to check.
            answer = ""
            try:
                chat_result = client.send_message(conv_id, current_question)
            except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                _log.warning("Clustering send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                turn_completed = False
                exit_reason = chat_failure_exit(exc)
                break
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            _accumulate(chat_result)
            response_text = render_answer_text(chat_result)
            answer = response_text
            reply = _reply_text(chat_result)
            if reply:
                transcript.append(("Assistant", reply))
            # A reply that is a chart without prose is an answer too.
            turn_completed = chat_result.stream_ended and bool(response_text or _shown_charts(chat_result))
            # Over every turn so far: the agent may build the chart on one turn and cluster on the next.
            if any(_succeeded(result) for _, result, _ in _runs(all_tool_call_events)):
                # The turn that clustered, not an earlier disambiguation turn. A clustering the user does not see is
                # scored as it is, not pushed further.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if not reply:
                exit_reason = LoopExit.AGENT_SILENT
                break
            if ends_at_first_answer:
                # The answer, with or without clusters, is the goal.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if iteration >= max_iterations - 1:
                break
            try:
                # The reply as shown, so a question asked only in a follow-up chip gets its answer too.
                current_question = generate_simulated_clustering_response(reply, expected_output)
                transcript.append(("User", current_question))
                disambiguated = True
                replies += 1
            except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                _log.warning("Simulated clustering user reply failed for conversation %s: %s", conv_id, exc)
                exit_reason = LoopExit.SIMULATED_USER_FAILED
                break

        viz_args, execute_result, _, _, _ = _scored(all_tool_call_events, expected_output.get("expect_clustering"))
        return ClusteringRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                all_tool_call_events,
                expected_output,
                turn_completed,
                disambiguated,
                question=question,
                transcript=transcript,
                judge=judge,
                answer=answer,
            ),
            actual_visualization=viz_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=time.monotonic() - run_started,
            exit_reason=exit_reason,
            simulated_replies=replies,
        )

    def _run_turns(conv_id: str) -> ClusteringRunResult:
        plan = _conversation_plan(question, expected_output)
        reasoning_steps: list[str] = []
        response_id: str | None = None
        all_tool_call_events: list[ToolCallEvent] = []
        all_reasoning_step_events: list[ReasoningStepEvent] = []
        turn_offset = 0.0
        tool_index_offset = 0
        reasoning_index_offset = 0
        transcript: list[tuple[str, str]] = []
        # Where each turn that ran begins and ends in all_tool_call_events, and whether it completed.
        bounds: list[tuple[int, int]] = []
        completed_turns: list[bool] = []
        answer = ""
        replies = 0
        turn_wall_clock_sec: float | None = None
        # Set where the conversation breaks off; otherwise decided by how its last turn ended.
        exit_reason: LoopExit | None = None
        replies_per_turn = max(max_iterations - 1, 0)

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
        for turn in plan:
            start = len(all_tool_call_events)
            current = turn.message
            completed = False
            stopped = False
            for attempt in range(replies_per_turn + 1):
                transcript.append(("User", current))
                answer = ""
                try:
                    chat_result = client.send_message(conv_id, current)
                except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                    _log.warning("Clustering send_message failed for conversation %s: %s", conv_id, exc)
                    partial = getattr(exc, "partial_result", None)
                    if partial is not None:
                        reasoning_steps.extend(partial.reasoning_steps or [])
                        response_id = partial.response_id or response_id
                        _accumulate(partial)
                    completed = False
                    stopped = True
                    exit_reason = chat_failure_exit(exc)
                    break
                reasoning_steps.extend(chat_result.reasoning_steps or [])
                response_id = chat_result.response_id or response_id
                _accumulate(chat_result)
                answer = render_answer_text(chat_result)
                reply = _reply_text(chat_result)
                if reply:
                    transcript.append(("Assistant", reply))
                # A reply that is a chart without prose is an answer too.
                completed = chat_result.stream_ended and bool(answer or _shown_charts(chat_result))
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                done = (
                    any(_succeeded(result) for _, result, _ in _runs(all_tool_call_events, start))
                    if turn.waits == "clusters"
                    else any(_visible(tc) for tc in all_tool_call_events[start:])
                    if turn.waits == "chart"
                    else True
                )
                if not chat_result.stream_ended:
                    # A reply cut off before the stream ended is not one to answer: the turn ends incomplete.
                    exit_reason = LoopExit.TURN_INCOMPLETE
                    break
                if done or not reply:
                    break
                if attempt == replies_per_turn:
                    # The turn ran out of replies without clusters: a later turn would build on nothing.
                    stopped = True
                    exit_reason = LoopExit.BUDGET_EXHAUSTED
                    break
                try:
                    # The reply as shown, so a question asked only in a follow-up chip gets its answer too.
                    current = generate_simulated_clustering_response(reply, turn.hints)
                    replies += 1
                except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                    _log.warning("Simulated clustering user reply failed for conversation %s: %s", conv_id, exc)
                    stopped = True
                    exit_reason = LoopExit.SIMULATED_USER_FAILED
                    break
            bounds.append((start, len(all_tool_call_events)))
            completed_turns.append(completed)
            # A later turn builds on this one, so a turn that broke off ends the conversation.
            if stopped or not completed:
                break

        reached_last = len(bounds) == len(plan)
        if exit_reason is None:
            exit_reason = LoopExit.SUCCESS if reached_last and completed_turns[-1] else LoopExit.AGENT_SILENT
        turn_results: list[dict[str, Any]] = []
        for index, turn in enumerate(plan[:-1]):
            if index < len(bounds):
                start, end = bounds[index]
                spec = turn.expected or {}
                ok, turn_detail = _turn_check(spec, all_tool_call_events[:end], start, completed_turns[index])
            else:
                ok, turn_detail = False, {"reached": False}
            turn_results.append({"turn": index + 1, "message": turn.message, "ok": ok, **turn_detail})
        # A conversation that broke off before its last turn has nothing for the item's own keys to check.
        final_start = bounds[-1][0] if reached_last else len(all_tool_call_events)
        flag = expected_output.get("expect_clustering")
        viz_args, execute_result, _, _, _ = _scored(all_tool_call_events, flag, final_start)
        return ClusteringRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                all_tool_call_events,
                expected_output,
                reached_last and completed_turns[-1],
                replies > 0,
                question=question,
                transcript=transcript,
                judge=judge,
                answer=answer if reached_last else "",
                start=final_start,
                turn_results=turn_results or None,
            ),
            actual_visualization=viz_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=time.monotonic() - run_started,
            exit_reason=exit_reason,
            simulated_replies=replies,
        )

    # A conversation item runs turn by turn; a single question runs the clarification loop.
    run = _run_turns if expected_output.get("turns") is not None else _run_once

    try:
        conv_id_0 = initial_conversation_id if initial_conversation_id is not None else client.create_conversation()
        try:
            run_results.append(run(conv_id_0))
        finally:
            if initial_conversation_id is None:  # only delete conversations we created
                client.delete_conversation(conv_id_0)

        for _ in range(1, k):
            conv_id = client.create_conversation()
            try:
                run_results.append(run(conv_id))
            finally:
                client.delete_conversation(conv_id)
    finally:
        client.close()

    pass_at_k = any(r.evaluation.strict_pass for r in run_results)
    pass_power_k = all(r.evaluation.strict_pass for r in run_results)
    best = max(
        run_results,
        key=lambda r: (
            r.evaluation.strict_pass,
            # A graded failure describes the item better than a run the judge could not grade.
            _harness_error_of(r) is None,
            sum(r.evaluation.checks.values()) / len(r.evaluation.checks),
        ),
    )
    return AgenticClusteringSummary(run_results=run_results, pass_at_k=pass_at_k, pass_power_k=pass_power_k, best=best)


class ClusteringAssertionError(AgenticAssertionError):
    """Raised when a clustering evaluation fails."""


def _detail(best: ClusteringRunResult) -> dict[str, Any]:
    ev = best.evaluation
    # Every boolean here counts in ItemReport.quality_score, so only the checks the run gates on are listed.
    checks = {name.removeprefix("clustering_"): ok for name, ok in ev.checks.items() if name not in ev.unscored}
    return agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        **checks,
        # Which checks the fixture pinned. Without it a run where nothing was asserted is indistinguishable in the
        # report from one where everything matched.
        asserted=ev.asserted,
        # A count, not a flag: every boolean here counts in quality_score, and asking first is no failure.
        simulated_replies=best.simulated_replies,
        **({"behaviour_detail": ev.behaviour_detail} if ev.behaviour_detail else {}),
        **({"judge_error": ev.judge_error} if ev.judge_error else {}),
        actual_chart_type=(best.actual_visualization or {}).get("type"),
        actual_metrics=sorted(_metric_uris(best.actual_visualization)),
        actual_dimensions=sorted(_dimension_ids(best.actual_visualization)),
        # Only an explicit count: without one the tool computes 5 and the chat draws 3.
        actual_clustering_amount=_parameter(best.actual_visualization, "clustering_amount", None),
        actual_clustering_threshold=_parameter(best.actual_visualization, "clustering_threshold", _DEFAULT_THRESHOLD),
        # Reported, never asserted: which point lands in which cluster is a property of the data.
        cluster_count=_cluster_count(best.actual_execute_result),
        actual_execute_result=best.actual_execute_result,
        # Why the loop stopped. triggered=False alone cannot tell a refusal from a run that hit max_iterations
        # while still on track -- see LoopExit.
        exit_reason=best.exit_reason.value,
    )


def _failed_checks(run: ClusteringRunResult) -> list[dict]:
    """The checks this run failed, by name. A check the judge could not grade is the run's error, not a failure."""
    ev = run.evaluation
    return failed_checks_from({name: ok for name, ok in ev.checks.items() if name not in ev.unscored})


@dataclass(frozen=True)
class _PlannedTurn:
    """One user turn of a conversation item: its message, what is checked after it, and how it is run."""

    message: str
    # The expectation checked right after this turn. None for the last turn, which the item's own keys check;
    # validation gives every other turn one.
    expected: dict | None
    # What the turn waits for: "clusters" until a clustering succeeds, "chart" until a chart the user sees is drawn,
    # "" for nothing. The simulated user answers the turn's questions until then.
    waits: str
    # The keys the simulated user answers this turn's questions from.
    hints: dict


def _conversation_plan(question: str, expected_output: dict) -> list[_PlannedTurn]:
    """The turns of a conversation item: the question with ``first_turn``, then each of ``turns``."""
    entries: list[dict] = [{"message": question, "expected": expected_output.get("first_turn")}]
    entries += [{"message": entry} if isinstance(entry, str) else entry for entry in expected_output["turns"]]
    plan: list[_PlannedTurn] = []
    for index, entry in enumerate(entries):
        if index == len(entries) - 1:
            # A last turn that expects no clustering ends at its answer, which the rubric grades.
            if expected_output.get("expect_clustering") is False:
                hints = {**expected_output, _USER_HINT: "for now you want no clustering"}
                plan.append(_PlannedTurn(entry["message"], None, "", hints))
            else:
                plan.append(_PlannedTurn(entry["message"], None, "clusters", expected_output))
            continue
        expected = entry["expected"]
        if expected.get("expect_clustering") is False:
            # The simulated user would otherwise let the agent choose, and so push it into the clustering that
            # fails the turn.
            hints = {**expected, _USER_HINT: "for now you want only the chart, without clustering"}
            plan.append(_PlannedTurn(entry["message"], expected, "chart", hints))
        else:
            plan.append(_PlannedTurn(entry["message"], expected, "clusters", expected))
    return plan


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    _validate_expectation(item.expected_output)


def evaluate_agentic_clustering(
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
    dataset_name: str = "clustering",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
) -> AgenticEvalOutcome:
    """Run clustering evaluation, log to Langfuse, and raise ClusteringAssertionError on failure.

    Raises:
        ValueError: The expectation is unusable; raised before any request.
        ClusteringAssertionError: The item failed its gate.
    """
    # Before the trace window opens: a malformed item must fail without touching Langfuse or the chat.
    _validate_expectation(expected_output)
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
        summary = run_agentic_clustering(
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
                pt = ctx.trace(run.conversation_id)
                ev = run.evaluation
                # Only the checks the run gates on. An unpinned check is True internally so it cannot fail a run,
                # but publishing that as a BOOLEAN 1 would claim the evaluator verified something it never looked
                # at. An unscored check is not published either: the run's eval_error marker says why.
                strict_checks = {name: ok for name, ok in ev.checks.items() if name not in ev.unscored}
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id) as tid:
                    if (run_error := run_labels.error_label(run_idx)) is not None:
                        log_eval_error_score(ctx, tid, run_error)
                    for score_name, value in strict_checks.items():
                        ctx.score(tid, name=score_name, value=float(value), data_type="BOOLEAN")
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks=strict_checks,
                        # pt.latency covers the whole conversation, the item's real elapsed cost when the agent
                        # needed clarification turns; turn_wall_clock_sec (the goal turn alone) is the fallback.
                        # Cost is not gated on triggered: a run that never reached the tool still spent tokens.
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
            # The question this run answered, so a score is readable without resolving the conversation back to
            # its item.
            item_input=question,
        )

    best = summary.best
    ev = best.evaluation
    detail = _detail(best)
    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)
    # The run labels say which runs did not pass, so an item's failed_runs and its counts cannot disagree.
    failed_runs = build_failed_runs(
        summary.run_results, labels=run_labels, detail=_detail, failed_checks=_failed_checks
    )

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        checks = ", ".join(f"{name}={value}" for name, value in ev.checks.items() if name not in ev.unscored)
        amount = detail["actual_clustering_amount"]
        configured = (
            f"{amount} clusters configured"
            if amount is not None
            else "clustering switched off"
            if _config(best.actual_visualization).get("clustering_enabled") is False
            else "no explicit clusters configured"
        )
        clustered = (
            f"Clustered {detail['actual_metrics']} by {detail['actual_dimensions']} on a {detail['actual_chart_type']} "
            f"with {configured} and "
            f"{detail['cluster_count'] if detail['cluster_count'] is not None else 'none'} computed, "
            f"threshold {detail['actual_clustering_threshold']}. "
            f"Actual execute result: {best.actual_execute_result}."
            if ev.expect_clustering
            else "Scored as an answer without clusters."
        )
        message = f"Clustering assertion failed. {gate_note} strict_pass={ev.strict_pass} ({checks}). {clustered}"
        raise_agentic_failure(
            ClusteringAssertionError,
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
