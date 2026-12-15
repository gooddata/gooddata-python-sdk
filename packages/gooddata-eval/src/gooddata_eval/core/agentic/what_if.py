# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic what-if-analysis skill evaluation runner.

The skill builds a scenario spec and executes it:

    create_what_if_scenario(visualization_ref, scenarios[], include_baseline)
    execute_what_if_scenario(scenario_ref)  ->  one result per scenario, plus the baseline

Each scenario carries adjustments of the form ``{metric_id, metric_type, scenario_maql}``,
where ``scenario_maql`` is the adjusted expression -- a 10% uplift on a revenue metric
defined as ``SELECT SUM({fact/price} * {fact/quantity})`` becomes
``SELECT SUM({fact/price} * 1.10 * {fact/quantity})``.

That makes this the most checkable of the analysis skills: the adjustment is MAQL, and
MAQL already has a comparator here (``evaluators._maql.normalize_maql``, used by
metric_skill), so "did it apply the right adjustment" is answerable without a judge.

The numbers are read only as ratios: an item's ``expected_effect`` states how far each
scenario moves a measure against the baseline (computed beforehand with the same override),
so any override that reaches the same values passes, however its MAQL is written. The
execution must return data for every scenario, and the answer must carry the what-if part of
the scenario that ran.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import httpx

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
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient, ChatError
from gooddata_eval.core.config import ReasoningEffort
from gooddata_eval.core.evaluators._maql import normalize_maql
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    LoopExit,
    ReasoningStepEvent,
    ToolCallEvent,
    shift_and_index_events,
)

_log = logging.getLogger(__name__)

_DEFAULT_K = 1
# The agent asks which measure to adjust before building anything (observed live: "I need
# to confirm which 'Spend' calculation you want to adjust"), so the budget covers a couple
# of disambiguation rounds plus slack.
_DEFAULT_MAX_ITERATIONS = 4

_KNOWN_KEYS = frozenset(
    {"metric_id", "change", "period", "scenario_maql", "scenarios", "include_baseline", "expected_effect"}
)
_EFFECT_KEYS = frozenset({"metric", "ratio"})
# Tolerance of an expected ratio, as a share of the change it states (ratio - 1), with a floor
# for an unchanged row. A downstream effect can be small: Net Sales moves 0.43 % between a 10 %
# and a 20 % discount increase, so a tolerance on the ratio itself would accept either. The
# ratios are computed with the same override the tool sends; the slack absorbs rounding only.
_EFFECT_CHANGE_TOLERANCE = 0.01
_EFFECT_FLOOR = 1e-5


def _is_id(value: object) -> bool:
    return isinstance(value, str) and bool(value) and not any(c.isspace() or c == "/" for c in value)


def _is_ratio(value: object) -> bool:
    # Zero and negative ratios are real outcomes: a row removed, a profit that turns into a loss.
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _effect_alternatives(entry: object) -> list[dict]:
    """One expected scenario as its list of alternatives; a single object is one alternative."""
    return [entry] if isinstance(entry, dict) else list(entry) if isinstance(entry, list) else []


def _validate_expectation(expected_output: object) -> None:
    """Reject an expectation the run could not score, before the first API call.

    Every content check is opt-in, so a misspelt key (``scenario_mql``) or a value of the wrong
    type would otherwise assert nothing and read green. A ``None`` value is the same as an
    absent key, except ``metric_id``, which every item states.

    Raises:
        ValueError: the expectation is unusable.
    """
    if not isinstance(expected_output, dict):
        raise ValueError(f"expected_output must be an object, got {expected_output!r}")
    # test_kind routes the item to this evaluator (langfuse_source._infer_test_kind) and stays in it.
    if unknown := sorted(set(expected_output) - _KNOWN_KEYS - {"test_kind"}):
        raise ValueError(f"expected_output has unknown keys {unknown}; known keys are {sorted(_KNOWN_KEYS)}")

    metric = expected_output.get("metric_id")
    if not (_is_id(metric) or (isinstance(metric, list) and metric and all(_is_id(m) for m in metric))):
        raise ValueError(
            f"metric_id must be a metric or fact id (no type prefix) or a non-empty list of them, got {metric!r}"
        )
    for hint in ("change", "period"):
        value = expected_output.get(hint)
        if value is not None and not (isinstance(value, str) and value.strip()):
            raise ValueError(f"{hint} must be a non-empty string, got {value!r}")
    maql = expected_output.get("scenario_maql")
    if maql is not None and not (
        (isinstance(maql, str) and maql.strip())
        or (isinstance(maql, list) and maql and all(isinstance(m, str) and m.strip() for m in maql))
    ):
        raise ValueError(f"scenario_maql must be a non-empty string or a non-empty list of them, got {maql!r}")
    count = expected_output.get("scenarios")
    if count is not None and not (isinstance(count, int) and not isinstance(count, bool) and count > 0):
        raise ValueError(f"scenarios must be a positive integer, got {count!r}")
    baseline = expected_output.get("include_baseline")
    if baseline is not None and not isinstance(baseline, bool):
        raise ValueError(f"include_baseline must be true or false, got {baseline!r}")

    effect = expected_output.get("expected_effect")
    if effect is None:
        return
    if not isinstance(effect, list) or not effect:
        raise ValueError(f"expected_effect must be a non-empty list, one entry per scenario, got {effect!r}")
    if baseline is False:
        raise ValueError("expected_effect divides each scenario by the baseline, so include_baseline cannot be false")
    if count is not None and count != len(effect):
        raise ValueError(f"expected_effect has {len(effect)} entries but scenarios is {count}")
    for index, entry in enumerate(effect):
        alternatives = _effect_alternatives(entry)
        if not alternatives:
            raise ValueError(f"expected_effect[{index}] must be an object or a non-empty list of them, got {entry!r}")
        for alt in alternatives:
            where = f"expected_effect[{index}]"
            if not isinstance(alt, dict) or set(alt) != _EFFECT_KEYS:
                raise ValueError(f"{where} alternatives take exactly {sorted(_EFFECT_KEYS)}, got {alt!r}")
            if not _is_id(alt["metric"]):
                raise ValueError(f"{where}.metric must be a metric or fact id (no type prefix), got {alt['metric']!r}")
            ratio = alt["ratio"]
            by_row = (
                isinstance(ratio, dict) and ratio and all(isinstance(k, str) and _is_ratio(v) for k, v in ratio.items())
            )
            if not (_is_ratio(ratio) or by_row):
                raise ValueError(f"{where}.ratio must be a number or an object of row label to number, got {ratio!r}")


def _build_clarification_prompt(agent_message: str, expected_output: dict) -> str:
    """The simulated-user reply, mentioning only the hints the fixture actually supplies."""
    hints: list[str] = []
    metric = expected_output.get("metric_id")
    if isinstance(metric, list):
        hints.append("the measure to adjust is " + " or ".join(f"'{m}'" for m in metric))
    elif metric:
        hints.append(f"the measure to adjust is '{metric}'")
    change = expected_output.get("change")
    if change:
        hints.append(f"the adjustment is {change}")
    period = expected_output.get("period")
    if period:
        hints.append(f"the time period is {period}")
    reference = "; ".join(hints)
    return (
        f"You are simulating a user in a conversation with a BI assistant that runs what-if "
        f"scenario analysis. The assistant asked: '{agent_message}'. "
        + (f"For reference, {reference}. " if reference else "")
        + "Reply briefly as the user, answering whichever of those the assistant actually asked about."
    )


def generate_simulated_what_if_response(agent_message: str, expected_output: dict) -> str:
    """Generate a user reply to keep the what-if conversation going (gpt-4o-mini).

    Always OpenAI regardless of the workspace's own model: harness plumbing, not the system
    under test.
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("openai package is required for generate_simulated_what_if_response") from exc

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
    return response.choices[0].message.content or "Please proceed with the most complete option."


def _extract_what_if_calls(tool_call_events: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """Return (create_args, execute_result): the spec the last execution ran, and its result.

    The execution names its spec by ``scenario_ref``, so it is paired with the successful
    create that returned that ref; a create the tool rejected afterwards does not replace it.
    A ref no create of this run returned (a spec from before ``initial_conversation_id``) pairs
    with no spec. Only when no create reported a ref at all is the execution paired by order,
    with the last create the tool did not reject; a rejected create never pairs.
    A spec the tool confirmed after the last execution was never run: it is returned with no
    result, so a fresh scenario is not scored against a stale execution; a create whose result
    never arrived does not undo the execution. With no execution, the last create that did not
    fail is the spec, else the last create.
    """
    by_ref: dict[str, dict] = {}
    last_create: dict | None = None
    last_ok_create: dict | None = None
    execute: tuple[dict | None, dict] | None = None
    created_after_execute: dict | None = None
    for tc in tool_call_events:
        if tc.function_name == "create_what_if_scenario":
            # Arguments that are not an object are a call the tool rejects: still a call.
            args = tc.parsed_arguments()
            args = args if isinstance(args, dict) else {}
            result = tc.parsed_result()
            # A call whose result never arrived (a cut stream) is not known to have failed.
            confirmed = isinstance(result, dict) and result.get("success") is not False
            last_create = args
            if confirmed or result is None:
                last_ok_create = args
            if confirmed:
                ref = result.get("scenario_ref")
                if isinstance(ref, str):
                    by_ref[ref] = args
                if execute is not None:
                    created_after_execute = args
        elif tc.function_name == "execute_what_if_scenario" and tc.result:
            result = tc.parsed_result()
            args = tc.parsed_arguments()
            ref = args.get("scenario_ref") if isinstance(args, dict) else None
            spec = by_ref.get(ref) if isinstance(ref, str) and by_ref else last_ok_create
            execute = (spec, result if isinstance(result, dict) else {})
            created_after_execute = None
    if created_after_execute is not None:
        return created_after_execute, None
    if execute is not None:
        return execute
    return last_ok_create or last_create, None


def _rows(entry: object) -> list[dict]:
    data = entry.get("data") if isinstance(entry, dict) else None
    rows = data.get("rows") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _has_baseline(create_args: dict | None) -> bool:
    """The tool runs the baseline unless include_baseline is false; absent or null means true."""
    return (create_args or {}).get("include_baseline") is not False


def _scenario_entries(execute_result: dict | None, has_baseline: bool) -> tuple[dict | None, list[dict]]:
    """(baseline entry, scenario entries) of an execute result. Non-object entries are dropped.

    The tool runs the baseline first when the spec asks for it, so the position decides, not
    the label: an agent may label one of its own scenarios "Baseline".
    """
    entries = (execute_result or {}).get("scenario_results")
    entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    if has_baseline and entries:
        return entries[0], entries[1:]
    return None, entries


def _all_scenarios_ran(execute_result: dict | None, has_baseline: bool) -> bool:
    """Whether every run of the comparison returned data.

    The tool reports success when any one entry ran, the baseline included, so a scenario whose
    override failed (a self-reference, invalid MAQL) still reads success. An empty scenario is a
    failure too, next to a baseline with rows or, without a baseline, at all: an override that
    nulls every row returns no error.
    """
    if not execute_result or execute_result.get("success") is not True:
        return False
    baseline, scenarios = _scenario_entries(execute_result, has_baseline)
    entries = ([baseline] if baseline else []) + scenarios
    if not scenarios or any(e.get("error") or not isinstance(e.get("data"), dict) for e in entries):
        return False
    if baseline is None:
        return all(_rows(e) for e in scenarios)
    return not (_rows(baseline) and any(not _rows(e) for e in scenarios))


def _field_name(field_id: str, spec: object) -> tuple[str | None, str]:
    """(object id the field uses, the column name gen-ai gives it) -- its title, else that id."""
    using = spec.get("using") if isinstance(spec, dict) else spec
    object_id = using.split("/", 1)[1] if isinstance(using, str) and "/" in using else None
    title = spec.get("title") if isinstance(spec, dict) else None
    if isinstance(title, str) and title.strip():
        return object_id, title
    return object_id, object_id or field_id


def _metric_columns(tool_call_events: list[ToolCallEvent], visualization_ref: object, metric: str) -> set[str]:
    """The result column names a metric can have on the scenario's chart.

    gen-ai names a column after its field's title, else the id the field uses. The titles come
    from the call that put the chart in the conversation: the fields of an ad-hoc chart, the
    measures of a previewed saved one. The bare id stands in only for a chart no call of this run
    describes (an open dashboard widget): on a described chart another field may carry it as a title.
    """
    names: set[str] = set()
    described = False
    for tc in tool_call_events:
        result = tc.parsed_result()
        if not isinstance(result, dict) or result.get("ref") != visualization_ref:
            continue
        if tc.function_name in ("create_adhoc_visualization", "preview_existing_visualization"):
            described = True
        if tc.function_name == "create_adhoc_visualization":
            args = tc.parsed_arguments()
            viz = args.get("visualization") if isinstance(args, dict) else None
            query = viz.get("query") if isinstance(viz, dict) else None
            fields = query.get("fields") if isinstance(query, dict) else None
            for field_id, spec in fields.items() if isinstance(fields, dict) else ():
                object_id, name = _field_name(field_id, spec)
                if object_id == metric:
                    names.add(name)
        elif tc.function_name == "preview_existing_visualization":
            measures = result.get("measures")
            for measure in measures if isinstance(measures, list) else ():
                if not isinstance(measure, dict):
                    continue
                object_id, name = _field_name(str(measure.get("field")), measure)
                if object_id == metric:
                    names.add(name)
    return names if described else {metric}


def _row_key(row: dict, value_columns: set[str]) -> tuple:
    """A row's identity: its non-measure columns and values, empty for a chart without attributes."""
    return tuple((k, v) for k, v in row.items() if k not in value_columns)


def _row_label(key: tuple) -> str:
    """How an item names a row: the row's attribute values joined by " | "."""
    return " | ".join(str(v) for _, v in key)


def _ratios(baseline: dict, scenario: dict, column: str, measure_columns: set[str]) -> dict[tuple, float]:
    """scenario / baseline of one column, per row, over the rows both runs returned."""
    base = {_row_key(r, measure_columns): r.get(column) for r in _rows(baseline)}
    out: dict[tuple, float] = {}
    for row in _rows(scenario):
        key = _row_key(row, measure_columns)
        b, s = base.get(key), row.get(column)
        if isinstance(b, (int, float)) and isinstance(s, (int, float)) and b:
            out[key] = s / b
    return out


def _close(actual: float, expected: float) -> bool:
    return abs(actual - expected) <= max(_EFFECT_FLOOR, _EFFECT_CHANGE_TOLERANCE * abs(expected - 1))


def _alternative_matches(
    alt: dict, baseline: dict, scenario: dict, tool_call_events: list[ToolCallEvent], viz_ref: object
) -> bool:
    """Whether one alternative's metric column moved by its ratio.

    A number holds on every baseline row with a value: a row the scenario dropped or returned
    empty fails it. An object holds on each row it names.
    """
    # Attribute values come back as strings, measure values as numbers.
    measure_columns = {
        k
        for r in _rows(baseline) + _rows(scenario)
        for k, v in r.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    for column in _metric_columns(tool_call_events, viz_ref, alt["metric"]):
        ratios = _ratios(baseline, scenario, column, measure_columns)
        if not ratios:
            continue
        expected = alt["ratio"]
        if isinstance(expected, dict):
            # Labels resolve against the baseline's rows, before any row drops out of the ratios:
            # a label that names two rows names neither, and the item cannot say which it meant.
            by_label: dict[str, list[tuple]] = {}
            for key in {_row_key(r, measure_columns) for r in _rows(baseline)}:
                by_label.setdefault(_row_label(key), []).append(key)
            if all(
                len(by_label.get(label, [])) == 1
                and by_label[label][0] in ratios
                and _close(ratios[by_label[label][0]], r)
                for label, r in expected.items()
            ):
                return True
            continue
        numeric = {
            _row_key(r, measure_columns): r[column]
            for r in _rows(baseline)
            if isinstance(r.get(column), (int, float)) and not isinstance(r.get(column), bool)
        }
        scenario_values = {_row_key(r, measure_columns): r.get(column) for r in _rows(scenario)}
        # A ratio scales zero to zero, so a zero baseline row must stay zero; it has no ratio.
        zeros_kept = all(scenario_values.get(key) == 0 for key, value in numeric.items() if not value)
        valued = {key for key, value in numeric.items() if value}
        if valued <= set(ratios) and zeros_kept and all(_close(value, expected) for value in ratios.values()):
            return True
    return False


def _effect_correct(
    expected_effect: list, create_args: dict | None, execute_result: dict | None, tool_call_events: list[ToolCallEvent]
) -> bool:
    """Whether each expected scenario is matched by its own scenario of the run.

    A scenario matches when one alternative's metric column moved by the stated ratio against
    the baseline: on every row for a number, on each named row for an object. Expected scenarios
    are matched to distinct actual ones in any order, since the agent picks the labels and order.
    """
    baseline, scenarios = _scenario_entries(execute_result, _has_baseline(create_args))
    if baseline is None or len(scenarios) < len(expected_effect):
        return False
    viz_ref = (create_args or {}).get("visualization_ref")
    fits = [
        {
            j
            for j, scenario in enumerate(scenarios)
            if not scenario.get("error")
            and any(
                _alternative_matches(alt, baseline, scenario, tool_call_events, viz_ref)
                for alt in _effect_alternatives(entry)
            )
        }
        for entry in expected_effect
    ]

    # Memoized: the answer depends on (i, used) only, so many interchangeable scenarios stay cheap.
    @cache
    def assign(i: int, used: frozenset[int]) -> bool:
        return i == len(fits) or any(assign(i + 1, used | {j}) for j in fits[i] - used)

    return assign(0, frozenset())


def _part_scenarios(scenarios: object) -> list[tuple]:
    """A scenario list as comparable tuples, from the tool's snake_case or the part's camelCase."""
    out: list[tuple] = []
    for s in scenarios if isinstance(scenarios, list) else []:
        if not isinstance(s, dict):
            continue
        adjustments = s.get("adjustments")
        out.append(
            (
                s.get("label"),
                tuple(
                    (
                        a.get("metric_id", a.get("metricId")),
                        a.get("metric_type", a.get("metricType")),
                        a.get("scenario_maql", a.get("scenarioMaql")),
                    )
                    for a in (adjustments if isinstance(adjustments, list) else [])
                    if isinstance(a, dict)
                ),
            )
        )
    return out


def _part_present(create_args: dict | None, final_parts: list[dict] | None) -> bool:
    """Whether the answer carries the what-if part of the scenario the run built.

    The prompt requires one in the final answer; without it the user sees numbers but no
    comparison. The part has no scenario_ref, so it is matched on the spec it renders: chart,
    scenarios and baseline. The same scenarios on another chart are another spec.
    """
    if not create_args:
        return False
    wanted = (
        create_args.get("visualization_ref"),
        _part_scenarios(create_args.get("scenarios")),
        _has_baseline(create_args),
    )
    for part in final_parts or []:
        body = part.get("whatIf") if isinstance(part, dict) and part.get("type") == "whatIf" else None
        if not isinstance(body, dict):
            continue
        got = (
            body.get("visualizationRef"),
            _part_scenarios(body.get("scenarios")),
            body.get("includeBaseline") is not False,
        )
        if got == wanted:
            return True
    return False


def _adjustments(create_args: dict | None) -> list[dict]:
    """Every adjustment across every scenario, flattened.

    Scenario grouping does not matter to the checks below -- a fixture asserts that the
    right measure was adjusted the right way, not which scenario label it landed under.
    """
    scenarios = (create_args or {}).get("scenarios")
    if not isinstance(scenarios, list):
        return []
    out: list[dict] = []
    for scenario in scenarios:
        if not isinstance(scenario, dict):
            continue
        out.extend(a for a in scenario.get("adjustments") or [] if isinstance(a, dict))
    return out


def _maql_matches(actual_maql: str, expected: str | list[str]) -> bool:
    """Whether the adjustment matches any accepted expression, compared as MAQL.

    Uses metric_skill's normalizer, so whitespace and casing differences do not decide a
    verdict. A list is a candidate set: several expressions can be equally correct
    adjustments (``* 1.1`` and ``* 1.10``, or a rewrite that reaches the same value).
    """
    candidates = [expected] if isinstance(expected, str) else list(expected)
    normalized = normalize_maql(actual_maql)
    return any(normalized == normalize_maql(c) for c in candidates)


@dataclass
class WhatIfEvaluation:
    """Scores for a single what-if run.

    ``triggered``/``executed``/``success``/``turn_completed`` are the shared process checks;
    ``success`` needs every scenario to return data. ``part_present``: the answer carries the
    what-if part of that scenario. ``metric_correct``, ``maql_correct``,
    ``scenario_count_correct``, ``baseline_correct`` and ``effect_correct`` are content checks,
    each True when the fixture did not pin it; ``asserted`` records which ones it did, so a run
    that verified nothing is not reported as a full pass.
    """

    triggered: bool
    executed: bool
    success: bool
    turn_completed: bool
    metric_correct: bool
    maql_correct: bool
    scenario_count_correct: bool
    baseline_correct: bool
    effect_correct: bool = True
    part_present: bool = True
    asserted: list[str] = field(default_factory=list)
    disambiguated: bool = False

    @property
    def strict_checks(self) -> dict[str, bool]:
        """Every check strict_pass requires, by name."""
        return {
            "triggered": self.triggered,
            "executed": self.executed,
            "success": self.success,
            "turn_completed": self.turn_completed,
            "metric_correct": self.metric_correct,
            "maql_correct": self.maql_correct,
            "scenario_count_correct": self.scenario_count_correct,
            "baseline_correct": self.baseline_correct,
            "effect_correct": self.effect_correct,
            "part_present": self.part_present,
        }

    @property
    def strict_pass(self) -> bool:
        return all(self.strict_checks.values())


@dataclass
class WhatIfRunResult:
    """Outcome of one run (one conversation, up to max_iterations messages)."""

    conversation_id: str
    evaluation: WhatIfEvaluation
    actual_create_args: dict | None
    actual_execute_result: dict | None
    turn_wall_clock_sec: float | None = None
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # This run's own wall time, across all its turns -- mirrors the single-shot
    # path's best_run_latency_s (see core/runner.py's _run_one_item). Distinct from
    # turn_wall_clock_sec above, which is only the scenario-execution turn.
    run_latency_s: float = 0.0
    # Why the simulated-user loop stopped -- see LoopExit. `triggered=False` alone cannot
    # separate a refusal from a run that hit max_iterations while still on track (matches
    # kda_skill.py/alert_skill.py).
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED


@dataclass
class AgenticWhatIfSummary:
    """Aggregated outcome of K runs for one what-if item."""

    run_results: list[WhatIfRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: WhatIfRunResult


def _evaluate_run(
    create_args: dict | None,
    execute_result: dict | None,
    expected_output: dict,
    turn_completed: bool,
    disambiguated: bool = False,
    final_parts: list[dict] | None = None,
    tool_call_events: list[ToolCallEvent] | None = None,
) -> WhatIfEvaluation:
    triggered = create_args is not None
    executed = execute_result is not None
    success = _all_scenarios_ran(execute_result, _has_baseline(create_args))
    adjustments = _adjustments(create_args)
    asserted: list[str] = []

    expected_metric = expected_output.get("metric_id")
    if not expected_metric:
        wanted: set[str] | None = None
        metric_correct = True
    else:
        asserted.append("metric_id")
        wanted = {expected_metric} if isinstance(expected_metric, str) else set(expected_metric)
        metric_correct = any(isinstance(a.get("metric_id"), str) and a["metric_id"] in wanted for a in adjustments)

    expected_maql = expected_output.get("scenario_maql")
    if not expected_maql:
        maql_correct = True
    else:
        asserted.append("scenario_maql")
        # Only adjustments on the expected measure. Searching every adjustment independently
        # lets a wrong adjustment on the right metric and a right adjustment on the wrong
        # metric satisfy the two checks between them -- two failures scoring as a pass.
        candidates = (
            adjustments
            if wanted is None
            else [a for a in adjustments if isinstance(a.get("metric_id"), str) and a["metric_id"] in wanted]
        )
        maql_correct = any(
            isinstance(a.get("scenario_maql"), str) and _maql_matches(a["scenario_maql"], expected_maql)
            for a in candidates
        )

    expected_scenarios = expected_output.get("scenarios")
    if expected_scenarios is None:
        scenario_count_correct = True
    else:
        asserted.append("scenarios")
        actual = (create_args or {}).get("scenarios")
        scenario_count_correct = isinstance(actual, list) and len(actual) == expected_scenarios

    expected_baseline = expected_output.get("include_baseline")
    if expected_baseline is None:
        baseline_correct = True
    else:
        asserted.append("include_baseline")
        # The tool defaults include_baseline to true, so an absent argument means true --
        # `.get(..., True)` would be wrong only if the agent sent an explicit null, which
        # the `is None` fallback below also treats as the default.
        actual_baseline = (create_args or {}).get("include_baseline")
        baseline_correct = (True if actual_baseline is None else bool(actual_baseline)) == bool(expected_baseline)

    expected_effect = expected_output.get("expected_effect")
    if expected_effect is None:
        effect_correct = True
    else:
        asserted.append("expected_effect")
        effect_correct = _effect_correct(expected_effect, create_args, execute_result, tool_call_events or [])

    return WhatIfEvaluation(
        triggered=triggered,
        executed=executed,
        success=success,
        turn_completed=turn_completed,
        metric_correct=metric_correct,
        maql_correct=maql_correct,
        scenario_count_correct=scenario_count_correct,
        baseline_correct=baseline_correct,
        effect_correct=effect_correct,
        part_present=_part_present(create_args, final_parts),
        asserted=asserted,
        disambiguated=disambiguated,
    )


def run_agentic_what_if(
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
) -> AgenticWhatIfSummary:
    """Run the what-if agentic evaluation K times and return a summary.

    A run ends when execute_what_if_scenario returns. Short of that it keeps sending
    simulated replies up to ``max_iterations``, without trying to classify whether the
    agent's text was a question: missing a genuine one hard-fails the run, while answering
    a final answer costs one harmless extra turn.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    _validate_expectation(expected_output)
    run_results: list[WhatIfRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )

    def _run_once(conv_id: str) -> WhatIfRunResult:
        run_started = time.monotonic()
        create_args: dict | None = None
        execute_result: dict | None = None
        turn_wall_clock_sec: float | None = None
        turn_completed = False
        disambiguated = False
        final_parts: list[dict] = []
        current_question = question
        reasoning_steps: list[str] = []
        response_id: str | None = None
        all_tool_call_events: list[ToolCallEvent] = []
        all_reasoning_step_events: list[ReasoningStepEvent] = []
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

        run_started = time.monotonic()
        # Defaults to BUDGET_EXHAUSTED: every other exit assigns explicitly, so a loop that
        # simply runs out of range() is labelled correctly with no trailing else.
        exit_reason = LoopExit.BUDGET_EXHAUSTED

        for iteration in range(max_iterations):
            # The answer of this turn only: a failed turn must not show an earlier turn's part.
            final_parts = []
            try:
                chat_result = client.send_message(conv_id, current_question)
            except (ChatError, httpx.HTTPError) as exc:
                # Chat faults only: ChatError is what ChatClient raises on purpose (a mid-stream
                # drop included), httpx.HTTPError a request that failed before its stream began, such
                # as a connect error or a 5xx past its retries. Anything else is a bug in this package
                # and must surface, not end the run as if GoodData had failed.
                _log.warning("What-if send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    final_parts = list(partial.unhandled_parts or [])
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                    create_args, execute_result = _extract_what_if_calls(all_tool_call_events)
                turn_completed = False
                exit_reason = chat_failure_exit(exc)
                break
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            final_parts = list(chat_result.unhandled_parts or [])
            _accumulate(chat_result)
            # Over every turn so far, not just this one: the agent may build the spec on
            # one turn and execute it on the next, and reading a single turn would drop the
            # scenario the execution actually ran.
            create_args, execute_result = _extract_what_if_calls(all_tool_call_events)
            response_text = render_answer_text(chat_result)
            turn_completed = chat_result.stream_ended and bool(response_text)
            if execute_result is not None:
                # The turn that ran the scenario, not an earlier disambiguation turn.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if not response_text:
                exit_reason = LoopExit.AGENT_SILENT
                break
            if iteration >= max_iterations - 1:
                break
            try:
                current_question = generate_simulated_what_if_response(response_text, expected_output)
                disambiguated = True
            except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                _log.warning("Simulated what-if user reply failed for conversation %s: %s", conv_id, exc)
                exit_reason = LoopExit.SIMULATED_USER_FAILED
                break

        return WhatIfRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                create_args,
                execute_result,
                expected_output,
                turn_completed,
                disambiguated,
                final_parts=final_parts,
                tool_call_events=all_tool_call_events,
            ),
            actual_create_args=create_args,
            actual_execute_result=execute_result,
            exit_reason=exit_reason,
            turn_wall_clock_sec=turn_wall_clock_sec,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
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
        client.close()

    pass_at_k = any(r.evaluation.strict_pass for r in run_results)
    pass_power_k = all(r.evaluation.strict_pass for r in run_results)
    best = max(
        run_results,
        key=lambda r: sum(
            [
                r.evaluation.triggered,
                r.evaluation.executed,
                r.evaluation.success,
                r.evaluation.turn_completed,
                r.evaluation.metric_correct,
                r.evaluation.maql_correct,
                r.evaluation.scenario_count_correct,
                r.evaluation.baseline_correct,
                r.evaluation.effect_correct,
                r.evaluation.part_present,
            ]
        ),
    )
    return AgenticWhatIfSummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


def _actual_effects(create_args: dict | None, execute_result: dict | None) -> list[dict]:
    """Per scenario: its label and scenario / baseline per measure column and row label."""
    baseline, scenarios = _scenario_entries(execute_result, _has_baseline(create_args))
    if baseline is None:
        return []
    out: list[dict] = []
    for scenario in scenarios:
        rows = _rows(baseline) + _rows(scenario)
        measures = {k for r in rows for k, v in r.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        out.append(
            {
                "label": scenario.get("label"),
                "ratios": {
                    c: {_row_label(key): round(v, 6) for key, v in _ratios(baseline, scenario, c, measures).items()}
                    for c in sorted(measures)
                },
            }
        )
    return out


class WhatIfAssertionError(AgenticAssertionError):
    """Raised when a what-if evaluation fails."""


def _detail(best: WhatIfRunResult) -> dict[str, Any]:
    ev = best.evaluation
    adjustments = _adjustments(best.actual_create_args)
    return agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        triggered=ev.triggered,
        executed=ev.executed,
        success=ev.success,
        turn_completed=ev.turn_completed,
        metric_correct=ev.metric_correct,
        maql_correct=ev.maql_correct,
        scenario_count_correct=ev.scenario_count_correct,
        baseline_correct=ev.baseline_correct,
        effect_correct=ev.effect_correct,
        part_present=ev.part_present,
        # Which content checks the fixture pinned -- without it a run that verified nothing
        # reads the same as one where everything matched.
        asserted=ev.asserted,
        disambiguated=ev.disambiguated,
        actual_adjustments=adjustments,
        actual_scenario_labels=[
            s.get("label") for s in ((best.actual_create_args or {}).get("scenarios") or []) if isinstance(s, dict)
        ],
        actual_execute_result=best.actual_execute_result,
        # scenario / baseline per measure column and row, what an expected_effect is read against.
        actual_effects=_actual_effects(best.actual_create_args, best.actual_execute_result),
        # Why the loop stopped. triggered=False alone cannot tell a refusal from a run
        # that hit max_iterations while still on track -- see LoopExit.
        exit_reason=best.exit_reason.value,
    )


def _failed_checks(run: WhatIfRunResult) -> list[dict]:
    """The checks this run failed, by name. What the agent sent is in the run's detail."""
    return failed_checks_from(run.evaluation.strict_checks)


def evaluate_agentic_what_if(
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
    dataset_name: str = "what_if_analysis",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
) -> AgenticEvalOutcome:
    """Run what-if evaluation, log to Langfuse, and raise WhatIfAssertionError on failure."""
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
        summary = run_agentic_what_if(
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
                ev = run.evaluation
                strict_checks = {
                    "what_if_triggered": ev.triggered,
                    "what_if_executed": ev.executed,
                    "what_if_success": ev.success,
                    "what_if_turn_completed": ev.turn_completed,
                    "what_if_part_present": ev.part_present,
                }
                # Only the content checks the fixture actually pinned. An unasserted check
                # is True internally so it cannot fail a run, but publishing that as a
                # BOOLEAN 1 would claim the evaluator verified something it never looked at.
                strict_checks.update(
                    {
                        key: value
                        for name, key, value in (
                            ("metric_id", "what_if_metric_correct", ev.metric_correct),
                            ("scenario_maql", "what_if_maql_correct", ev.maql_correct),
                            ("scenarios", "what_if_scenario_count_correct", ev.scenario_count_correct),
                            ("include_baseline", "what_if_baseline_correct", ev.baseline_correct),
                            ("expected_effect", "what_if_effect_correct", ev.effect_correct),
                        )
                        if name in ev.asserted
                    }
                )
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id) as tid:
                    if (run_error := run_labels.error_label(run_idx)) is not None:
                        log_eval_error_score(ctx, tid, run_error)
                    for score_name, value in strict_checks.items():
                        ctx.score(tid, name=score_name, value=float(value), data_type="BOOLEAN")
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks=strict_checks,
                        # pt.latency covers the whole conversation, which is the item's real
                        # elapsed cost when the agent needed clarification turns to get
                        # there; turn_wall_clock_sec (the goal turn alone) is the fallback.
                        # This is what 7 of the 8 existing kinds do -- kda_skill is the
                        # outlier and documents its own reason. Cost is not gated on
                        # ev.triggered: a run that answered without ever reaching the tool
                        # still spent tokens, and hiding that understates what the item cost.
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
            # The question this run answered, so a score is readable without resolving the
            # conversation back to its item.
            item_input=question,
        )

    best = summary.best
    ev = best.evaluation
    detail = _detail(best)
    # Same predicate runs_passed is taken over, so an item's failed_runs and its counts
    # cannot disagree about which runs failed. _detail describes one run, so a failing
    # run is reported with exactly the keys the winning one is.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_detail,
        failed_checks=_failed_checks,
    )
    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        message = (
            f"What-if assertion failed. {gate_note} strict_pass={ev.strict_pass} "
            f"(triggered={ev.triggered}, executed={ev.executed}, success={ev.success}, "
            f"turn_completed={ev.turn_completed}, metric_correct={ev.metric_correct}, "
            f"maql_correct={ev.maql_correct}, scenario_count_correct={ev.scenario_count_correct}, "
            f"baseline_correct={ev.baseline_correct}, effect_correct={ev.effect_correct}, "
            f"part_present={ev.part_present}). "
            f"Actual effects: {detail['actual_effects']}. "
            f"Actual adjustments: {detail['actual_adjustments']}. "
            f"Actual execute result: {best.actual_execute_result}."
        )
        raise_agentic_failure(
            WhatIfAssertionError,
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
