# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic anomaly-detection skill evaluation runner.

The skill is a single tool over a chart the agent builds first:

    create_adhoc_visualization(...)                     a measure over a time dimension
    execute_anomaly_detection(visualization_ref, max_points)

The tool's parameters say nothing about *what* to look for. What is assertable is the chart the
detection ran on: the measure and the time granularity are the whole of the question "did it look
at the right series", and getting either wrong makes the result meaningless however well the
detection itself performed. The chart's AAC config carries the rest of the request:

    config.anomaly_detection_enabled      the chart draws the anomalies (anomaly_enabled, always scored)
    config.anomaly_detection_sensitivity  low, medium or high; an unset value is medium

Granularity is resolved with the tool's own token map and in its own order -- field tokens
first, then a relative date filter's granularity -- so the evaluation reads the chart the
way the service does. It differs only in which token wins inside a single reference, and
only where the service itself is not deterministic: see ``_granularity_from``.

The detection is scored on the chart its ``visualization_ref`` names, so a plain chart the agent draws
afterwards to explain an anomaly does not replace it. A later chart that draws anomalies with no
successful detection on it does, and the run is scored on that chart with no detection result.

The behaviour keys are opt-in, and each adds one score:

- ``sensitivity``: the detected chart asks for that sensitivity (``anomaly_sensitivity_correct``).
- ``flagged_periods``: the periods the detection flagged, as the tool returns them, e.g. ``2023-02``
  (``anomaly_flagged_periods_correct``). Whether a series has anomalies is a property of its data, so
  pin it only on a workspace whose data does not change. It is the check that shows which sensitivity
  the detection ran at: the config holds the asked value whatever the tool sent.
- ``filters``: attribute and absolute date filters the detected chart must carry
  (``anomaly_filters_correct``).
- ``expect_detection: false``: the agent must answer without a detection (``anomaly_not_run``). The run
  ends at its first answer, a ``rubric`` says what the answer must say, and the detection checks are not
  scored. A chart with anomaly detection enabled counts as a detection shown.
- ``expect_clarification``: ``true`` -- the first reply asks a question and runs no detection
  (``anomaly_clarified``); ``false`` -- the first turn runs the detection (``anomaly_first_turn``).
- ``rubric``: an LLM judge grades the conversation against it (``anomaly_rubric``). The judge is
  ``GD_EVAL_JUDGE_MODEL`` when set, else gpt-5.2.
- ``check_answer: true``: the answer names a flagged point, by its value or by its period
  (``anomaly_answer_grounded``). Periods are read in English.
- ``turns``: the item is a conversation, as in ``agentic_forecasting``: the question is the first turn,
  ``first_turn`` checks it, each entry is a later one, and the item's own keys check the last one
  (``anomaly_turns_correct``).
- ``period`` and ``user_hint`` only tell the simulated user what to answer.
"""

from __future__ import annotations

import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from gooddata_eval.core.agentic._clarification import read_first_reply
from gooddata_eval.core.agentic._conversation_context import asks_in_text
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._failure_message import failed_checks_from
from gooddata_eval.core.agentic._forecast_answer import _agrees, answer_numbers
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
    _RUBRIC_JUDGE_MODEL,
    _RUBRIC_STEPS,
    _chart_filters,
    _filters_met,
    _judge,
    _rejected,
    _string_or_list,
    _validate_filters,
)
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient
from gooddata_eval.core.config import JUDGE_MODEL_ENV_VAR, ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import LLMJudge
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
# Observed live, the agent completes this in one turn (search, build, detect). The budget
# is disambiguation headroom for questions that name an ambiguous measure.
_DEFAULT_MAX_ITERATIONS = 4

# Copied verbatim from gen-ai's own token map, so a chart this scores as monthly is the one
# the tool analysed monthly. Note there is deliberately no "date" key: `label/process_date`
# with no granularity suffix matches nothing, and the tool then refuses the call rather than
# guessing daily -- an evaluator that guessed instead would score a granularity the service
# never used. "week_us" is unreachable through tokenization (it splits into "week" and "us")
# but is kept so this stays a copy rather than an edit.
_TOKEN_TO_GRANULARITY = {
    "hour": "HOUR",
    "day": "DAY",
    "week": "WEEK",
    "week_us": "WEEK",
    "month": "MONTH",
    "quarter": "QUARTER",
    "year": "YEAR",
}
_GRANULARITIES = ("HOUR", "DAY", "WEEK", "MONTH", "QUARTER", "YEAR")
# The values of config.anomaly_detection_sensitivity. An unset value runs at medium.
_SENSITIVITIES = ("low", "medium", "high")
# The anomaly keys of the chart config besides the switch, as gen-ai's _ANOMALY_KEYS lists them.
_ANOMALY_SETTINGS = ("anomaly_detection_sensitivity", "anomaly_detection_size", "anomaly_detection_color")
# How the tool writes a flagged period at each granularity: 2023, 2023-3 (Q3), 2023-02, 2022-08 (week 8),
# 2024-10-07, 2024-10-07 14 (14:00).
_TOOL_PERIODS = {
    "YEAR": re.compile(r"\d{4}"),
    "QUARTER": re.compile(r"\d{4}-[1-4]"),
    "MONTH": re.compile(r"\d{4}-(?:0[1-9]|1[0-2])"),
    "WEEK": re.compile(r"\d{4}-(?:0[1-9]|[1-4]\d|5[0-3])"),
    "DAY": re.compile(r"\d{4}-\d{2}-\d{2}"),
    "HOUR": re.compile(r"\d{4}-\d{2}-\d{2} (?:[01]\d|2[0-3])"),
}
_DEFAULT_SENSITIVITY = "medium"

# What the detected chart and its result must be.
_CONTENT_KEYS = frozenset({"metric", "granularity", "sensitivity", "flagged_periods"})
# What only the simulated user reads.
_HINT_KEYS = frozenset({"period", "user_hint"})
_BEHAVIOUR_KEYS = frozenset(
    {"filters", "expect_detection", "expect_clarification", "rubric", "check_answer", "turns", "first_turn"}
)
_KNOWN_KEYS = _CONTENT_KEYS | _HINT_KEYS | _BEHAVIOUR_KEYS
# What expect_detection: false leaves nothing to check on.
_DETECTION_ONLY_KEYS = _CONTENT_KEYS | {"filters", "check_answer", "expect_clarification", "period"}
# What the expectation of one turn of a conversation may state.
_TURN_KEYS = frozenset({"metric", "granularity", "expect_detection"})
_TURN_ENTRY_KEYS = frozenset({"message", "expected"})
# The pinned content checks: expectation key, field of AnomalyEvaluation, published score.
_CONTENT_CHECKS = (
    ("metric", "metric_correct", "anomaly_metric_correct"),
    ("granularity", "granularity_correct", "anomaly_granularity_correct"),
    ("sensitivity", "sensitivity_correct", "anomaly_sensitivity_correct"),
    ("flagged_periods", "flagged_periods_correct", "anomaly_flagged_periods_correct"),
)
# The pinned behaviour checks, in the same shape. expect_clarification has a score per value.
_BEHAVIOUR_CHECKS = (
    ("filters", "filters_correct", "anomaly_filters_correct"),
    ("rubric", "rubric_passed", "anomaly_rubric"),
    ("check_answer", "answer_grounded", "anomaly_answer_grounded"),
    ("turns", "turns_correct", "anomaly_turns_correct"),
)
_CLARIFICATION_SCORE = {True: "anomaly_clarified", False: "anomaly_first_turn"}
_MONTH_NAMES = (
    ("january", "jan"),
    ("february", "feb"),
    ("march", "mar"),
    ("april", "apr"),
    ("may",),
    ("june", "jun"),
    ("july", "jul"),
    ("august", "aug"),
    ("september", "sept", "sep"),
    ("october", "oct"),
    ("november", "nov"),
    ("december", "dec"),
)
_ISO_PERIOD = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?")


def _is_tool_period(period: str, granularity: object) -> bool:
    """Whether the tool writes a flagged period of this granularity exactly so, a real calendar day included."""
    pattern = _TOOL_PERIODS.get(str(granularity).upper())
    if pattern is None or not pattern.fullmatch(period):
        return False
    if len(period) >= 10:
        try:
            date.fromisoformat(period[:10])
        except ValueError:
            return False
    return True


def _validate_content(spec: dict, where: str) -> None:
    metric = spec.get("metric")
    if metric is not None:
        for uri in _string_or_list("metric", metric):
            if not uri.startswith(("metric/", "fact/")):
                raise ValueError(f"{where}: metric must be a metric/<id> or fact/<id> reference, got {uri!r}")
    granularity = spec.get("granularity")
    if granularity is not None and (not isinstance(granularity, str) or granularity.upper() not in _GRANULARITIES):
        raise ValueError(f"{where}: granularity must be one of {list(_GRANULARITIES)}, got {granularity!r}")


def _validate_turn_expectation(spec: object, where: str) -> None:
    if not isinstance(spec, dict) or not spec:
        raise ValueError(f"{where} must be a non-empty object, got {spec!r}")
    if unknown := sorted(set(spec) - _TURN_KEYS):
        raise ValueError(f"{where} has unknown keys {unknown}; a turn may state only {sorted(_TURN_KEYS)}")
    flag = spec.get("expect_detection")
    if flag is not None and not isinstance(flag, bool):
        raise ValueError(f"{where}.expect_detection must be true or false, got {flag!r}")
    if flag is False and (pinned := sorted(key for key in _TURN_KEYS - {"expect_detection"} if spec.get(key))):
        raise ValueError(f"{where} expects no detection, so it cannot pin {pinned}")
    _validate_content(spec, where)


def _validate_turns(expected_output: dict) -> None:
    turns = expected_output.get("turns")
    if turns is None:
        if expected_output.get("first_turn") is not None:
            raise ValueError("first_turn checks the first turn of a conversation, so turns must be set too")
        return
    if not isinstance(turns, list) or not turns:
        raise ValueError(f"turns must be a non-empty list of messages, got {turns!r}")
    if expected_output.get("expect_clarification") is not None:
        raise ValueError("expect_clarification reads the reply to a single question; a conversation uses first_turn")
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
    # message would then answer it, and the conversation would pass on a detection no turn asked for.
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

    Every check is opt-in, so a misspelt key (``granularty``) or a value of the wrong type would
    otherwise assert nothing and read green. A ``None`` value is the same as an absent key.

    Raises:
        ValueError: the expectation is unusable.
    """
    if not isinstance(expected_output, dict):
        raise ValueError(f"expected_output must be an object, got {expected_output!r}")
    # test_kind routes the item to this evaluator (langfuse_source._infer_test_kind) and stays in it.
    if unknown := sorted(set(expected_output) - _KNOWN_KEYS - {"test_kind"}):
        raise ValueError(f"expected_output has unknown keys {unknown}; known keys are {sorted(_KNOWN_KEYS)}")

    _validate_content(expected_output, "expected_output")
    sensitivity = expected_output.get("sensitivity")
    if sensitivity is not None and (not isinstance(sensitivity, str) or sensitivity.lower() not in _SENSITIVITIES):
        raise ValueError(f"sensitivity must be one of {list(_SENSITIVITIES)}, got {sensitivity!r}")
    periods = expected_output.get("flagged_periods")
    if periods is not None:
        # A week and a month are both written 2022-08: only the granularity says which one the item means.
        if expected_output.get("granularity") is None:
            raise ValueError("flagged_periods needs granularity: a week and a month are both written 2022-08")
        if not isinstance(periods, list) or not all(
            isinstance(p, str) and _is_tool_period(p, expected_output.get("granularity")) for p in periods
        ):
            raise ValueError(
                f"flagged_periods must be a list of periods as the tool writes them at the item's granularity (YEAR "
                f"2023, QUARTER 2023-3, MONTH 2023-02, WEEK 2022-08, DAY 2024-10-07, HOUR 2024-10-07 14), may be "
                f"empty, got {periods!r}"
            )
    for key in ("period", "user_hint", "rubric"):
        value = expected_output.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{key} must be a non-empty string, got {value!r}")
    for key in ("expect_detection", "expect_clarification", "check_answer"):
        value = expected_output.get(key)
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false, got {value!r}")
    if expected_output.get("check_answer") is True and periods == []:
        raise ValueError("check_answer needs a flagged point to name, and flagged_periods says there is none")
    if expected_output.get("filters") is not None:
        _validate_filters(expected_output["filters"])

    if expected_output.get("expect_detection") is False:
        # check_answer: false pins nothing.
        pinned = sorted(
            key
            for key in _DETECTION_ONLY_KEYS
            if expected_output.get(key) is not None and not (key == "check_answer" and expected_output[key] is False)
        )
        if pinned:
            raise ValueError(f"expect_detection: false checks that no detection ran, so it cannot pin {pinned}")
        # The run ends at the first answer, and a clarifying question runs no detection either: only a
        # rubric tells an answer that explains from a question asked on the way to a detection.
        if expected_output.get("rubric") is None:
            raise ValueError("expect_detection: false needs a rubric stating what the answer must say instead")
    _validate_turns(expected_output)


def _first_metric(metric: object) -> object:
    """The metric the simulated user names: the first one when several are accepted."""
    return metric[0] if isinstance(metric, list) and metric else metric


def _build_clarification_prompt(agent_message: str, expected_output: dict) -> str:
    """The simulated-user reply, mentioning only the hints the fixture actually supplies.

    When several metrics are accepted, the user names the first: given the whole list, the agent built
    a chart of every metric in it, which the tool refuses.
    """
    hints: list[str] = []
    metric = _first_metric(expected_output.get("metric"))
    if metric:
        hints.append(f"the measure to analyse is {metric}")
    granularity = expected_output.get("granularity")
    if granularity:
        hints.append(f"the time granularity is {granularity}")
    period = expected_output.get("period")
    if period:
        hints.append(f"the period to cover is {period}")
    sensitivity = expected_output.get("sensitivity")
    if sensitivity:
        hints.append(f"the sensitivity is {sensitivity}")
    user_hint = expected_output.get("user_hint")
    if user_hint:
        hints.append(user_hint)
    reference = "; ".join(hints)
    return (
        f"You are simulating a user in a conversation with a BI assistant that detects anomalies "
        f"in a metric over time. The assistant asked: '{agent_message}'. "
        + (f"For reference, {reference}. " if reference else "")
        + "Reply briefly as the user, answering whichever of those the assistant actually asked about."
    )


def generate_simulated_anomaly_response(agent_message: str, expected_output: dict) -> str:
    """Generate a user reply to keep the anomaly conversation going (gpt-4o-mini).

    Always OpenAI regardless of the workspace's own model: harness plumbing, not the system
    under test.
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("openai package is required for generate_simulated_anomaly_response") from exc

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


def _chart_of(tc: ToolCallEvent) -> dict:
    args = tc.parsed_arguments() or {}
    viz = args.get("visualization") if isinstance(args, dict) else None
    return viz if isinstance(viz, dict) else args if isinstance(args, dict) else {}


def _detected_pair(prior: list[ToolCallEvent], turn: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """The (chart, execute result) of the detection the user sees after ``turn``.

    That is the last successful detection in ``turn``, else its last attempt. Its chart is the one the
    detection's ``visualization_ref`` names, which may come from ``prior`` turns; without a known ref it
    is the last chart drawn before the detection. A plain chart drawn after the detection does not
    replace it: the agent may draw one to explain an anomaly. A chart that draws anomalies does, with no
    result: no detection ran on what the user sees. Charts the tool rejected are never drawn. Without a
    detection, the chart is the last one ``turn`` drew (with no ``prior``, the last one of the run).
    """
    by_ref: dict[str, dict] = {}
    latest: dict | None = None
    latest_key: object = None
    latest_in_turn: dict | None = None
    # The anomaly charts of this turn that no detection ran on, by ref: (event index, chart).
    unsettled: dict[object, tuple[int, dict]] = {}
    succeeded: tuple[int, dict | None, dict] | None = None
    attempted: tuple[int, dict | None, dict] | None = None
    events = prior + turn
    for index, tc in enumerate(events):
        in_turn = index >= len(prior)
        if tc.function_name == "create_adhoc_visualization":
            if _rejected(tc):
                continue
            chart = _chart_of(tc)
            created = tc.parsed_result() if tc.result else None
            ref = created.get("ref") if isinstance(created, dict) else None
            latest_key = ref if isinstance(ref, str) else object()
            if isinstance(ref, str):
                by_ref[ref] = chart
            latest = chart
            if in_turn:
                latest_in_turn = chart
                if _draws_anomalies(chart):
                    unsettled[latest_key] = (index, chart)
        elif tc.function_name == "execute_anomaly_detection" and tc.result and in_turn:
            args = tc.parsed_arguments() or {}
            ref = args.get("visualization_ref") if isinstance(args, dict) else None
            known = isinstance(ref, str) and ref in by_ref
            chart = by_ref[ref] if known else latest
            result = tc.parsed_result()
            attempted = (index, chart, result if isinstance(result, dict) else {})
            if _succeeded(result):
                # A refused detection leaves the chart drawing anomalies that no detection computed.
                unsettled.pop(ref if known else latest_key, None)
                succeeded = attempted
    detected = succeeded or attempted
    if detected is None:
        return (latest_in_turn if prior else latest), None
    after = [chart for index, chart in unsettled.values() if index > detected[0]]
    if after:
        return after[-1], None
    return detected[1], detected[2]


def _extract_anomaly_calls(tool_call_events: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """Return (visualization_args, execute_result) of the run's last detection; see ``_detected_pair``."""
    return _detected_pair([], tool_call_events)


def _anomaly_config(viz_args: dict | None) -> dict:
    config = (viz_args or {}).get("config")
    return config if isinstance(config, dict) else {}


def _draws_anomalies(chart: dict | None) -> bool:
    """Whether the chart draws anomalies, by gen-ai's ``_turns_on`` in ``create_adhoc_visualization``.

    The switch turns them on, and so does any other anomaly key that is set, unless the switch is false:
    ``execute_anomaly_detection`` does not run on such a chart.
    """
    config = _anomaly_config(chart)
    switch = config.get("anomaly_detection_enabled")
    settings = (config.get(key) for key in _ANOMALY_SETTINGS)
    return switch is True or (switch is not False and any(value is not None for value in settings))


def _detection_shown(events: list[ToolCallEvent]) -> dict[str, bool]:
    """Whether the events show the user a detection: one ran, or a chart draws anomalies."""
    ran = _detection_succeeded(events)
    drawn = any(
        tc.function_name == "create_adhoc_visualization" and not _rejected(tc) and _draws_anomalies(_chart_of(tc))
        for tc in events
    )
    return {"detection_ran": ran, "chart_draws_anomalies": drawn}


def _last_chart_draws_anomalies(events: list[ToolCallEvent]) -> bool:
    """Whether the last chart the tool accepted draws anomalies."""
    charts = [_chart_of(tc) for tc in events if tc.function_name == "create_adhoc_visualization" and not _rejected(tc)]
    return bool(charts) and _draws_anomalies(charts[-1])


def _detection_succeeded(events: list[ToolCallEvent]) -> bool:
    return any(
        tc.function_name == "execute_anomaly_detection" and tc.result and _succeeded(tc.parsed_result())
        for tc in events
    )


def _succeeded(result: object) -> bool:
    return isinstance(result, dict) and result.get("success") is True


def _granularity_from(value: str) -> str | None:
    """The granularity a field reference names, taking the LAST recognised token.

    gen-ai tokenizes the same string into a *set* and returns the first match it iterates,
    which is stable for a reference naming one granularity -- the normal case, including
    every date label in the eval workspace. It is not stable for a reference naming two,
    e.g. a snake_case ``first_day_quarter.month`` whose tokens contain "day", "quarter" and
    "month": there the service's answer depends on set iteration order. Reading the last
    token instead takes the suffix, which is what a dotted label means, and is
    deterministic either way -- a scorer must not be a coin flip even where the thing it
    scores is one.
    """
    parts = [part for part in re.split(r"[^a-zA-Z0-9]+", value.lower()) if part]
    for part in reversed(parts):
        if part in _TOKEN_TO_GRANULARITY:
            return _TOKEN_TO_GRANULARITY[part]
    return None


def _metric_uris(viz_args: dict | None) -> set[str]:
    """The metric URIs the chart measures, resolved through its field aliases.

    Reads raw tool-call arguments rather than a parsed CreatedVisualization, so a field may
    be a bare URI string as well as an object.
    """
    query = (viz_args or {}).get("query")
    fields = query.get("fields") if isinstance(query, dict) else None
    if not isinstance(fields, dict):
        return set()
    uris: set[str] = set()
    for alias in (viz_args or {}).get("metrics") or list(fields):
        name = alias.get("field") if isinstance(alias, dict) else alias
        field_def = fields.get(name)
        if isinstance(field_def, dict) and field_def.get("using"):
            uris.add(str(field_def["using"]))
        elif isinstance(field_def, str):
            uris.add(field_def)
    return {u for u in uris if u.startswith(("metric/", "fact/"))}


def _inferred_granularity(viz_args: dict | None) -> str | None:
    """The granularity the detection tool would read off this chart.

    Follows gen-ai's own resolution ORDER -- field ``using``/``title`` tokens first, then a
    relative date filter's ``granularity`` -- so a chart scored here as monthly is the one
    the service analysed monthly. Within a single reference it differs on purpose; see
    ``_granularity_from``.
    """
    query = (viz_args or {}).get("query")
    if not isinstance(query, dict):
        return None

    fields = query.get("fields")
    if isinstance(fields, dict):
        for field_def in fields.values():
            if isinstance(field_def, dict):
                reference = f"{field_def.get('using') or ''} {field_def.get('title') or ''}"
            elif isinstance(field_def, str):
                reference = field_def
            else:
                continue
            granularity = _granularity_from(reference)
            if granularity is not None:
                return granularity

    filter_by = query.get("filter_by")
    if isinstance(filter_by, dict):
        for filter_def in filter_by.values():
            if not isinstance(filter_def, dict) or filter_def.get("type") != "date_filter":
                continue
            granularity = _granularity_from(str(filter_def.get("granularity", "")))
            if granularity is not None:
                return granularity
    return None


def _point_count(execute_result: dict | None) -> int | None:
    data = (execute_result or {}).get("data")
    if not isinstance(data, dict):
        return None
    count = data.get("point_count")
    return count if isinstance(count, int) else None


def _flagged_periods(execute_result: dict | None) -> list[str]:
    """The periods the detection flagged, as the tool's ``data.attribute`` lists them."""
    data = (execute_result or {}).get("data")
    periods = data.get("attribute") if isinstance(data, dict) else None
    return [str(period) for period in periods] if isinstance(periods, list) else []


def _flagged_values(execute_result: dict | None) -> list[float]:
    data = (execute_result or {}).get("data")
    series = data.get("values") if isinstance(data, dict) else None
    columns = [column for column in series.values() if isinstance(column, list)] if isinstance(series, dict) else []
    return [
        float(value)
        for column in columns
        for value in column
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    ]


def _period_pattern(period: str, granularity: str | None) -> re.Pattern[str] | None:
    """How an English answer writes a flagged period of the detection's granularity.

    The tool writes a month as ``2023-02``, a day as ``2023-02-03``, a week as ``2022-08`` (week 8) and a
    quarter as ``2022-3``. A month is also ``February 2023`` or ``Feb 2023``, a day ``Feb 3, 2023`` or ``Feb 3``, a week
    ``week 8 of 2022`` or ``2022-W08``, a quarter ``Q3 2022``. A year names nothing: a bare year in an answer
    is not a claim that it stands out, so only its value grounds it.
    """
    literal = rf"(?<![\w-]){re.escape(period)}(?![\w-])"
    match = _ISO_PERIOD.fullmatch(period)
    if granularity == "YEAR":
        return None
    if granularity == "WEEK" and match and match.group(3) is None:
        year, week = match.group(1), str(int(match.group(2)))
        written = (
            rf"\bweek\s+0?{week}\b,?\s*(?:of\s+)?{year}\b|\b{year}\s*-?\s*W0?{week}\b|\bW0?{week}\s*(?:of\s+)?{year}\b"
        )
        return re.compile(f"{literal}|{written}", re.IGNORECASE)
    if granularity == "QUARTER":
        quarter = re.fullmatch(r"(\d{4})-Q?([1-4])", period)
        if quarter is None:
            return re.compile(literal, re.IGNORECASE)
        year, number = quarter.groups()
        written = rf"\bQ{number}\s*(?:of\s+)?{year}\b|\b{year}\s*-?\s*Q{number}\b"
        return re.compile(f"{literal}|{written}", re.IGNORECASE)
    if granularity not in ("MONTH", "DAY", None) or not match or not 1 <= int(match.group(2)) <= 12:
        return re.compile(literal, re.IGNORECASE)
    year, month, day = match.group(1), int(match.group(2)), match.group(3)
    names = "|".join(_MONTH_NAMES[month - 1])
    if day is None:
        written = rf"\b(?:{names})\.?,?\s+(?:of\s+)?{year}\b"
    else:
        # A day may leave its year out: a daily series rarely spans the same day of two years, and the
        # agent lists "October 7, October 23, November 1" for a question about Q4 2024.
        d = str(int(day))
        written = (
            rf"\b(?:{names})\.?\s+0?{d}(?:st|nd|rd|th)?\b(?![.,]?\d)(?:,?\s+{year}\b|(?!\.?,?\s+\d{{4}}\b))"
            rf"|(?<![\d.,])0?{d}\.?\s+(?:{names})\b\.?(?:,?\s+{year}\b|(?!\.?,?\s+\d{{4}}\b))"
        )
    return re.compile(f"{literal}|{written}", re.IGNORECASE)


_MONTH_WORD = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?"
    r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_YEAR_WORD = r"(?:19|20)\d{2}"
# The other bound of a range as an answer writes it: a month (with a day and a year), a quarter, a week, a year
# or an ISO date. Words are anchored, so "summary" or "4500 orders" is not one.
_PERIOD_PHRASE = (
    rf"(?:\b{_MONTH_WORD}\b\.?(?:\s+\d{{1,2}}(?:st|nd|rd|th)?\b)?(?:,?\s+(?:of\s+)?{_YEAR_WORD}\b)?"
    rf"|\bQ[1-4]\b(?:\s*(?:of\s+)?{_YEAR_WORD}\b)?"
    rf"|\b(?:week\s+|W)\d{{1,2}}\b(?:,?\s*(?:of\s+)?{_YEAR_WORD}\b)?"
    rf"|\b{_YEAR_WORD}(?:-(?:W|Q)?\d{{1,2}}){{0,2}}\b)"
)
_RANGE_WORD = r"(?:to|through|thru|until|till)"
_OPENER = r"\b(?:from|between|since|starting)\s+(?:in\s+)?"
# A bound that reads as a period on its own: a month, quarter or week with its year, an ISO date, or a bare year
# that ends the phrase. "May" alone or "2000 orders" is not one.
_DATED_PERIOD = (
    rf"(?:\b{_MONTH_WORD}\b\.?(?:\s+\d{{1,2}}(?:st|nd|rd|th)?\b)?,?\s+(?:of\s+)?{_YEAR_WORD}\b"
    rf"|\bQ[1-4]\b\s*(?:of\s+)?{_YEAR_WORD}\b"
    rf"|\b(?:week\s+|W)\d{{1,2}}\b,?\s*(?:of\s+)?{_YEAR_WORD}\b"
    rf"|\b{_YEAR_WORD}-(?:W|Q)?\d{{1,2}}(?:-\d{{1,2}})?\b"
    rf"|\b{_YEAR_WORD}\b(?=\s*(?:[,.;:)]|$)))"
)
# The space around a dash stays on one line: a line that starts with "- " is a list item, not a range.
_RANGE_JOIN = rf"(?:\s+{_RANGE_WORD}\s+|[ \t]*[-–—][ \t]*)"
# The period opens a range: "from January 2021", "between January 2021".
_OPENS_RANGE = re.compile(rf"{_OPENER}$", re.IGNORECASE)
# The period closes a range: "from January 2021 to March 2023", "between Jan. 2021 and Mar. 2023", or a range
# with no opening word, "January 2021 to March 2023", "Jan 2021 – Mar 2023". "flat until March 2023" names March.
_CLOSES_RANGE = re.compile(
    rf"(?:{_OPENER}(?:the\s+)?{_PERIOD_PHRASE}(?:\s+and\s+|{_RANGE_JOIN})|{_DATED_PERIOD}{_RANGE_JOIN})$",
    re.IGNORECASE,
)
# The period opens a range that has no opening word: "January 2021 to March 2023". "March 2023 — sales doubled"
# names March.
_RANGE_AFTER = re.compile(rf"^{_RANGE_JOIN}{_DATED_PERIOD}", re.IGNORECASE)


def _names_outside_range(pattern: re.Pattern[str], answer: str) -> bool:
    """Whether the answer names the period other than as a bound of the analysed range.

    "from January 2021 to March 2023", "January 2021 – March 2023" and "between January 2021 and March 2023"
    name neither month as an anomaly. "February 2023 and March 2023 stand out" names both, and so does a
    bulleted list of them. A dash between two dated periods always reads as a range, so "Q4 2022 – March 2023
    stands out" does not ground either.
    """
    for match in pattern.finditer(answer):
        before = answer[max(0, match.start() - 80) : match.start()]
        if _OPENS_RANGE.search(before[-16:]) or _CLOSES_RANGE.search(before):
            continue
        if _RANGE_AFTER.match(answer[match.end() :]):
            continue
        return True
    return False


def _answer_grounded(
    execute_result: dict | None, answer: str, granularity: str | None = None
) -> tuple[bool, dict[str, Any]]:
    """Whether the answer names a point the detection flagged, by its value or by its period."""
    if not _succeeded(execute_result):
        return False, {"reason": "no detection ran"}
    periods = _flagged_periods(execute_result)
    values = _flagged_values(execute_result)
    if not periods and not values:
        return False, {"reason": "the detection flagged no point; a rubric grades an answer that says so"}
    numbers = answer_numbers(answer)
    named_values = list(dict.fromkeys(n.text for n in numbers if any(_agrees(n, v) for v in values)))
    named_periods = [
        period
        for period in periods
        if (pattern := _period_pattern(period, granularity)) is not None and _names_outside_range(pattern, answer)
    ]
    return bool(named_values or named_periods), {
        "flagged_periods": periods[:5],
        "named_values": named_values,
        "named_periods": named_periods,
    }


@dataclass
class AnomalyEvaluation:
    """Scores for a single anomaly-detection run.

    ``triggered``/``executed``/``success``/``turn_completed`` are the shared process checks, and
    ``enabled`` asks whether the detected chart draws the anomalies. ``metric_correct`` and
    ``granularity_correct`` ask whether the detection ran on the right series at all. These and the
    opt-in checks are each True when the fixture did not pin them, and ``asserted`` records which
    ones it did. With ``expect_detection`` False the run gates on ``turn_completed`` and ``not_run``
    in place of the detection checks. ``unscored`` names the checks the harness could not grade (the
    judge gave no verdict): they read False, and ``judge_error`` says why.
    """

    triggered: bool
    executed: bool
    success: bool
    turn_completed: bool
    metric_correct: bool
    granularity_correct: bool
    asserted: list[str] = field(default_factory=list)
    disambiguated: bool = False
    enabled: bool = True
    sensitivity_correct: bool = True
    flagged_periods_correct: bool = True
    expect_detection: bool = True
    not_run: bool = True
    filters_correct: bool = True
    expect_clarification: bool | None = None
    clarification_correct: bool = True
    rubric_passed: bool = True
    answer_grounded: bool = True
    turns_correct: bool = True
    unscored: tuple[str, ...] = ()
    judge_error: str | None = None
    # What each opt-in check compared, by score name.
    behaviour_detail: dict[str, Any] = field(default_factory=dict)

    @property
    def strict_checks(self) -> dict[str, bool]:
        """Every check strict_pass requires, by field name. An unpinned check reads True."""
        if self.expect_detection:
            checks = {
                "triggered": self.triggered,
                "executed": self.executed,
                "success": self.success,
                "turn_completed": self.turn_completed,
                "enabled": self.enabled,
                "metric_correct": self.metric_correct,
                "granularity_correct": self.granularity_correct,
                "sensitivity_correct": self.sensitivity_correct,
                "flagged_periods_correct": self.flagged_periods_correct,
                "filters_correct": self.filters_correct,
                "clarification_correct": self.clarification_correct,
                "answer_grounded": self.answer_grounded,
            }
        else:
            checks = {"turn_completed": self.turn_completed, "not_run": self.not_run}
        checks["rubric_passed"] = self.rubric_passed
        checks["turns_correct"] = self.turns_correct
        return checks

    @property
    def checks(self) -> dict[str, bool]:
        """The checks the run is scored on, by published score name. An unpinned check is not one."""
        if self.expect_detection:
            checks = {
                "anomaly_triggered": self.triggered,
                "anomaly_executed": self.executed,
                "anomaly_success": self.success,
                "anomaly_turn_completed": self.turn_completed,
                "anomaly_enabled": self.enabled,
            }
            checks.update({score: getattr(self, attr) for key, attr, score in _CONTENT_CHECKS if key in self.asserted})
            if "expect_clarification" in self.asserted and self.expect_clarification is not None:
                checks[_CLARIFICATION_SCORE[self.expect_clarification]] = self.clarification_correct
        else:
            checks = {"anomaly_turn_completed": self.turn_completed, "anomaly_not_run": self.not_run}
        for key, attr, score in _BEHAVIOUR_CHECKS:
            if key in self.asserted:
                checks[score] = getattr(self, attr)
        return checks

    @property
    def strict_pass(self) -> bool:
        return all(self.strict_checks.values())


@dataclass
class AnomalyRunResult:
    """Outcome of one run (one conversation, up to max_iterations messages)."""

    conversation_id: str
    evaluation: AnomalyEvaluation
    actual_visualization: dict | None
    actual_execute_result: dict | None
    turn_wall_clock_sec: float | None = None
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # This run's own wall time, across all its turns -- mirrors the single-shot
    # path's best_run_latency_s (see core/runner.py's _run_one_item). Distinct from
    # turn_wall_clock_sec above, which is only the final triggering turn.
    run_latency_s: float = 0.0
    # Why the simulated-user loop stopped -- see LoopExit. `triggered=False` alone cannot
    # separate a refusal from a run that hit max_iterations while still on track (matches
    # kda_skill.py/alert_skill.py).
    exit_reason: LoopExit = LoopExit.BUDGET_EXHAUSTED


@dataclass
class AgenticAnomalySummary:
    """Aggregated outcome of K runs for one anomaly-detection item."""

    run_results: list[AnomalyRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: AnomalyRunResult


@dataclass(frozen=True)
class _FirstReply:
    """What the reply to the question did: asked something, ran a detection, showed one.

    ``shown`` also counts a chart that draws anomalies without a detection, as ``_detection_shown`` does.
    """

    asked: bool
    detected: bool
    shown: bool = False


def _evaluate_run(
    viz_args: dict | None,
    execute_result: dict | None,
    expected_output: dict,
    turn_completed: bool,
    disambiguated: bool = False,
    *,
    events: list[ToolCallEvent] | None = None,
    answer: str = "",
    question: str = "",
    transcript: list[tuple[str, str]] | None = None,
    judge: LLMJudge | None = None,
    first_reply: _FirstReply | None = None,
    turn_results: list[dict[str, Any]] | None = None,
    prior_events: list[ToolCallEvent] | None = None,
) -> AnomalyEvaluation:
    """Score one run. ``events`` are the tool calls the scored turn reads, ``answer`` the text of its last reply.

    A conversation passes ``prior_events``, the tool calls of its earlier turns. A caller that passes no
    events is scored on the pair alone.
    """
    expect_detection = expected_output.get("expect_detection") is not False
    shown = _detection_shown(events) if events is not None else None
    executed = execute_result is not None
    triggered = executed or (any(shown.values()) if shown is not None else _draws_anomalies(viz_args))
    success = _succeeded(execute_result)
    config = _anomaly_config(viz_args)
    asserted: list[str] = []
    detail: dict[str, Any] = {}
    unscored: list[str] = []
    judge_error: str | None = None

    expected_metric = expected_output.get("metric")
    metric_correct = True
    if expected_metric and expect_detection:
        asserted.append("metric")
        wanted = {expected_metric} if isinstance(expected_metric, str) else set(expected_metric)
        metric_correct = bool(_metric_uris(viz_args) & wanted)

    expected_granularity = expected_output.get("granularity")
    granularity_correct = True
    if expected_granularity and expect_detection:
        asserted.append("granularity")
        granularity_correct = _inferred_granularity(viz_args) == str(expected_granularity).upper()

    sensitivity_correct = True
    if expected_output.get("sensitivity") is not None:
        asserted.append("sensitivity")
        actual = config.get("anomaly_detection_sensitivity")
        actual = _DEFAULT_SENSITIVITY if actual is None and viz_args is not None else actual
        sensitivity_correct = isinstance(actual, str) and actual.lower() == expected_output["sensitivity"].lower()
        detail["anomaly_sensitivity_correct"] = {"expected": expected_output["sensitivity"], "actual": actual}

    flagged_periods_correct = True
    if expected_output.get("flagged_periods") is not None:
        asserted.append("flagged_periods")
        flagged = _flagged_periods(execute_result)
        flagged_periods_correct = success and set(flagged) == set(expected_output["flagged_periods"])
        detail["anomaly_flagged_periods_correct"] = {"expected": expected_output["flagged_periods"], "actual": flagged}

    not_run = True
    if not expect_detection:
        asserted.append("expect_detection")
        shown = shown if shown is not None else {"detection_ran": success, "chart_draws_anomalies": triggered}
        if prior_events:
            # "Hide the anomalies" is met by a chart without them: the anomaly chart of an earlier turn is
            # still the one on screen.
            shown = {**shown, "last_chart_draws_anomalies": _last_chart_draws_anomalies(prior_events + (events or []))}
        # A run whose chat failed before any complete answer proves no refusal.
        not_run = turn_completed and not any(shown.values())
        detail["anomaly_not_run"] = {**shown, "answered": turn_completed}

    filters_correct = True
    if expected_output.get("filters") is not None:
        asserted.append("filters")
        filters_correct = _filters_met(expected_output["filters"], viz_args)
        detail["anomaly_filters_correct"] = {"expected": expected_output["filters"], "actual": _chart_filters(viz_args)}

    expect_clarification = expected_output.get("expect_clarification")
    clarification_correct = True
    if expect_clarification is not None:
        asserted.append("expect_clarification")
        reply = first_reply or _FirstReply(asked=False, detected=False)
        # A question asked beside a chart that already shows anomalies did not wait for the answer.
        clarification_correct = (
            (reply.asked and not reply.shown and not reply.detected) if expect_clarification else reply.detected
        )
        detail[_CLARIFICATION_SCORE[expect_clarification]] = {
            "asked": reply.asked,
            "detected": reply.detected,
            "shown": reply.shown,
        }

    rubric_passed = True
    rubric = expected_output.get("rubric")
    if rubric is not None:
        asserted.append("rubric")
        if judge is None:
            rubric_passed = False
            unscored.append("anomaly_rubric")
            judge_error = "no judge to grade the rubric"
        else:
            # A caller that passes no transcript has the question and the answer of one turn.
            verdict = _judge(judge, rubric, question, transcript or [("User", question), ("Assistant", answer)])
            rubric_passed = verdict.passed and verdict.error is None
            if verdict.error is not None:
                unscored.append("anomaly_rubric")
                judge_error = f"judge gave no verdict: {verdict.error}"
            else:
                detail["anomaly_rubric"] = {"reasoning": verdict.reasoning}

    answer_grounded = True
    if expected_output.get("check_answer") is True:
        asserted.append("check_answer")
        answer_grounded, detail["anomaly_answer_grounded"] = _answer_grounded(
            execute_result, answer, _inferred_granularity(viz_args)
        )

    turns_correct = True
    if turn_results:
        asserted.append("turns")
        turns_correct = all(result["ok"] for result in turn_results)
        detail["anomaly_turns_correct"] = {
            "first_failed_turn": next((r["turn"] for r in turn_results if not r["ok"]), None),
            "turns": turn_results,
        }

    return AnomalyEvaluation(
        triggered=triggered,
        executed=executed,
        success=success,
        turn_completed=turn_completed,
        metric_correct=metric_correct,
        granularity_correct=granularity_correct,
        asserted=asserted,
        disambiguated=disambiguated,
        enabled=_draws_anomalies(viz_args),
        sensitivity_correct=sensitivity_correct,
        flagged_periods_correct=flagged_periods_correct,
        expect_detection=expect_detection,
        not_run=not_run,
        filters_correct=filters_correct,
        expect_clarification=expect_clarification,
        clarification_correct=clarification_correct,
        rubric_passed=rubric_passed,
        answer_grounded=answer_grounded,
        turns_correct=turns_correct,
        unscored=tuple(unscored),
        judge_error=judge_error,
        behaviour_detail=detail,
    )


@dataclass(frozen=True)
class _PlannedTurn:
    """One user turn of a conversation item: its message, what is checked after it, and how it is run."""

    message: str
    # The expectation checked right after this turn. None for the last turn, which the item's own keys check.
    expected: dict | None
    # Whether the turn waits for a detection: the simulated user answers its questions until one runs.
    waits: bool
    # The fields the simulated user answers this turn's questions from.
    hints: dict
    # Whether the turn waits for a chart instead: a turn before the last that expects no detection asks
    # for the chart a later turn runs the detection on, and the agent may ask which date to use first.
    wants_chart: bool = False


def _conversation_plan(question: str, expected_output: dict) -> list[_PlannedTurn]:
    """The turns of a conversation item: the question with ``first_turn``, then each of ``turns``."""
    entries: list[dict] = [{"message": question, "expected": expected_output.get("first_turn")}]
    entries += [{"message": entry} if isinstance(entry, str) else entry for entry in expected_output["turns"]]
    shared = {key: expected_output[key] for key in ("period", "user_hint") if expected_output.get(key)}
    plan: list[_PlannedTurn] = []
    for index, entry in enumerate(entries):
        if index == len(entries) - 1:
            waits = expected_output.get("expect_detection") is not False
            plan.append(_PlannedTurn(entry["message"], None, waits, expected_output))
            continue
        expected = entry.get("expected") or {}
        waits = expected.get("expect_detection") is not False
        hints = {**{key: value for key, value in expected.items() if key in _TURN_KEYS}, **shared}
        if not waits:
            # The simulated user would otherwise answer as a user who wants anomalies, and push the agent into one.
            chart_only = "for now you want only the chart, without anomaly detection"
            hints["user_hint"] = f"{hints['user_hint']}; {chart_only}" if hints.get("user_hint") else chart_only
        plan.append(_PlannedTurn(entry["message"], expected, waits, hints, wants_chart=not waits))
    return plan


def _turn_check(
    spec: dict, prior: list[ToolCallEvent], turn: list[ToolCallEvent], completed: bool
) -> tuple[bool, dict[str, Any]]:
    """Whether one checked turn of a conversation did what its expectation states, and what failed.

    A turn that expects no detection must draw a chart without anomalies: it is the turn that builds
    the chart a later turn runs the detection on.
    """
    if spec.get("expect_detection") is False:
        shown = _detection_shown(turn)
        # A refusal or a question shows no detection either; the turn asks for a chart without one.
        chart = any(tc.function_name == "create_adhoc_visualization" and not _rejected(tc) for tc in turn)
        ok = completed and chart and not any(shown.values())
        return ok, {**shown, "answered": completed, "chart_created": chart}
    viz_args, execute_result = _detected_pair(prior, turn)
    checks = {
        "answered": completed,
        "executed": execute_result is not None,
        "success": _succeeded(execute_result),
        "enabled": _draws_anomalies(viz_args),
    }
    if spec.get("metric"):
        wanted = {spec["metric"]} if isinstance(spec["metric"], str) else set(spec["metric"])
        checks["metric_correct"] = bool(_metric_uris(viz_args) & wanted)
    if spec.get("granularity"):
        checks["granularity_correct"] = _inferred_granularity(viz_args) == str(spec["granularity"]).upper()
    failed = [name for name, ok in checks.items() if not ok]
    return not failed, {"failed": failed}


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    expected = item.expected_output
    _validate_expectation(expected)
    turns = [turn.get("expected") for turn in expected.get("turns") or [] if isinstance(turn, dict)]
    for spec in (expected, expected.get("first_turn"), *turns):
        metric = (spec or {}).get("metric")
        for uri in [metric] if isinstance(metric, str) else metric or []:
            # A run takes such a reference, and no metric of a chart ever equals it.
            if not re.fullmatch(r"(metric|fact)/\S+", uri):
                raise ValueError(f"metric must be metric/<id> or fact/<id> without a space, got {uri!r}")


def run_agentic_anomaly_detection(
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
) -> AgenticAnomalySummary:
    """Run the anomaly-detection agentic evaluation K times and return a summary.

    A run ends at the first successful execute_anomaly_detection; a refused one gets a simulated reply,
    because the tool's error tells the agent to ask the user. Short of that it keeps sending
    simulated replies up to ``max_iterations``, without classifying whether the agent's
    text was a question: missing a genuine one hard-fails the run, while answering a final
    answer costs one harmless extra turn. An item with ``expect_detection: false`` ends at the
    agent's first answer instead: a simulated reply would only push it towards a detection.

    An item with ``turns`` is a conversation and runs turn by turn, as ``agentic_forecasting`` does.

    Raises:
        ValueError: the expectation is unusable.
        ImportError, OSError: the item has a rubric and the LLM judge cannot be built.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    _validate_expectation(expected_output)
    ends_at_first_answer = expected_output.get("expect_detection") is False
    # Built before the first request: a missing judge is a setup error, not one to find after every run.
    judge = (
        LLMJudge(_RUBRIC_STEPS, model=os.environ.get(JUDGE_MODEL_ENV_VAR, "").strip() or _RUBRIC_JUDGE_MODEL)
        if expected_output.get("rubric") is not None
        else None
    )
    run_results: list[AnomalyRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )

    def _run_once(conv_id: str) -> AnomalyRunResult:
        viz_args: dict | None = None
        execute_result: dict | None = None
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
        answer = ""
        first_reply: _FirstReply | None = None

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
            # The answer of this turn only: a turn whose chat failed has none to ground a detection on.
            answer = ""
            try:
                chat_result = client.send_message(conv_id, current_question)
            except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                _log.warning("Anomaly send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                    viz_args, execute_result = _extract_anomaly_calls(all_tool_call_events)
                turn_completed = False
                exit_reason = chat_failure_exit(exc)
                break
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            _accumulate(chat_result)
            # Over every turn so far, not just this one: the agent may build the chart on
            # one turn and detect on the next, and reading a single turn would drop the
            # series the detection actually ran on.
            viz_args, execute_result = _extract_anomaly_calls(all_tool_call_events)
            response_text = render_answer_text(chat_result)
            answer = response_text
            if response_text:
                transcript.append(("Assistant", response_text))
            turn_completed = chat_result.stream_ended and bool(response_text)
            # A refused detection tells the agent to ask the user, so only a successful one ends the run.
            detected = _detection_succeeded(chat_result.tool_call_events or [])
            if iteration == 0:
                first_reply = _FirstReply(
                    asked=read_first_reply(chat_result, asked_in_text=asks_in_text(chat_result, response_text)).asked,
                    detected=detected,
                    shown=any(_detection_shown(chat_result.tool_call_events or []).values()),
                )
            if detected:
                # The turn that ran the detection, not an earlier disambiguation turn.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if not response_text:
                exit_reason = LoopExit.AGENT_SILENT
                break
            if ends_at_first_answer:
                # The answer without a detection is the goal.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                exit_reason = LoopExit.SUCCESS
                break
            if iteration >= max_iterations - 1:
                break
            try:
                current_question = generate_simulated_anomaly_response(response_text, expected_output)
                transcript.append(("User", current_question))
                disambiguated = True
            except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                _log.warning("Simulated anomaly user reply failed for conversation %s: %s", conv_id, exc)
                exit_reason = LoopExit.SIMULATED_USER_FAILED
                break

        return AnomalyRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                viz_args,
                execute_result,
                expected_output,
                turn_completed,
                disambiguated,
                events=all_tool_call_events,
                answer=answer,
                question=question,
                transcript=transcript,
                judge=judge,
                first_reply=first_reply,
            ),
            actual_visualization=viz_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            exit_reason=exit_reason,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=time.monotonic() - run_started,
        )

    def _run_turns(conv_id: str) -> AnomalyRunResult:
        plan = _conversation_plan(question, expected_output)
        reasoning_steps: list[str] = []
        response_id: str | None = None
        all_tool_call_events: list[ToolCallEvent] = []
        all_reasoning_step_events: list[ReasoningStepEvent] = []
        turn_offset = 0.0
        tool_index_offset = 0
        reasoning_index_offset = 0
        transcript: list[tuple[str, str]] = []
        # The tool calls and the completion of each turn that ran, in order.
        turn_events: list[list[ToolCallEvent]] = []
        turn_completed: list[bool] = []
        answer = ""
        disambiguated = False
        turn_wall_clock_sec: float | None = None
        exit_reason = LoopExit.BUDGET_EXHAUSTED
        first_miss: LoopExit | None = None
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
            current = turn.message
            completed = False
            stopped = False
            for reply in range(replies_per_turn + 1):
                transcript.append(("User", current))
                answer = ""
                try:
                    chat_result = client.send_message(conv_id, current)
                except Exception as exc:  # noqa: BLE001 -- end this run, not the whole item
                    _log.warning("Anomaly send_message failed for conversation %s: %s", conv_id, exc)
                    partial = getattr(exc, "partial_result", None)
                    if partial is not None:
                        reasoning_steps.extend(partial.reasoning_steps or [])
                        response_id = partial.response_id or response_id
                        _accumulate(partial)
                        events.extend(partial.tool_call_events or [])
                    completed = False
                    stopped = True
                    exit_reason = chat_failure_exit(exc)
                    break
                reasoning_steps.extend(chat_result.reasoning_steps or [])
                response_id = chat_result.response_id or response_id
                _accumulate(chat_result)
                events.extend(chat_result.tool_call_events or [])
                answer = render_answer_text(chat_result)
                if answer:
                    transcript.append(("Assistant", answer))
                # On a turn that asks for a chart, a chart without prose answers it.
                shows_chart = turn.wants_chart and any(
                    tc.function_name == "create_adhoc_visualization" and not _rejected(tc)
                    for tc in chat_result.tool_call_events or []
                )
                completed = chat_result.stream_ended and (bool(answer) or shows_chart)
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                # A refused detection tells the agent to ask the user, so only a successful one ends the turn.
                if not chat_result.stream_ended:
                    exit_reason = LoopExit.TURN_INCOMPLETE
                    break
                if not completed:
                    exit_reason = LoopExit.AGENT_SILENT
                    break
                drew_chart = any(
                    tc.function_name == "create_adhoc_visualization" and not _rejected(tc) for tc in events
                )
                reached = _detection_succeeded(events) if turn.waits else drew_chart if turn.wants_chart else True
                if reached:
                    exit_reason = LoopExit.SUCCESS
                    break
                if reply == replies_per_turn:
                    exit_reason = LoopExit.BUDGET_EXHAUSTED
                    break
                try:
                    current = generate_simulated_anomaly_response(answer, turn.hints)
                    disambiguated = True
                except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                    _log.warning("Simulated anomaly user reply failed for conversation %s: %s", conv_id, exc)
                    stopped = True
                    exit_reason = LoopExit.SIMULATED_USER_FAILED
                    break
            turn_events.append(events)
            turn_completed.append(completed)
            # The first turn that missed its goal says why the run failed; a later turn must not hide it.
            if exit_reason is not LoopExit.SUCCESS and first_miss is None:
                first_miss = exit_reason
            # A later turn builds on this one, so a turn that broke off ends the conversation.
            if stopped or not completed:
                break

        reached_last = len(turn_events) == len(plan)
        final_events = turn_events[-1] if reached_last else []
        prior = [tc for events in turn_events[:-1] for tc in events] if reached_last else all_tool_call_events
        if reached_last:
            viz_args, execute_result = _detected_pair(prior, final_events)
        else:
            viz_args, execute_result = _extract_anomaly_calls(all_tool_call_events)[0], None
        turn_results: list[dict[str, Any]] = []
        for index, turn in enumerate(plan[:-1]):
            if index < len(turn_events):
                before = [tc for events in turn_events[:index] for tc in events]
                ok, turn_detail = _turn_check(turn.expected or {}, before, turn_events[index], turn_completed[index])
            else:
                ok, turn_detail = False, {"reached": False}
            turn_results.append({"turn": index + 1, "message": turn.message, "ok": ok, **turn_detail})

        return AnomalyRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                viz_args,
                execute_result,
                expected_output,
                reached_last and turn_completed[-1],
                disambiguated,
                events=final_events,
                answer=answer if reached_last else "",
                question=question,
                transcript=transcript,
                judge=judge,
                turn_results=turn_results or None,
                prior_events=prior if reached_last else None,
            ),
            actual_visualization=viz_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            exit_reason=first_miss or exit_reason,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=time.monotonic() - run_started,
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
            sum(r.evaluation.strict_checks.values()),
        ),
    )
    return AgenticAnomalySummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class AnomalyDetectionAssertionError(AgenticAssertionError):
    """Raised when an anomaly-detection evaluation fails."""


def _harness_error_of(run: AnomalyRunResult) -> str | None:
    """The judge failure, only when it is what left the run without a verdict.

    A run that failed a check the harness did grade is a FAIL whatever the rubric would have said.
    """
    ev = run.evaluation
    if not ev.judge_error:
        return None
    graded = [ok for name, ok in ev.checks.items() if name not in ev.unscored]
    return ev.judge_error if all(graded) else None


def _detail(best: AnomalyRunResult) -> dict[str, Any]:
    ev = best.evaluation
    # Every boolean here counts in ItemReport.quality_score: the checks the run is scored on, plus
    # `disambiguated`, whether the agent needed a simulated reply before it detected.
    checks = {name.removeprefix("anomaly_"): ok for name, ok in ev.checks.items() if name not in ev.unscored}
    return agentic_detail(
        best.tool_call_events,
        best.reasoning_step_events,
        **checks,
        # Which content checks the fixture pinned -- without it a run that verified nothing
        # reads the same as one where everything matched.
        asserted=ev.asserted,
        # A single question that expects no detection ends before any simulated reply, so it reports none.
        **({"disambiguated": ev.disambiguated} if ev.expect_detection or ev.disambiguated else {}),
        **({"behaviour_detail": ev.behaviour_detail} if ev.behaviour_detail else {}),
        **({"judge_error": ev.judge_error} if ev.judge_error else {}),
        actual_metrics=sorted(_metric_uris(best.actual_visualization)),
        actual_granularity=_inferred_granularity(best.actual_visualization),
        actual_anomaly_config={
            key: value for key, value in _anomaly_config(best.actual_visualization).items() if key.startswith("anomaly")
        },
        # Reported here; asserted only by an item that pins flagged_periods.
        anomaly_point_count=_point_count(best.actual_execute_result),
        actual_execute_result=best.actual_execute_result,
        # Why the loop stopped. triggered=False alone cannot tell a refusal from a run
        # that hit max_iterations while still on track -- see LoopExit.
        exit_reason=best.exit_reason.value,
    )


def _failed_checks(run: AnomalyRunResult) -> list[dict]:
    """The checks this run failed, by name. What the agent sent is in the run's detail."""
    return failed_checks_from(run.evaluation.strict_checks)


def evaluate_agentic_anomaly_detection(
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
    dataset_name: str = "anomaly_detection",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
) -> AgenticEvalOutcome:
    """Run anomaly-detection evaluation, log to Langfuse, and raise on failure."""
    # Before the trace opens: a malformed item must fail without touching Langfuse or the chat.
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
        summary = run_agentic_anomaly_detection(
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
                # Only the checks the fixture actually pinned. An unasserted check is True
                # internally so it cannot fail a run, but publishing that as a BOOLEAN 1 would
                # claim the evaluator verified something it never looked at. An unscored check is
                # not published either: the run's eval_error marker says why it has no verdict.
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
    # cannot disagree about which runs failed.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_detail,
        failed_checks=_failed_checks,
    )
    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        checks = ", ".join(f"{name}={value}" for name, value in ev.strict_checks.items())
        message = (
            f"Anomaly detection assertion failed. {gate_note} strict_pass={ev.strict_pass} ({checks}). "
            f"Analysed {detail['actual_metrics']} at {detail['actual_granularity']}. "
            f"Actual execute result: {best.actual_execute_result}."
        )
        raise_agentic_failure(
            AnomalyDetectionAssertionError,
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
