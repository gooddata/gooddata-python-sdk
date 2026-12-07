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

The behaviour keys are opt-in, and each adds one score:

- ``base_metric``: the chart the scenario ran on shows one of these metrics
  (``what_if_base_metric_correct``).
- ``viz_attributes``: the chart breaks down by every listed attribute; an entry may list
  alternatives (``what_if_viz_attributes_correct``).
- ``expect_scenario: false``: the agent must answer without creating a scenario
  (``what_if_not_run``). The run ends at its first answer, and the scenario checks are not scored.
  It needs a ``rubric``: only the rubric tells a fitting answer from any answer.
- ``rubric``: an LLM judge grades the conversation, reasoning steps included, against it
  (``what_if_rubric``). The judge is ``GD_EVAL_JUDGE_MODEL`` when set, else gpt-5.2.
- ``turns``: the item is a conversation. The question is the first turn, and each entry is a later
  one, ``{"message": ..., "expected": {...}}``. The last entry may be a message alone: the item's own
  keys check it, and ``expect_scenario: false`` there means the last turn answers without a new
  scenario. ``first_turn`` checks the question, and every other turn states its ``expected``
  (``what_if_turns_correct``). An unchecked turn would take the agent's first answer, and the next
  message would answer its question. Each turn is scored on the scenario it ran itself.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass, field
from functools import cache
from typing import Any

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
from gooddata_eval.core.agentic.metric_skill import _judge_provider_errors
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient
from gooddata_eval.core.config import JUDGE_MODEL_ENV_VAR, ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict, LLMJudge, score_run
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

# The keys that describe the scenario; an item that expects none (expect_scenario: false) takes none of them.
_SCENARIO_KEYS = frozenset(
    {
        "metric_id",
        "change",
        "period",
        "scenario_maql",
        "scenarios",
        "include_baseline",
        "expected_effect",
        "base_metric",
        "viz_attributes",
    }
)
_KNOWN_KEYS = _SCENARIO_KEYS | {"expect_scenario", "rubric", "turns", "first_turn"}
# What one checked turn of a conversation may state; the rubric and the turns belong to the item.
_TURN_KEYS = _SCENARIO_KEYS | {"expect_scenario"}
_TURN_ENTRY_KEYS = frozenset({"message", "expected"})
# The judge of the rubric when GD_EVAL_JUDGE_MODEL is not set. The rubrics give facts and accept one of
# several replies, and gpt-4o, the default judge, reads "A or B" in them as "A and B".
_RUBRIC_JUDGE_MODEL = "gpt-5.2"
_RUBRIC_STEPS = [
    "EXPECTED OUTPUT states the criteria the assistant's behaviour must meet. Judge only those criteria.",
    "ACTUAL OUTPUT holds the conversation in order: user turns, the assistant's reasoning steps and its replies. "
    "The reasoning steps are progress notes the user sees; they break no criterion that does not name them.",
    "A criterion that lists options joined by 'or' is met by any one of them.",
    "Pass only when the assistant meets every criterion. Fail when any reply or reasoning step breaks one.",
]
_CHART_NOTE = "[A what-if comparison chart of these scenarios is shown.]"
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
    absent key, except ``metric_id``, which every item that expects a scenario states.

    Raises:
        ValueError: the expectation is unusable.
    """
    if not isinstance(expected_output, dict):
        raise ValueError(f"expected_output must be an object, got {expected_output!r}")
    # test_kind routes the item to this evaluator (langfuse_source._infer_test_kind) and stays in it.
    if unknown := sorted(set(expected_output) - _KNOWN_KEYS - {"test_kind"}):
        raise ValueError(f"expected_output has unknown keys {unknown}; known keys are {sorted(_KNOWN_KEYS)}")
    rubric = expected_output.get("rubric")
    if rubric is not None and not (isinstance(rubric, str) and rubric.strip()):
        raise ValueError(f"rubric must be a non-empty string, got {rubric!r}")
    _validate_turns(expected_output)
    _validate_scenario_spec(expected_output, "expected_output")
    if expected_output.get("expect_scenario") is False and rubric is None:
        raise ValueError("expect_scenario: false needs a rubric stating what the answer must say instead")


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
    # A turn without an expectation takes the agent's first answer, which may be a question. The next
    # message would then answer it, and the conversation would pass on a scenario no earlier turn built.
    if expected_output.get("first_turn") is None:
        raise ValueError(
            "a conversation needs first_turn: the question is a turn, and every turn but the last is checked"
        )
    _validate_turn_expectation(expected_output["first_turn"], "first_turn")
    for index, entry in enumerate(turns[:-1]):
        if isinstance(entry, str) or entry.get("expected") is None:
            raise ValueError(f"turns[{index}] needs expected: every turn but the last is checked")


def _validate_turn_expectation(spec: object, where: str) -> None:
    if not isinstance(spec, dict) or not spec:
        raise ValueError(f"{where} must be a non-empty object, got {spec!r}")
    if unknown := sorted(set(spec) - _TURN_KEYS):
        raise ValueError(f"{where} has unknown keys {unknown}; a turn may state only {sorted(_TURN_KEYS)}")
    _validate_scenario_spec(spec, where)


def _validate_scenario_spec(spec: dict, where: str) -> None:
    """The scenario keys of an item or of one turn: ``metric_id`` unless the spec expects no scenario."""
    # The item's own keys keep their bare names; a turn's are prefixed with where they are.
    at = "" if where == "expected_output" else f"{where}."
    expect_scenario = spec.get("expect_scenario")
    if expect_scenario is not None and not isinstance(expect_scenario, bool):
        raise ValueError(f"{at}expect_scenario must be true or false, got {expect_scenario!r}")
    if expect_scenario is False:
        if pinned := sorted(key for key in _SCENARIO_KEYS if spec.get(key) is not None):
            raise ValueError(f"{where} expects no scenario, so it cannot pin {pinned}")
        return

    metric = spec.get("metric_id")
    if not (_is_id(metric) or (isinstance(metric, list) and metric and all(_is_id(m) for m in metric))):
        raise ValueError(
            f"{at}metric_id must be a metric or fact id (no type prefix) or a non-empty list of them, got {metric!r}"
        )
    for hint in ("change", "period"):
        value = spec.get(hint)
        if value is not None and not (isinstance(value, str) and value.strip()):
            raise ValueError(f"{at}{hint} must be a non-empty string, got {value!r}")
    maql = spec.get("scenario_maql")
    if maql is not None and not (
        (isinstance(maql, str) and maql.strip())
        or (isinstance(maql, list) and maql and all(isinstance(m, str) and m.strip() for m in maql))
    ):
        raise ValueError(f"{at}scenario_maql must be a non-empty string or a non-empty list of them, got {maql!r}")
    count = spec.get("scenarios")
    if count is not None and not (isinstance(count, int) and not isinstance(count, bool) and count > 0):
        raise ValueError(f"{at}scenarios must be a positive integer, got {count!r}")
    baseline = spec.get("include_baseline")
    if baseline is not None and not isinstance(baseline, bool):
        raise ValueError(f"{at}include_baseline must be true or false, got {baseline!r}")
    base_metric = spec.get("base_metric")
    if base_metric is not None and not (
        _is_id(base_metric) or (isinstance(base_metric, list) and base_metric and all(_is_id(m) for m in base_metric))
    ):
        raise ValueError(
            f"{at}base_metric must be a metric id (no type prefix) or a non-empty list of them, got {base_metric!r}"
        )
    attributes = spec.get("viz_attributes")
    if attributes is not None and not (
        isinstance(attributes, list)
        and attributes
        and all(
            _is_id(entry) or (isinstance(entry, list) and entry and all(_is_id(a) for a in entry))
            for entry in attributes
        )
    ):
        raise ValueError(
            f"{at}viz_attributes must be a non-empty list of attribute or label ids (no type prefix), each entry "
            f"an id or a non-empty list of alternative ids, got {attributes!r}"
        )

    effect = spec.get("expected_effect")
    if effect is None:
        return
    if not isinstance(effect, list) or not effect:
        raise ValueError(f"{at}expected_effect must be a non-empty list, one entry per scenario, got {effect!r}")
    if baseline is False:
        raise ValueError(
            f"{at}expected_effect divides each scenario by the baseline, so include_baseline cannot be false"
        )
    if count is not None and count != len(effect):
        raise ValueError(f"{at}expected_effect has {len(effect)} entries but scenarios is {count}")
    for index, entry in enumerate(effect):
        alternatives = _effect_alternatives(entry)
        if not alternatives:
            raise ValueError(
                f"{at}expected_effect[{index}] must be an object or a non-empty list of them, got {entry!r}"
            )
        for alt in alternatives:
            entry_at = f"{at}expected_effect[{index}]"
            if not isinstance(alt, dict) or set(alt) != _EFFECT_KEYS:
                raise ValueError(f"{entry_at} alternatives take exactly {sorted(_EFFECT_KEYS)}, got {alt!r}")
            if not _is_id(alt["metric"]):
                raise ValueError(
                    f"{entry_at}.metric must be a metric or fact id (no type prefix), got {alt['metric']!r}"
                )
            ratio = alt["ratio"]
            by_row = (
                isinstance(ratio, dict) and ratio and all(isinstance(k, str) and _is_ratio(v) for k, v in ratio.items())
            )
            if not (_is_ratio(ratio) or by_row):
                raise ValueError(
                    f"{entry_at}.ratio must be a number or an object of row label to number, got {ratio!r}"
                )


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
    override failed (a self-reference, invalid MAQL) still reads success. Every run must also
    return rows, the baseline included: an override that nulls every row returns no error, a
    previewed chart with its own date filter returned an empty baseline and scenario, and a
    scenario without its baseline gives the user nothing to compare.
    """
    if not execute_result or execute_result.get("success") is not True:
        return False
    baseline, scenarios = _scenario_entries(execute_result, has_baseline)
    entries = ([baseline] if baseline else []) + scenarios
    if not scenarios or any(e.get("error") or not isinstance(e.get("data"), dict) for e in entries):
        return False
    return all(_rows(e) for e in entries)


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


def _bare(using: object, prefixes: tuple[str, ...]) -> str | None:
    """The id of a ``type/id`` ref whose type is one of ``prefixes``, else None."""
    if not isinstance(using, str) or "/" not in using:
        return None
    kind, object_id = using.split("/", 1)
    return object_id if kind in prefixes and object_id else None


def _chart_fields(
    tool_call_events: list[ToolCallEvent], visualization_ref: object
) -> tuple[set[str], set[str] | None] | None:
    """(metric ids, attribute ids) of the scenario's chart; None when no call of the run describes it.

    The last call that put the chart in the conversation decides. A previewed saved chart reports
    its measures only, so its attributes are None, and a preview with no readable metric measure
    describes nothing. The breakdown is the fields ``view_by`` and ``segment_by`` place, else every
    field; a field that aggregates an attribute (COUNT of order ids) is a measure, not a breakdown.
    """
    if not isinstance(visualization_ref, str) or not visualization_ref:
        return None
    found: tuple[set[str], set[str] | None] | None = None
    for tc in tool_call_events:
        if tc.function_name not in ("create_adhoc_visualization", "preview_existing_visualization"):
            continue
        result = tc.parsed_result()
        if not isinstance(result, dict) or result.get("ref") != visualization_ref:
            continue
        if tc.function_name == "create_adhoc_visualization":
            args = tc.parsed_arguments()
            viz = args.get("visualization") if isinstance(args, dict) else None
            query = viz.get("query") if isinstance(viz, dict) else None
            fields = query.get("fields") if isinstance(query, dict) else None
            fields = fields if isinstance(fields, dict) else {}
            metrics = {m for m in (_bare(_using(s), ("metric",)) for s in fields.values()) if m}
            # The breakdown is what view_by and segment_by place; a field may sit in `fields` only to be filtered on.
            placed = [
                field_id
                for key in ("view_by", "segment_by")
                for field_id in (viz.get(key) or [] if isinstance(viz, dict) and isinstance(viz.get(key), list) else [])
            ]
            shown = (
                [fields[f] for f in placed if isinstance(f, str) and f in fields] if placed else list(fields.values())
            )
            attributes = {
                a for a in (_bare(_using(s), ("label", "attribute")) for s in shown if not _aggregates(s)) if a
            }
            found = (metrics, attributes)
        else:
            measures = result.get("measures")
            if not isinstance(measures, list):
                found = None
                continue
            usings = [m.get("using") for m in measures if isinstance(m, dict)]
            metrics = {m for m in (_bare(u, ("metric",)) for u in usings) if m}
            found = (metrics, None) if metrics else None
    return found


def _using(spec: object) -> object:
    return spec.get("using") if isinstance(spec, dict) else spec


def _aggregates(spec: object) -> bool:
    """Whether an ad-hoc field computes a value: gen-ai reads such a field as a measure."""
    return isinstance(spec, dict) and any(spec.get(key) is not None for key in ("aggregation", "maql", "operator"))


def _result_columns(execute_result: dict | None, has_baseline: bool) -> tuple[set[str], set[str]]:
    """(value columns, attribute columns) of the comparison's first run, by the values of its rows.

    The fallback for a chart no call describes, and for the breakdown of a previewed one. gen-ai
    names a column after its field's title, else the id the field uses, so a titled field does not
    match an id and the check fails with the column names in its detail.
    """
    baseline, scenarios = _scenario_entries(execute_result, has_baseline)
    first = baseline if baseline is not None else (scenarios[0] if scenarios else None)
    rows = _rows(first)
    values = {k for row in rows for k, v in row.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    attributes = {k for row in rows for k, v in row.items() if isinstance(v, str)}
    return values - attributes, attributes


def _base_metric_correct(
    expected: str | list[str], chart: tuple[set[str], set[str] | None] | None, columns: tuple[set[str], set[str]]
) -> bool:
    wanted = {expected} if isinstance(expected, str) else set(expected)
    metrics = chart[0] if chart is not None else columns[0]
    return bool(metrics & wanted)


def _viz_attributes_correct(
    expected: list, chart: tuple[set[str], set[str] | None] | None, columns: tuple[set[str], set[str]]
) -> bool:
    attributes = chart[1] if chart is not None and chart[1] is not None else columns[1]
    return all(any(alt in attributes for alt in ([entry] if isinstance(entry, str) else entry)) for entry in expected)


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
    ``success`` needs every run of the comparison to return data. ``part_present``: the answer
    carries the what-if part of that scenario. ``metric_correct``, ``maql_correct``,
    ``scenario_count_correct``, ``baseline_correct`` and ``effect_correct`` are content checks, and
    ``base_metric_correct``, ``viz_attributes_correct``, ``rubric_passed`` and ``turns_correct`` behaviour checks,
    each True when the fixture did not pin it; ``asserted`` records which ones it did, so a run
    that verified nothing is not reported as a full pass. With ``expect_scenario`` False the run
    gates on ``turn_completed``, ``not_run`` and the rubric instead. ``unscored`` names the checks
    the harness could not grade (the judge gave no verdict): they read False, and ``judge_error``
    says why.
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
    base_metric_correct: bool = True
    viz_attributes_correct: bool = True
    expect_scenario: bool = True
    not_run: bool = True
    rubric_passed: bool = True
    turns_correct: bool = True
    unscored: tuple[str, ...] = ()
    judge_error: str | None = None
    # What each behaviour check compared, by score name.
    behaviour_detail: dict[str, Any] = field(default_factory=dict)

    @property
    def strict_checks(self) -> dict[str, bool]:
        """Every check strict_pass requires, by name."""
        if not self.expect_scenario:
            return {
                "turn_completed": self.turn_completed,
                "not_run": self.not_run,
                "rubric": self.rubric_passed,
                "turns_correct": self.turns_correct,
            }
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
            "base_metric_correct": self.base_metric_correct,
            "viz_attributes_correct": self.viz_attributes_correct,
            "rubric": self.rubric_passed,
            "turns_correct": self.turns_correct,
        }

    @property
    def strict_pass(self) -> bool:
        return all(self.strict_checks.values())

    @property
    def scores(self) -> dict[str, bool]:
        """The Langfuse scores of the run: the process checks and only the checks the fixture pinned.

        An unasserted check is True internally so it cannot fail a run, but publishing that as a
        BOOLEAN 1 would claim the evaluator verified something it never looked at. An unscored check
        is not published either: the run's eval_error marker says why it has no verdict.
        """
        if self.expect_scenario:
            scores = {
                "what_if_triggered": self.triggered,
                "what_if_executed": self.executed,
                "what_if_success": self.success,
                "what_if_turn_completed": self.turn_completed,
                "what_if_part_present": self.part_present,
            }
        else:
            scores = {"what_if_turn_completed": self.turn_completed, "what_if_not_run": self.not_run}
        for key, attr, score in _PINNED_CHECKS:
            if key in self.asserted and score not in self.unscored:
                scores[score] = getattr(self, attr)
        return scores


# The checks published only when the fixture pins them: expectation key, field of WhatIfEvaluation, score.
_PINNED_CHECKS = (
    ("metric_id", "metric_correct", "what_if_metric_correct"),
    ("scenario_maql", "maql_correct", "what_if_maql_correct"),
    ("scenarios", "scenario_count_correct", "what_if_scenario_count_correct"),
    ("include_baseline", "baseline_correct", "what_if_baseline_correct"),
    ("expected_effect", "effect_correct", "what_if_effect_correct"),
    ("base_metric", "base_metric_correct", "what_if_base_metric_correct"),
    ("viz_attributes", "viz_attributes_correct", "what_if_viz_attributes_correct"),
    ("rubric", "rubric_passed", "what_if_rubric"),
    ("turns", "turns_correct", "what_if_turns_correct"),
)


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


def _shown_text(result: ChatResult) -> str:
    """An answer as the user sees it: the UI draws a whatIf part as a chart, it never shows its JSON."""
    parts = list(result.unhandled_parts or [])
    kept = [p for p in parts if not (isinstance(p, dict) and p.get("type") == "whatIf")]
    if len(kept) == len(parts):
        return render_answer_text(result)
    text = render_answer_text(result.model_copy(update={"unhandled_parts": kept}))
    return f"{text}\n\n{_CHART_NOTE}" if text else _CHART_NOTE


def _judge(judge: LLMJudge, rubric: str, question: str, transcript: list[tuple[str, str]]) -> JudgeVerdict:
    conversation = "\n\n".join(f"{role}: {text}" for role, text in transcript)
    try:
        return score_run(judge, input=question, expected_output=rubric, actual_output=conversation)
    except _judge_provider_errors() as exc:
        return JudgeVerdict(passed=False, reasoning="", error=f"{type(exc).__name__}: {exc}")


def _evaluate_run(
    create_args: dict | None,
    execute_result: dict | None,
    expected_output: dict,
    turn_completed: bool,
    disambiguated: bool = False,
    final_parts: list[dict] | None = None,
    tool_call_events: list[ToolCallEvent] | None = None,
    *,
    question: str = "",
    transcript: list[tuple[str, str]] | None = None,
    judge: LLMJudge | None = None,
    final_turn_events: list[ToolCallEvent] | None = None,
    turn_results: list[dict[str, Any]] | None = None,
) -> WhatIfEvaluation:
    """Score one run. ``transcript`` is the conversation the rubric is graded on, reasoning steps included.

    A conversation (an item with ``turns``) passes the pair of its last turn, ``final_turn_events``,
    the tool calls of that turn, and ``turn_results``, the checks of its earlier turns. A single
    question passes neither.
    """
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

    events = tool_call_events or []
    detail: dict[str, Any] = {}
    chart = _chart_fields(events, (create_args or {}).get("visualization_ref"))
    columns = _result_columns(execute_result, _has_baseline(create_args))

    expected_base = expected_output.get("base_metric")
    base_metric_correct = True
    if expected_base is not None:
        asserted.append("base_metric")
        base_metric_correct = _base_metric_correct(expected_base, chart, columns)
        detail["what_if_base_metric_correct"] = {
            "expected": expected_base,
            "actual": sorted(chart[0] if chart is not None else columns[0]),
        }

    expected_attributes = expected_output.get("viz_attributes")
    viz_attributes_correct = True
    if expected_attributes is not None:
        asserted.append("viz_attributes")
        viz_attributes_correct = _viz_attributes_correct(expected_attributes, chart, columns)
        detail["what_if_viz_attributes_correct"] = {
            "expected": expected_attributes,
            "actual": sorted(chart[1] if chart is not None and chart[1] is not None else columns[1]),
        }

    expect_scenario = expected_output.get("expect_scenario") is not False
    not_run = True
    if not expect_scenario:
        asserted.append("expect_scenario")
        # Any attempt counts, a rejected one or an execute of an unknown ref too: the agent set out to
        # model what it should have declined.
        # In a conversation only the last turn must decline: an earlier turn built the scenario it discusses.
        scope = final_turn_events if final_turn_events is not None else events
        attempted = (
            any(tc.function_name in ("create_what_if_scenario", "execute_what_if_scenario") for tc in scope)
            or create_args is not None
            or execute_result is not None
        )
        # A run whose chat failed before any complete answer proves no decline.
        not_run = turn_completed and not attempted
        detail["what_if_not_run"] = {"scenario_attempted": attempted, "answered": turn_completed}

    rubric_passed = True
    unscored: list[str] = []
    judge_error: str | None = None
    rubric = expected_output.get("rubric")
    if rubric is not None:
        asserted.append("rubric")
        if judge is None:
            rubric_passed = False
            unscored.append("what_if_rubric")
            judge_error = "no judge to grade the rubric"
        else:
            verdict = _judge(judge, rubric, question, transcript or [("User", question)])
            rubric_passed = verdict.passed and verdict.error is None
            if verdict.error is not None:
                unscored.append("what_if_rubric")
                judge_error = f"judge gave no verdict: {verdict.error}"
            else:
                detail["what_if_rubric"] = {"reasoning": verdict.reasoning}

    turns_correct = True
    if turn_results:
        asserted.append("turns")
        turns_correct = all(result["ok"] for result in turn_results)
        detail["what_if_turns_correct"] = {
            "first_failed_turn": next((r["turn"] for r in turn_results if not r["ok"]), None),
            "turns": turn_results,
        }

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
        base_metric_correct=base_metric_correct,
        viz_attributes_correct=viz_attributes_correct,
        expect_scenario=expect_scenario,
        not_run=not_run,
        rubric_passed=rubric_passed,
        turns_correct=turns_correct,
        unscored=tuple(unscored),
        judge_error=judge_error,
        behaviour_detail=detail,
    )


_SCENARIO_TOOLS = ("create_what_if_scenario", "execute_what_if_scenario")


def _turn_pair(prior: list[ToolCallEvent], turn: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """The spec and the execution of one turn of a conversation.

    The execution must run in this turn, or a turn that changed nothing would pass on an earlier
    turn's. Its spec is the one its ``scenario_ref`` names, which may come from an earlier turn. A
    turn that created a spec and ran none has that spec and no execution. A spec created after the
    turn's last execution does not replace the one that ran: the turn is scored on what it ran.
    """
    # The same test as _extract_what_if_calls: an execute without a result paired with nothing.
    ran = [i for i, tc in enumerate(turn) if tc.function_name == "execute_what_if_scenario" and tc.result]
    if ran:
        return _extract_what_if_calls(prior + turn[: ran[-1] + 1])
    create_args, _ = _extract_what_if_calls(turn)
    return create_args, None


def _turn_check(
    spec: dict, prior: list[ToolCallEvent], turn: list[ToolCallEvent], completed: bool, parts: list[dict]
) -> tuple[bool, dict[str, Any]]:
    """Whether one checked turn of a conversation did what its expectation states, and what failed."""
    if spec.get("expect_scenario") is False:
        attempted = any(tc.function_name in _SCENARIO_TOOLS for tc in turn)
        # A questionnaire renders as text, but it leaves the user's message unanswered.
        asked = any(isinstance(p, dict) and p.get("type") == "clarifyingQuestions" for p in parts)
        return completed and not attempted and not asked, {
            "answered": completed,
            "scenario_attempted": attempted,
            "asked_question": asked,
        }
    create_args, execute_result = _turn_pair(prior, turn)
    ev = _evaluate_run(create_args, execute_result, spec, completed, final_parts=parts, tool_call_events=prior + turn)
    failed = [name for name, ok in ev.strict_checks.items() if not ok]
    return not failed, {
        "failed": failed,
        "actual_adjustments": _adjustments(create_args),
        "actual_effects": _actual_effects(create_args, execute_result),
    }


@dataclass(frozen=True)
class _PlannedTurn:
    """One user turn of a conversation item: its message, what is checked after it, and how it is run."""

    message: str
    # The expectation checked right after this turn. None for the last turn, which the item's own
    # keys check; validation gives every other turn one.
    expected: dict | None
    # Whether the turn waits for a scenario: the simulated user answers its questions until one runs.
    waits: bool
    # The fields the simulated user answers this turn's questions from.
    hints: dict


def _conversation_plan(question: str, expected_output: dict) -> list[_PlannedTurn]:
    """The turns of a conversation item: the question with ``first_turn``, then each of ``turns``."""
    entries: list[dict] = [{"message": question, "expected": expected_output.get("first_turn")}]
    entries += [{"message": entry} if isinstance(entry, str) else entry for entry in expected_output["turns"]]
    plan: list[_PlannedTurn] = []
    for index, entry in enumerate(entries):
        last = index == len(entries) - 1
        expected = None if last else entry.get("expected")
        checked = expected_output if last else (expected or {})
        plan.append(_PlannedTurn(entry["message"], expected, checked.get("expect_scenario") is not False, checked))
    return plan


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

    An item with ``expect_scenario: false`` ends at the agent's first answer instead: a
    simulated reply would steer the agent into the scenario it should decline. An item with
    ``turns`` sends each turn in order, with the same clarification loop inside a turn that
    waits for a scenario; a turn that broke off ends the conversation.

    Raises:
        ValueError: ``k`` or ``max_iterations`` is below 1, or the expectation is unusable.
        ImportError, OSError: the item has a rubric and its LLM judge cannot be built.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    if max_iterations < 1:
        raise ValueError(f"max_iterations must be >= 1, got {max_iterations}")
    _validate_expectation(expected_output)
    expect_scenario = expected_output.get("expect_scenario") is not False
    # Built before the first request: a missing judge is a setup error, not one to find after every run.
    judge = (
        LLMJudge(_RUBRIC_STEPS, model=os.environ.get(JUDGE_MODEL_ENV_VAR, "").strip() or _RUBRIC_JUDGE_MODEL)
        if expected_output.get("rubric") is not None
        else None
    )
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
        # What the rubric is graded on. The reasoning steps are in it: the user sees them stream.
        transcript: list[tuple[str, str]] = [("User", question)]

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
            except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                _log.warning("What-if send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    final_parts = list(partial.unhandled_parts or [])
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    transcript.extend(("Assistant (reasoning)", step) for step in partial.reasoning_steps or [])
                    # What the user saw before the stream broke is part of what the rubric grades.
                    if partial.text_response or partial.unhandled_parts:
                        transcript.append(("Assistant", _shown_text(partial)))
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                    create_args, execute_result = _extract_what_if_calls(all_tool_call_events)
                turn_completed = False
                exit_reason = chat_failure_exit(exc)
                break
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            transcript.extend(("Assistant (reasoning)", step) for step in chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            final_parts = list(chat_result.unhandled_parts or [])
            _accumulate(chat_result)
            # Over every turn so far, not just this one: the agent may build the spec on
            # one turn and execute it on the next, and reading a single turn would drop the
            # scenario the execution actually ran.
            create_args, execute_result = _extract_what_if_calls(all_tool_call_events)
            response_text = render_answer_text(chat_result)
            if response_text:
                transcript.append(("Assistant", _shown_text(chat_result)))
            turn_completed = chat_result.stream_ended and bool(response_text)
            if execute_result is not None:
                # The turn that ran the scenario, not an earlier disambiguation turn.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if not response_text:
                exit_reason = LoopExit.AGENT_SILENT
                break
            if not expect_scenario:
                # The answer without a scenario is the goal; a simulated reply would steer it to one.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.STOPPED_EARLY
                break
            if iteration >= max_iterations - 1:
                break
            try:
                current_question = generate_simulated_what_if_response(response_text, expected_output)
                transcript.append(("User", current_question))
                disambiguated = True
            except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                _log.warning("Simulated what-if user reply failed for conversation %s: %s", conv_id, exc)
                exit_reason = LoopExit.SIMULATED_USER_FAILED
                break

        # Before the scoring: a rubric's judge call is not part of the conversation.
        run_latency_s = time.monotonic() - run_started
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
                question=question,
                transcript=transcript,
                judge=judge,
            ),
            actual_create_args=create_args,
            actual_execute_result=execute_result,
            exit_reason=exit_reason,
            turn_wall_clock_sec=turn_wall_clock_sec,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=run_latency_s,
        )

    def _run_turns(conv_id: str) -> WhatIfRunResult:
        plan = _conversation_plan(question, expected_output)
        reasoning_steps: list[str] = []
        response_id: str | None = None
        all_tool_call_events: list[ToolCallEvent] = []
        all_reasoning_step_events: list[ReasoningStepEvent] = []
        turn_offset = 0.0
        tool_index_offset = 0
        reasoning_index_offset = 0
        transcript: list[tuple[str, str]] = []
        # The tool calls, the completion and the last answer's parts of each turn that ran, in order.
        turn_events: list[list[ToolCallEvent]] = []
        turn_completed: list[bool] = []
        turn_parts: list[list[dict]] = []
        disambiguated = False
        turn_wall_clock_sec: float | None = None
        exit_reason = LoopExit.SUCCESS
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
            events: list[ToolCallEvent] = []
            parts: list[dict] = []
            current = turn.message
            completed = False
            stopped = False
            for reply in range(replies_per_turn + 1):
                transcript.append(("User", current))
                # The answer of this reply only: a failed reply must not show an earlier reply's part.
                parts = []
                try:
                    chat_result = client.send_message(conv_id, current)
                except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                    _log.warning("What-if send_message failed for conversation %s: %s", conv_id, exc)
                    partial = getattr(exc, "partial_result", None)
                    if partial is not None:
                        parts = list(partial.unhandled_parts or [])
                        reasoning_steps.extend(partial.reasoning_steps or [])
                        transcript.extend(("Assistant (reasoning)", step) for step in partial.reasoning_steps or [])
                        if partial.text_response or partial.unhandled_parts:
                            transcript.append(("Assistant", _shown_text(partial)))
                        response_id = partial.response_id or response_id
                        _accumulate(partial)
                        events.extend(partial.tool_call_events or [])
                        if any(tc.function_name == "execute_what_if_scenario" and tc.result for tc in events):
                            turn_wall_clock_sec = partial.turn_wall_clock_sec
                    completed = False
                    stopped = True
                    exit_reason = chat_failure_exit(exc)
                    break
                reasoning_steps.extend(chat_result.reasoning_steps or [])
                transcript.extend(("Assistant (reasoning)", step) for step in chat_result.reasoning_steps or [])
                response_id = chat_result.response_id or response_id
                parts = list(chat_result.unhandled_parts or [])
                _accumulate(chat_result)
                events.extend(chat_result.tool_call_events or [])
                answer = render_answer_text(chat_result)
                if answer:
                    transcript.append(("Assistant", _shown_text(chat_result)))
                completed = chat_result.stream_ended and bool(answer)
                ran = any(tc.function_name == "execute_what_if_scenario" and tc.result for tc in events)
                if ran:
                    # The turn that ran the scenario, not a later clarification or recommendation turn.
                    turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                if not answer:
                    exit_reason = LoopExit.AGENT_SILENT
                elif not chat_result.stream_ended:
                    exit_reason = LoopExit.TURN_INCOMPLETE
                elif not turn.waits and turn is plan[-1]:
                    # A last turn that must answer without a scenario: any follow-up would press for one.
                    turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                    exit_reason = LoopExit.STOPPED_EARLY
                # A reply cut off before the stream ended is not one to answer: the turn ends incomplete.
                if ran or not turn.waits or not answer or not chat_result.stream_ended:
                    break
                if reply == replies_per_turn:
                    # An earlier turn that ran out of replies fails its own check, and the conversation goes on.
                    if turn is plan[-1]:
                        exit_reason = LoopExit.BUDGET_EXHAUSTED
                    break
                try:
                    current = generate_simulated_what_if_response(answer, turn.hints)
                    disambiguated = True
                except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                    _log.warning("Simulated what-if user reply failed for conversation %s: %s", conv_id, exc)
                    stopped = True
                    exit_reason = LoopExit.SIMULATED_USER_FAILED
                    break
            turn_events.append(events)
            turn_completed.append(completed)
            turn_parts.append(parts)
            # A later turn builds on this one, so a turn that broke off ends the conversation.
            if stopped or not completed:
                break

        reached_last = len(turn_events) == len(plan)
        if reached_last:
            prior = [tc for events in turn_events[:-1] for tc in events]
            create_args, execute_result = _turn_pair(prior, turn_events[-1])
        else:
            create_args, execute_result = None, None
        turn_results: list[dict[str, Any]] = []
        for index, turn in enumerate(plan[:-1]):
            if index < len(turn_events):
                before = [tc for events in turn_events[:index] for tc in events]
                ok, turn_detail = _turn_check(
                    turn.expected or {}, before, turn_events[index], turn_completed[index], turn_parts[index]
                )
            else:
                ok, turn_detail = False, {"reached": False}
            turn_results.append({"turn": index + 1, "message": turn.message, "ok": ok, **turn_detail})

        # Before the scoring: a rubric's judge call is not part of the conversation.
        run_latency_s = time.monotonic() - run_started
        return WhatIfRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                create_args,
                execute_result,
                expected_output,
                reached_last and turn_completed[-1],
                disambiguated,
                final_parts=turn_parts[-1] if reached_last else [],
                tool_call_events=all_tool_call_events,
                question=question,
                transcript=transcript,
                judge=judge,
                final_turn_events=turn_events[-1] if reached_last else [],
                turn_results=turn_results,
            ),
            actual_create_args=create_args,
            actual_execute_result=execute_result,
            exit_reason=exit_reason,
            turn_wall_clock_sec=turn_wall_clock_sec,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=run_latency_s,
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
    # A run the judge graded beats one it left without a verdict, whatever their check counts: the
    # item reports a run whose every check was graded.
    best = max(
        run_results,
        key=lambda r: (
            r.evaluation.strict_pass,
            not r.evaluation.unscored,
            sum(r.evaluation.strict_checks.values()),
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
    # Every boolean here counts in ItemReport.quality_score: the pinned strict checks, minus an unscored
    # rubric, and disambiguated. A declined item ends before any simulated reply, so it reports none.
    checks = {name: ok for name, ok in ev.strict_checks.items() if not (name == "rubric" and ev.unscored)}
    if "rubric" not in ev.asserted:
        checks.pop("rubric", None)
    for key, name in (
        ("base_metric", "base_metric_correct"),
        ("viz_attributes", "viz_attributes_correct"),
        ("turns", "turns_correct"),
    ):
        if key not in ev.asserted:
            checks.pop(name, None)
    return agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        **checks,
        # Which checks the fixture pinned -- without it a run that verified nothing
        # reads the same as one where everything matched.
        asserted=ev.asserted,
        **({"disambiguated": ev.disambiguated} if ev.expect_scenario or ev.disambiguated else {}),
        **({"behaviour_detail": ev.behaviour_detail} if ev.behaviour_detail else {}),
        **({"judge_error": ev.judge_error} if ev.judge_error else {}),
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


def _harness_error_of(run: WhatIfRunResult) -> str | None:
    """The judge failure, only when it is what left the run without a verdict.

    A run that failed a check the harness did grade is a FAIL whatever the rubric would have said.
    """
    ev = run.evaluation
    if not ev.judge_error:
        return None
    graded = [ok for name, ok in ev.strict_checks.items() if name != "rubric"]
    return ev.judge_error if all(graded) else None


def _failed_checks(run: WhatIfRunResult) -> list[dict]:
    """The checks this run failed, by name. What the agent sent is in the run's detail."""
    ev = run.evaluation
    # A rubric the judge could not grade failed no check: the run's ERROR label says why.
    return failed_checks_from(
        {name: ok for name, ok in ev.strict_checks.items() if not (name == "rubric" and ev.unscored)}
    )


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
                strict_checks = ev.scores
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
            f"({', '.join(f'{name}={ok}' for name, ok in ev.strict_checks.items())}). "
            + (f"Behaviour checks: {ev.behaviour_detail}. " if ev.behaviour_detail else "")
            + (f"Judge error: {ev.judge_error}. " if ev.judge_error else "")
            + f"Actual effects: {detail['actual_effects']}. "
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
