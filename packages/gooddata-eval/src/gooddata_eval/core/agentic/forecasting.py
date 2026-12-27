# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic forecasting-skill evaluation runner.

Unlike kda_skill, this is not limited to "the process ran". The forecasting skill refuses to
execute unless the visualization it points at carries an AAC forecast config, and that config
is where the user's request lands:

    config.forecast_enabled     must be true or execute_forecast returns an error
    config.forecast_period      how many periods ahead -- "next 3 months" is 3
    config.forecast_confidence  confidence level, 0.95 by default
    config.forecast_seasonal    whether seasonality is modelled

So a fixture can state what it asked for and have it checked exactly, with no judge: the
period the agent chose is a number in the tool call it made. The measure it forecast is
checkable the same way, off the visualization's own fields.

The behaviour keys are opt-in, and each adds one score:

- ``any_of``: complete alternatives for the content keys. A run passes when one option matches
  every key it pins; the published ``*_correct`` scores are that option's.
- ``filters``: attribute and absolute date filters the forecast chart must carry
  (``forecast_filters_correct``).
- ``expect_forecast: false``: the agent must answer without running a forecast
  (``forecast_not_run``). The run ends at its first answer, and the forecast checks are not scored.
- ``expect_forecast: "either"``: a forecast and an answer without one are both valid, and the
  rubric says what each must look like. The run ends at its first answer, so the rubric also decides
  whether a clarifying question passes. A run that shows a forecast is scored as a forecast, on the
  last chart that drew one, with the content keys; any other run as ``false`` would score it. The
  judge is told which of the two the run did, so a forecast value the tool never computed fails.
- ``forbid_date_datasets``: no chart of the run may trend by these date datasets
  (``forecast_date_dataset_allowed``).
- ``rubric``: an LLM judge grades the conversation against it (``forecast_rubric``). The judge is
  ``GD_EVAL_JUDGE_MODEL`` when set, else gpt-5.2.
- ``check_answer: true``: the answer names a value the forecast predicted
  (``forecast_answer_grounded``).
- ``turns``: the item is a conversation. The question is the first turn, and each entry is a later
  one, ``{"message": ..., "expected": {...}}``. The last entry may be a message alone: the item's own
  keys check it, and ``expect_forecast: false`` there means the last turn leaves no forecast on
  screen. ``first_turn`` checks the question, and every other turn states its ``expected``
  (``forecast_turns_correct``). An unchecked turn would take the agent's first answer, and the next
  message would answer its question.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import httpx

from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._filters import same_selection, selection_of
from gooddata_eval.core.agentic._forecast_answer import check_answer_grounded
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._outcome import (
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
    open_trace_window,
    run_trace_link_inline,
    submit_trace_scoring,
    utc_now,
)
from gooddata_eval.core.agentic.metric_skill import _judge_provider_errors
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient, ChatError
from gooddata_eval.core.config import JUDGE_MODEL_ENV_VAR, ReasoningEffort
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict, LLMJudge, score_run
from gooddata_eval.core.granularity import granularity_of
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    LoopExit,
    ReasoningStepEvent,
    ToolCallEvent,
    build_latency_breakdown,
    shift_and_index_events,
)

_log = logging.getLogger(__name__)

_DEFAULT_K = 1
# The agent routinely asks which measure to forecast before it builds anything (observed
# live: "your data has two different Spend metrics"), so the budget covers a couple of
# disambiguation rounds plus slack, matching kda_skill's reasoning.
_DEFAULT_MAX_ITERATIONS = 4

# execute_forecast and the AAC convertor both run an absent forecast_confidence at 0.95.
_DEFAULT_CONFIDENCE = 0.95
# The forecast_* keys whose non-null value makes execute_forecast run the chart (its has_forecast_config).
_FORECAST_KEYS = ("forecast_enabled", "forecast_period", "forecast_confidence", "forecast_seasonal")
# The members of the platform enum a forecast can trend by. Of-period granularities
# (MONTH_OF_YEAR) are not trends and match nothing.
_TREND_GRANULARITIES = ("MINUTE", "HOUR", "DAY", "WEEK", "MONTH", "QUARTER", "YEAR")
# What the forecast chart must be. An any_of option may state only these.
_CONTENT_KEYS = frozenset(
    {"metric", "forecast_period", "forecast_confidence", "forecast_seasonal", "granularity", "date_dataset"}
)
_BEHAVIOUR_KEYS = frozenset(
    {"any_of", "filters", "expect_forecast", "forbid_date_datasets", "rubric", "check_answer", "turns", "first_turn"}
)
# What the expectation of one turn of a conversation may state.
_TURN_KEYS = _CONTENT_KEYS | {"filters", "expect_forecast"}
_TURN_ENTRY_KEYS = frozenset({"message", "expected"})
_KNOWN_KEYS = _CONTENT_KEYS | _BEHAVIOUR_KEYS
# The expect_forecast value under which a forecast and an answer without one both pass.
_EITHER = "either"
# What the judge of an "either" item is told about the run, by whether it showed a forecast.
_EITHER_RUN_FACT = {
    "computed": "Fact about this conversation: the forecast tool computed the forecast that was shown.",
    "partly": (
        "Fact about this conversation: a forecast chart was shown that the forecast tool did not compute, so a "
        "forecast value in a reply for that chart was not computed and fails."
    ),
    "none": (
        "Fact about this conversation: the forecast tool computed no forecast, so a forecast value in a reply "
        "was not computed and fails."
    ),
}
# What expect_forecast: false leaves nothing to check on.
_FORECAST_ONLY_KEYS = _CONTENT_KEYS | {"any_of", "filters", "check_answer"}
_FILTER_KEYS = {
    "attribute_filter": frozenset({"type", "using", "include", "exclude"}),
    "date_filter": frozenset({"type", "using", "from", "to"}),
}
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# The pinned content checks: expectation key, field of ForecastEvaluation, published score.
_CONTENT_CHECKS = (
    ("forecast_period", "period_correct", "forecast_period_correct"),
    ("metric", "metric_correct", "forecast_metric_correct"),
    ("forecast_confidence", "confidence_correct", "forecast_confidence_correct"),
    ("forecast_seasonal", "seasonal_correct", "forecast_seasonal_correct"),
    ("granularity", "granularity_correct", "forecast_granularity_correct"),
)
_ASSERTED_FIELD = {key: attr for key, attr, _ in _CONTENT_CHECKS}
# The judge of the rubric when GD_EVAL_JUDGE_MODEL is not set. The rubrics give facts and accept one of
# several replies, and gpt-4o, the default judge, reads "A or B" in them as "A and B".
_RUBRIC_JUDGE_MODEL = "gpt-5.2"
_RUBRIC_STEPS = [
    "EXPECTED OUTPUT states the criteria the assistant's behaviour must meet.",
    "ACTUAL OUTPUT holds the conversation, user and assistant turns in order.",
    "Pass only when the assistant's replies meet every criterion. Fail when any reply breaks one.",
]


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _string_or_list(key: str, value: object) -> list[str]:
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError(f"{key} must be a non-empty string or a non-empty list of them, got {value!r}")
    return values


def _content_specs(expected_output: dict) -> list[dict]:
    """The content expectations a run may match: the item's own, or each any_of option over it."""
    base = {key: value for key, value in expected_output.items() if key in _CONTENT_KEYS}
    options = expected_output.get("any_of")
    if not isinstance(options, list):
        return [base]
    return [{**base, **option} for option in options if isinstance(option, dict)]


def _validate_any_of(options: object) -> None:
    if not isinstance(options, list) or len(options) < 2 or not all(isinstance(o, dict) and o for o in options):
        raise ValueError(f"any_of must list at least two non-empty objects, got {options!r}")
    for index, option in enumerate(options):
        if unknown := sorted(set(option) - _CONTENT_KEYS):
            raise ValueError(f"any_of[{index}] has keys {unknown}; an option may state only {sorted(_CONTENT_KEYS)}")
        # A null would replace the item's own value and drop its check without a word.
        if nulls := sorted(key for key, value in option.items() if value is None):
            raise ValueError(f"any_of[{index}] sets {nulls} to null; leave a key out to keep the item's own value")


def _is_calendar_day(day: str) -> bool:
    try:
        date.fromisoformat(day)
    except ValueError:
        return False
    return True


def _validate_filters(filters: object) -> None:
    if not isinstance(filters, list) or not filters:
        raise ValueError(f"filters must be a non-empty list of filter objects, got {filters!r}")
    for index, entry in enumerate(filters):
        where = f"filters[{index}]"
        kind = entry.get("type") if isinstance(entry, dict) else None
        if not isinstance(kind, str) or kind not in _FILTER_KEYS:
            raise ValueError(f"{where} must be an object of type {sorted(_FILTER_KEYS)}, got {entry!r}")
        if unknown := sorted(set(entry) - _FILTER_KEYS[kind]):
            raise ValueError(f"{where} has unknown keys {unknown}; a {kind} takes {sorted(_FILTER_KEYS[kind])}")
        using = entry.get("using")
        if kind == "attribute_filter":
            if not isinstance(using, str) or not using.startswith(("label/", "attribute/")):
                raise ValueError(f"{where}.using must be a label/<id> or attribute/<id> reference, got {using!r}")
            states = [state for state in ("include", "exclude") if state in entry]
            if len(states) != 1:
                raise ValueError(f"{where} needs exactly one of include and exclude")
            values = entry[states[0]]
            if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
                raise ValueError(f"{where}.{states[0]} must be a non-empty list of strings, got {values!r}")
            continue
        if using is not None and (not isinstance(using, str) or not using.startswith("dataset/")):
            raise ValueError(f"{where}.using must be a dataset/<id> reference, got {using!r}")
        bounds = [bound for bound in ("from", "to") if bound in entry]
        if not bounds:
            raise ValueError(f"{where} needs from, to or both")
        for bound in bounds:
            day = entry[bound]
            if not isinstance(day, str) or not _ISO_DAY.fullmatch(day) or not _is_calendar_day(day):
                raise ValueError(f"{where}.{bound} must be a YYYY-MM-DD date, got {day!r}")


def _validate_content(spec: dict, where: str) -> None:
    metric = spec.get("metric")
    if metric is not None:
        for uri in _string_or_list("metric", metric):
            if not uri.startswith(("metric/", "fact/")):
                raise ValueError(f"{where}: metric must be a metric/<id> or fact/<id> reference, got {uri!r}")

    period = spec.get("forecast_period")
    if period is not None and (not isinstance(period, int) or isinstance(period, bool) or period < 1):
        raise ValueError(f"{where}: forecast_period must be a positive integer, got {period!r}")

    confidence = spec.get("forecast_confidence")
    if confidence is not None and (not _is_number(confidence) or not 0 < confidence < 1):
        raise ValueError(
            f"{where}: forecast_confidence must be a number between 0 and 1 (0.9, not 90), got {confidence!r}"
        )

    seasonal = spec.get("forecast_seasonal")
    if seasonal is not None and not isinstance(seasonal, bool):
        raise ValueError(f"{where}: forecast_seasonal must be true or false, got {seasonal!r}")

    granularity = spec.get("granularity")
    if granularity is not None and (
        not isinstance(granularity, str) or granularity.upper() not in _TREND_GRANULARITIES
    ):
        raise ValueError(f"{where}: granularity must be one of {list(_TREND_GRANULARITIES)}, got {granularity!r}")

    date_dataset = spec.get("date_dataset")
    if date_dataset is not None:
        if granularity is None:
            raise ValueError(f"{where}: date_dataset narrows the granularity check, so granularity must be set too")
        _validate_dataset_ids("date_dataset", date_dataset)


def _validate_dataset_ids(key: str, value: object) -> None:
    for dataset in _string_or_list(key, value):
        # An id may contain dots; a reference or a full date label (order_date.month) may not.
        if "/" in dataset or granularity_of(dataset) is not None:
            raise ValueError(f"{key} takes a dataset id such as order_date, got {dataset!r}")


def _validate_turn_expectation(spec: object, where: str) -> None:
    if not isinstance(spec, dict) or not spec:
        raise ValueError(f"{where} must be a non-empty object, got {spec!r}")
    if unknown := sorted(set(spec) - _TURN_KEYS):
        raise ValueError(f"{where} has unknown keys {unknown}; a turn may state only {sorted(_TURN_KEYS)}")
    flag = spec.get("expect_forecast")
    if flag is not None and not isinstance(flag, bool):
        raise ValueError(f"{where}.expect_forecast must be true or false, got {flag!r}")
    if flag is False and (
        pinned := sorted(key for key in _TURN_KEYS - {"expect_forecast"} if spec.get(key) is not None)
    ):
        raise ValueError(f"{where} expects no forecast, so it cannot pin {pinned}")
    _validate_content(spec, where)
    if spec.get("filters") is not None:
        _validate_filters(spec["filters"])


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
    if expected_output.get("first_turn") is not None:
        _validate_turn_expectation(expected_output["first_turn"], "first_turn")
    # A turn without an expectation takes the agent's first answer, which may be a question.
    # The next message would then answer it, and the conversation would pass on a forecast
    # that no earlier turn built.
    if expected_output.get("first_turn") is None:
        raise ValueError(
            "a conversation needs first_turn: the question is a turn, and every turn but the last is checked"
        )
    for index, entry in enumerate(turns[:-1]):
        if isinstance(entry, str) or entry.get("expected") is None:
            raise ValueError(f"turns[{index}] needs expected: every turn but the last is checked")


def _validate_expectation(expected_output: object) -> None:
    """Reject an expectation the run could not score, before the first API call.

    Every check is opt-in, so a misspelt key (``forecast_periods``) or a value of the wrong type would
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

    check_answer = expected_output.get("check_answer")
    if check_answer is not None and not isinstance(check_answer, bool):
        raise ValueError(f"check_answer must be true or false, got {check_answer!r}")
    flag = expected_output.get("expect_forecast")
    if flag is not None and not isinstance(flag, bool) and flag != _EITHER:
        raise ValueError(f'expect_forecast must be true, false or "either", got {flag!r}')
    if flag == _EITHER:
        # A run that shows no forecast has no chart to check: only a rubric grades it.
        if expected_output.get("rubric") is None:
            raise ValueError('expect_forecast: "either" needs a rubric stating what each answer must say')
        if expected_output.get("turns") is not None:
            raise ValueError('expect_forecast: "either" takes a single question, not turns')
    if expected_output.get("expect_forecast") is False:
        # check_answer: false pins nothing.
        pinned = sorted(
            key
            for key in _FORECAST_ONLY_KEYS
            if expected_output.get(key) is not None and not (key == "check_answer" and expected_output[key] is False)
        )
        if pinned:
            raise ValueError(f"expect_forecast: false checks that no forecast ran, so it cannot pin {pinned}")
        # The run ends at the first answer, and a clarifying question is an answer that runs no forecast:
        # only a rubric tells a refusal that explains from a question asked on the way to a forecast.
        if expected_output.get("rubric") is None:
            raise ValueError("expect_forecast: false needs a rubric stating what the answer must say instead")

    if expected_output.get("any_of") is not None:
        _validate_any_of(expected_output["any_of"])
        for index, spec in enumerate(_content_specs(expected_output)):
            _validate_content(spec, f"any_of[{index}]")
    else:
        _validate_content(expected_output, "expected_output")

    if expected_output.get("filters") is not None:
        _validate_filters(expected_output["filters"])
    if expected_output.get("forbid_date_datasets") is not None:
        _validate_dataset_ids("forbid_date_datasets", expected_output["forbid_date_datasets"])
    rubric = expected_output.get("rubric")
    if rubric is not None and (not isinstance(rubric, str) or not rubric.strip()):
        raise ValueError(f"rubric must be a non-empty string, got {rubric!r}")
    _validate_turns(expected_output)


def _date_attribute(viz_args: dict | None) -> tuple[str, str] | None:
    """The (dataset, granularity enum) the chart trends by, read from its view_by field.

    ``label/order_date.month`` and ``attribute/order_date.month`` both give
    ``("order_date", "MONTH")``: the agent's tools accept either. None when the chart has no
    date trend, or when the field is not one of the trend granularities.
    """
    viz = viz_args or {}
    query = viz.get("query")
    fields = query.get("fields") if isinstance(query, dict) else None
    if not isinstance(fields, dict):
        return None
    view_by = viz.get("view_by")
    aliases = view_by if isinstance(view_by, list) else []
    for alias in aliases:
        name = alias.get("field") if isinstance(alias, dict) else alias
        field_def = fields.get(name) if isinstance(name, str) else None
        using = field_def.get("using") if isinstance(field_def, dict) else field_def
        if not isinstance(using, str):
            continue
        if not using.startswith(("label/", "attribute/")):
            continue
        granularity = granularity_of(using)
        if granularity in _TREND_GRANULARITIES:
            return using.split("/", 1)[1].rpartition(".")[0], granularity
    return None


def _build_clarification_prompt(agent_message: str, expected_output: dict) -> str:
    """The simulated-user reply, mentioning only the hints the fixture actually supplies.

    An absent hint is dropped from the prompt entirely rather than asserted as a literal
    "None", which would answer a question the agent never asked with a wrong value.
    """
    hints: list[str] = []
    metric = expected_output.get("metric")
    if metric:
        hints.append(f"the measure to forecast is {metric if isinstance(metric, str) else ' or '.join(metric)}")
    period = expected_output.get("forecast_period")
    if period is not None:
        hints.append(f"the forecast horizon is {period} periods ahead")
    granularity = expected_output.get("granularity")
    if granularity:
        hints.append(f"the time granularity is {granularity}")
    # The agent often asks which date to trend by ("Order date or Date?"). Without this hint the
    # simulated user answers only the granularity and the agent asks again. The first listed
    # dataset is the answer; the others are only also accepted by the check.
    date_dataset = expected_output.get("date_dataset")
    if date_dataset:
        first = date_dataset if isinstance(date_dataset, str) else date_dataset[0]
        hints.append(f"the date dataset to trend by has the id {first}")
    # Both are scored when the fixture pins them, so withholding them here would let the
    # harness fail a run on a value it refused to supply: the agent asks which confidence
    # level to use, the simulated user guesses, and `confidence_correct` reports the guess
    # as the agent's error. `is not None` rather than a truth test -- a pinned
    # `forecast_seasonal: false` is an answer, and `0.0` would be a confidence level.
    confidence = expected_output.get("forecast_confidence")
    if confidence is not None:
        hints.append(f"the confidence level is {confidence}")
    seasonal = expected_output.get("forecast_seasonal")
    if seasonal is not None:
        hints.append(f"seasonality {'should' if seasonal else 'should not'} be modelled")
    reference = "; ".join(hints)
    return (
        f"You are simulating a user in a conversation with a BI assistant that forecasts metric "
        f"values. The assistant asked: '{agent_message}'. "
        + (f"For reference, {reference}. " if reference else "")
        + "Reply briefly as the user, answering whichever of those the assistant actually asked about."
    )


def generate_simulated_forecast_response(agent_message: str, expected_output: dict) -> str:
    """Generate a user reply to keep the forecasting conversation going (gpt-4o-mini).

    Always OpenAI regardless of the workspace's own model: this is harness plumbing, not the
    system under test.
    """
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("openai package is required for generate_simulated_forecast_response") from exc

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


def _extract_forecast_calls(
    tool_call_events: list[ToolCallEvent],
) -> tuple[dict | None, dict | None]:
    """Return (visualization_args, execute_result) for the LAST create/execute pair.

    A new create_adhoc_visualization clears any earlier execute result: that result belongs
    to the visualization it followed, not to this one. Picking the last of each
    independently would pair a fresh chart with a stale forecast.
    """
    viz_args: dict | None = None
    execute_result: dict | None = None
    for tc in tool_call_events:
        if tc.function_name == "create_adhoc_visualization":
            args = tc.parsed_arguments() or {}
            viz = args.get("visualization")
            viz_args = viz if isinstance(viz, dict) else args
            execute_result = None
        elif tc.function_name == "execute_forecast" and tc.result:
            execute_result = tc.parsed_result()
    return viz_args, execute_result


def _forecast_config(viz_args: dict | None) -> dict:
    config = (viz_args or {}).get("config")
    return config if isinstance(config, dict) else {}


def _metric_uris(viz_args: dict | None) -> set[str]:
    """The metric URIs the visualization measures, resolved through its field aliases.

    Deliberately not core.scoring.get_metric_uri_set: that takes a parsed
    CreatedVisualization, while this reads the raw tool-call arguments, where a field may be
    a bare URI string rather than an object.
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


def _rejected(tc: ToolCallEvent) -> bool:
    """Whether the tool refused the call: create_adhoc_visualization answers {"status": "error", ...}."""
    result = tc.parsed_result() if tc.result else None
    return isinstance(result, dict) and result.get("status") == "error"


def _charts(tool_call_events: list[ToolCallEvent]) -> list[dict]:
    """Every chart the tool accepted, in order, as _extract_forecast_calls reads one."""
    charts: list[dict] = []
    for tc in tool_call_events:
        if tc.function_name == "create_adhoc_visualization" and not _rejected(tc):
            args = tc.parsed_arguments() or {}
            viz = args.get("visualization") if isinstance(args, dict) else None
            charts.append(viz if isinstance(viz, dict) else args if isinstance(args, dict) else {})
    return charts


def _draws_forecast(chart: dict | None) -> bool:
    """Whether the chart shows a forecast: the forecast enabled on one measure over a date trend.

    A chart that splits the measure by another attribute is several series, and the UI draws no
    forecast for it, whatever its config says.
    """
    if _forecast_config(chart).get("forecast_enabled") is not True or _date_attribute(chart) is None:
        return False
    # _date_attribute found a trend, so the chart has query.fields.
    fields = (chart or {})["query"]["fields"]
    usings = [field.get("using") if isinstance(field, dict) else field for field in fields.values()]
    measures = [u for u in usings if isinstance(u, str) and u.startswith(("metric/", "fact/"))]
    splits = [
        u
        for u in usings
        if isinstance(u, str)
        and u.startswith(("label/", "attribute/"))
        and granularity_of(u) not in _TREND_GRANULARITIES
    ]
    return len(measures) == 1 and not splits


def _forecast_shown(tool_call_events: list[ToolCallEvent]) -> dict[str, bool]:
    """Whether the run showed the user a forecast.

    ``ran``: an execute_forecast call succeeded. ``unexecuted``: a chart that can carry a forecast
    (see ``_draws_forecast``) has it enabled and no execute_forecast followed it, so the user sees
    that chart as a forecast. A chart whose execute_forecast failed is not one: the tool refused it.
    """
    ran, unsettled = _settle_forecasts(tool_call_events)
    return {"ran": ran, "unexecuted": bool(unsettled)}


def _settle_forecasts(tool_call_events: list[ToolCallEvent]) -> tuple[bool, list[dict]]:
    """Whether an execute_forecast call succeeded, and the forecast charts no execute_forecast settled.

    An execute_forecast settles the chart its ``visualization_ref`` names, or the latest chart when it
    names none. The agent may build several charts before it runs any of them.
    """
    ran = False
    # The forecast charts no execute_forecast has settled yet, by ref. A chart without a ref gets a key of its own.
    unsettled: dict[object, dict] = {}
    latest: object = None
    for tc in tool_call_events:
        if tc.function_name == "create_adhoc_visualization":
            args = tc.parsed_arguments() or {}
            viz = args.get("visualization") if isinstance(args, dict) else None
            chart = viz if isinstance(viz, dict) else args if isinstance(args, dict) else {}
            created = tc.parsed_result() if tc.result else None
            ref = created.get("ref") if isinstance(created, dict) else None
            latest = ref if isinstance(ref, str) else object()
            # A chart the tool rejected is never shown.
            if not _rejected(tc) and _draws_forecast(chart):
                unsettled[latest] = chart
        elif tc.function_name == "execute_forecast" and tc.result:
            result = tc.parsed_result()
            ran = ran or (isinstance(result, dict) and result.get("success") is True)
            args = tc.parsed_arguments() or {}
            ref = args.get("visualization_ref") if isinstance(args, dict) else None
            unsettled.pop(latest if ref is None else ref, None)
    return ran, list(unsettled.values())


def _chart_filters(viz_args: dict | None) -> list[dict]:
    query = (viz_args or {}).get("query")
    filter_by = query.get("filter_by") if isinstance(query, dict) else None
    entries = filter_by.values() if isinstance(filter_by, dict) else filter_by if isinstance(filter_by, list) else []
    return [entry for entry in entries if isinstance(entry, dict)]


def _bare_id(using: object) -> object:
    """label/x and attribute/x name the same attribute in the agent's tools."""
    if isinstance(using, str) and using.startswith(("label/", "attribute/")):
        return using.split("/", 1)[1]
    return using


def _filter_matches(expected: dict, actual: dict) -> bool:
    if actual.get("type") != expected["type"]:
        return False
    if expected["type"] == "attribute_filter":
        state = "include" if "include" in expected else "exclude"
        # The arguments are read whether or not the tool accepted them, so the state may be anything.
        state_values = actual.get("state")
        if not isinstance(state_values, dict) or not all(
            isinstance(values, list | None) for values in (state_values.get("include"), state_values.get("exclude"))
        ):
            return False
        return _bare_id(actual.get("using")) == _bare_id(expected["using"]) and same_selection(
            selection_of(actual), (state, expected[state])
        )
    if expected.get("using") is not None and actual.get("using") != expected["using"]:
        return False
    # An absolute filter only: a relative one (from: -2) is a different range from today on.
    return all(_same_day(actual.get(bound), expected[bound]) for bound in ("from", "to") if bound in expected)


def _same_day(actual: object, expected: str) -> bool:
    """Whether a captured bound is the expected day, written as a date or a timestamp on that day."""
    if not isinstance(actual, str):
        return False
    try:
        day = date.fromisoformat(actual) if len(actual) == 10 else datetime.fromisoformat(actual).date()
    except ValueError:
        return False
    return day.isoformat() == expected


def _filters_met(expected: list[dict], viz_args: dict | None) -> bool:
    """Every expected filter is on the chart; the chart may carry others."""
    actual = _chart_filters(viz_args)
    return all(any(_filter_matches(entry, chart_filter) for chart_filter in actual) for entry in expected)


@dataclass
class ForecastEvaluation:
    """Scores for a single forecasting run.

    ``triggered``/``executed``/``success``/``turn_completed`` are the process checks every
    skill kind shares. ``forecast_enabled`` and the ``*_correct`` fields (period, metric,
    confidence, seasonal, granularity) are content checks, and each ``*_correct`` is True when
    the fixture did not ask for it -- an unstated
    expectation must not fail a run, and must not silently pass one either, which is why
    ``asserted`` records which of them the fixture actually pinned.

    The behaviour checks (``filters_correct``, ``not_run``, ``date_dataset_allowed``,
    ``rubric_passed``, ``answer_grounded``, ``turns_correct``) follow the same rule, by their expectation key in
    ``asserted``. With ``expect_forecast`` False the item gates on ``turn_completed`` and
    ``not_run`` in place of the forecast checks. An item with ``expect_forecast: "either"`` sets the
    field to whether the run showed a forecast, and is scored by that branch. ``unscored`` names the
    checks the harness could not grade (the judge gave no verdict): they read False, and
    ``judge_error`` says why.
    """

    triggered: bool
    executed: bool
    success: bool
    turn_completed: bool
    forecast_enabled: bool
    period_correct: bool
    metric_correct: bool
    confidence_correct: bool
    seasonal_correct: bool
    granularity_correct: bool
    asserted: list[str] = field(default_factory=list)
    disambiguated: bool = False
    # "order_date.month": what the chart trends by, for the report. None when it has no date trend.
    actual_date_attribute: str | None = None
    expect_forecast: bool = True
    filters_correct: bool = True
    not_run: bool = True
    date_dataset_allowed: bool = True
    rubric_passed: bool = True
    answer_grounded: bool = True
    turns_correct: bool = True
    # The any_of option the content checks are taken from; None without any_of.
    option_index: int | None = None
    unscored: tuple[str, ...] = ()
    judge_error: str | None = None
    # What each behaviour check compared, by score name.
    behaviour_detail: dict[str, Any] = field(default_factory=dict)

    @property
    def checks(self) -> dict[str, bool]:
        """Every check the run gates on, by score name. An unpinned check is not one."""
        if self.expect_forecast:
            checks = {
                "forecast_triggered": self.triggered,
                "forecast_executed": self.executed,
                "forecast_success": self.success,
                "forecast_turn_completed": self.turn_completed,
                "forecast_enabled": self.forecast_enabled,
            }
            checks.update({score: getattr(self, attr) for key, attr, score in _CONTENT_CHECKS if key in self.asserted})
        else:
            checks = {"forecast_turn_completed": self.turn_completed, "forecast_not_run": self.not_run}
        for key, attr, score in _BEHAVIOUR_CHECKS:
            if key in self.asserted:
                checks[score] = getattr(self, attr)
        return checks

    @property
    def strict_pass(self) -> bool:
        return all(self.checks.values())


# The behaviour checks: expectation key, field of ForecastEvaluation, published score.
_BEHAVIOUR_CHECKS = (
    ("filters", "filters_correct", "forecast_filters_correct"),
    ("forbid_date_datasets", "date_dataset_allowed", "forecast_date_dataset_allowed"),
    ("rubric", "rubric_passed", "forecast_rubric"),
    ("check_answer", "answer_grounded", "forecast_answer_grounded"),
    ("turns", "turns_correct", "forecast_turns_correct"),
)


@dataclass
class ForecastRunResult:
    """Outcome of one run (one conversation, up to max_iterations messages)."""

    conversation_id: str
    evaluation: ForecastEvaluation
    actual_visualization: dict | None
    actual_execute_result: dict | None
    turn_wall_clock_sec: float | None = None
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    # This run's own wall time, from just before its chat call to the end of its scoring.
    run_latency_s: float = 0.0
    # Why a conversation stopped early, for the run's label; None for a single question.
    exit_reason: LoopExit | None = None


@dataclass
class AgenticForecastSummary:
    """Aggregated outcome of K runs for one forecasting item."""

    run_results: list[ForecastRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: ForecastRunResult


@dataclass
class _Content:
    """The content checks of one expectation, by ForecastEvaluation field."""

    checks: dict[str, bool]
    asserted: list[str]

    @property
    def share(self) -> float:
        """The share of the option's own pinned checks that passed: an unpinned check passes trivially."""
        names = [_ASSERTED_FIELD[key] for key in self.asserted]
        return sum(self.checks[name] for name in names) / len(names) if names else 1.0


def _content_checks(viz_args: dict | None, spec: dict, date_attribute: tuple[str, str] | None) -> _Content:
    config = _forecast_config(viz_args)
    # The tool's defaults apply only to a chart it would run. Without forecast config nothing was
    # checked, so a pinned confidence or seasonality must not read as met. A null key is not config:
    # the strict schema makes the agent send every key, and the tool drops nulls before its own check.
    has_forecast_config = any(config.get(key) is not None for key in _FORECAST_KEYS)

    asserted: list[str] = []
    expected_period = spec.get("forecast_period")
    if expected_period is None:
        period_correct = True
    else:
        asserted.append("forecast_period")
        actual_period = config.get("forecast_period")
        period_correct = isinstance(actual_period, int | float) and float(actual_period) == float(expected_period)

    expected_metric = spec.get("metric")
    if not expected_metric:
        metric_correct = True
    else:
        asserted.append("metric")
        wanted = {expected_metric} if isinstance(expected_metric, str) else set(expected_metric)
        metric_correct = bool(_metric_uris(viz_args) & wanted)

    expected_confidence = spec.get("forecast_confidence")
    if expected_confidence is None:
        confidence_correct = True
    else:
        asserted.append("forecast_confidence")
        # An absent value runs at the tool's default, so it is that default, not a mismatch:
        # "with 95% confidence" is met by an agent that leaves the key out.
        actual_confidence = config.get("forecast_confidence")
        if actual_confidence is None and has_forecast_config:
            actual_confidence = _DEFAULT_CONFIDENCE
        confidence_correct = (
            isinstance(actual_confidence, int | float)
            and not isinstance(actual_confidence, bool)
            and float(actual_confidence) == float(expected_confidence)
        )

    expected_seasonal = spec.get("forecast_seasonal")
    if expected_seasonal is None:
        seasonal_correct = True
    else:
        asserted.append("forecast_seasonal")
        # The tool defaults seasonal to False, so an absent value means "not seasonal" --
        # reading it as a mismatch would fail an agent that simply left the default alone.
        actual_seasonal = config.get("forecast_seasonal")
        seasonal_correct = has_forecast_config and bool(actual_seasonal) == bool(expected_seasonal)

    expected_granularity = spec.get("granularity")
    if expected_granularity is None:
        granularity_correct = True
    else:
        asserted.append("granularity")
        expected_datasets = spec.get("date_dataset")
        if isinstance(expected_datasets, str):
            expected_datasets = [expected_datasets]
        granularity_correct = (
            date_attribute is not None
            and date_attribute[1] == str(expected_granularity).upper()
            and (not expected_datasets or date_attribute[0] in expected_datasets)
        )

    return _Content(
        checks={
            "period_correct": period_correct,
            "metric_correct": metric_correct,
            "confidence_correct": confidence_correct,
            "seasonal_correct": seasonal_correct,
            "granularity_correct": granularity_correct,
        },
        asserted=asserted,
    )


def _pick_option(contents: list[_Content]) -> int:
    """The first option every check of which passed, else the one with the largest share of its pinned
    checks passed (first on a tie)."""
    for index, content in enumerate(contents):
        if all(content.checks.values()):
            return index
    return max(range(len(contents)), key=lambda index: (contents[index].share, -index))


def _judge(judge: LLMJudge, rubric: str, question: str, transcript: list[tuple[str, str]]) -> JudgeVerdict:
    conversation = "\n\n".join(f"{role}: {text}" for role, text in transcript)
    try:
        return score_run(judge, input=question, expected_output=rubric, actual_output=conversation)
    except _judge_provider_errors() as exc:
        return JudgeVerdict(passed=False, reasoning="", error=f"{type(exc).__name__}: {exc}")


def _turn_pair(prior: list[ToolCallEvent], turn: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """The chart and the forecast of one turn of a conversation.

    The forecast must run in this turn, or a turn that changed nothing would pass on an earlier
    turn's. Its chart is the one its ``visualization_ref`` names, which may come from an earlier
    turn: by then the conversation holds several charts, and the newest need not be the one run.
    A turn with no chart and no forecast has neither.
    """
    charts: dict[str, dict] = {}
    for tc in prior + turn:
        if tc.function_name != "create_adhoc_visualization" or _rejected(tc):
            continue
        result = tc.parsed_result() if tc.result else None
        ref = result.get("ref") if isinstance(result, dict) else None
        args = tc.parsed_arguments() or {}
        viz = args.get("visualization") if isinstance(args, dict) else None
        if isinstance(ref, str):
            charts[ref] = viz if isinstance(viz, dict) else args if isinstance(args, dict) else {}
    executes = [tc for tc in turn if tc.function_name == "execute_forecast" and tc.result]
    if executes:
        args = executes[-1].parsed_arguments() or {}
        ref = args.get("visualization_ref") if isinstance(args, dict) else None
        if isinstance(ref, str) and ref in charts:
            result = executes[-1].parsed_result()
            return charts[ref], result if isinstance(result, dict) else {}
    viz_args, execute_result = _extract_forecast_calls(prior + turn)
    if not executes:
        execute_result = None
        if not any(tc.function_name == "create_adhoc_visualization" for tc in turn):
            viz_args = None
    return viz_args, execute_result


def _last_chart_draws_forecast(events: list[ToolCallEvent]) -> bool:
    """Whether the last chart the tool accepted shows a forecast: it draws one, and the tool did not refuse it.

    A chart whose execute_forecast answered success: false has no forecast to show, as in _forecast_shown.
    A run counts only for the chart its ``visualization_ref`` names, or the last chart when it names none,
    and the last run of that chart decides: a successful retry after a refusal shows the forecast again.
    """
    draws = False
    chart_draws = False
    last_ref: object = None
    for tc in events:
        if tc.function_name == "create_adhoc_visualization" and not _rejected(tc):
            args = tc.parsed_arguments() or {}
            viz = args.get("visualization") if isinstance(args, dict) else None
            chart_draws = _draws_forecast(viz if isinstance(viz, dict) else args if isinstance(args, dict) else {})
            draws = chart_draws
            result = tc.parsed_result() if tc.result else None
            last_ref = result.get("ref") if isinstance(result, dict) else None
        elif tc.function_name == "execute_forecast" and tc.result:
            result = tc.parsed_result()
            args = tc.parsed_arguments() or {}
            ref = args.get("visualization_ref") if isinstance(args, dict) else None
            if not isinstance(result, dict) or (ref is not None and ref != last_ref):
                continue
            if result.get("success") is False:
                draws = False
            elif result.get("success") is True:
                draws = chart_draws
    return draws


def _no_forecast_shown(prior: list[ToolCallEvent], turn: list[ToolCallEvent]) -> tuple[bool, dict[str, bool]]:
    """Whether a turn ran no forecast and left the user a chart that draws none.

    "Remove the forecast" is met by a new chart without one, not by words alone: the forecast chart
    of an earlier turn is still the one on screen.
    """
    turn_shown = _forecast_shown(turn)
    shown = _last_chart_draws_forecast(prior + turn)
    none_shown = not turn_shown["ran"] and not turn_shown["unexecuted"] and not shown
    return none_shown, {
        "forecast_ran": turn_shown["ran"],
        "forecast_chart_unexecuted": turn_shown["unexecuted"],
        "last_chart_draws_forecast": shown,
    }


def _turn_check(
    spec: dict, prior: list[ToolCallEvent], turn: list[ToolCallEvent], completed: bool
) -> tuple[bool, dict[str, Any]]:
    """Whether one checked turn of a conversation did what its expectation states, and what failed."""
    if spec.get("expect_forecast") is False:
        none_shown, detail = _no_forecast_shown(prior, turn)
        # A refusal or a question shows no forecast either; the turn asks for a chart without one.
        chart = any(tc.function_name == "create_adhoc_visualization" and not _rejected(tc) for tc in turn)
        return completed and chart and none_shown, {**detail, "answered": completed, "chart_created": chart}
    viz_args, execute_result = _turn_pair(prior, turn)
    checks = {
        "answered": completed,
        "executed": execute_result is not None,
        "success": isinstance(execute_result, dict) and execute_result.get("success") is True,
        "forecast_enabled": _forecast_config(viz_args).get("forecast_enabled") is True,
    }
    content = _content_checks(viz_args, spec, _date_attribute(viz_args))
    checks.update({_ASSERTED_FIELD[key]: content.checks[_ASSERTED_FIELD[key]] for key in content.asserted})
    if spec.get("filters") is not None:
        checks["filters_correct"] = _filters_met(spec["filters"], viz_args)
    failed = [name for name, ok in checks.items() if not ok]
    return not failed, {"failed": failed, "actual_forecast_config": _forecast_config(viz_args)}


def _shown_in_run(events: list[ToolCallEvent], viz_args: dict | None, execute_result: dict | None) -> dict[str, bool]:
    """``_forecast_shown`` of the run. A caller that passes no events still passes the scored pair."""
    shown = _forecast_shown(events)
    shown["ran"] = shown["ran"] or (isinstance(execute_result, dict) and execute_result.get("success") is True)
    if not events and execute_result is None:
        shown["unexecuted"] = _draws_forecast(viz_args)
    return shown


def _last_forecast_pair(events: list[ToolCallEvent]) -> tuple[dict | None, dict | None]:
    """The chart and execute_forecast result of the forecast the user saw.

    That is the last chart drawing a forecast whose execute_forecast succeeded, else the last chart drawing
    one. A rejected chart, or a plain chart drawn after the forecast, does not replace it.
    """
    last: tuple[dict | None, dict | None] = (None, None)
    last_ran: tuple[dict | None, dict | None] = (None, None)
    ref: object = None
    # The agent may build several charts and run each by its ref afterwards.
    by_ref: dict[str, dict] = {}
    for tc in events:
        if tc.function_name == "create_adhoc_visualization":
            args = tc.parsed_arguments() or {}
            viz = args.get("visualization") if isinstance(args, dict) else None
            chart = viz if isinstance(viz, dict) else args if isinstance(args, dict) else {}
            if _rejected(tc) or not _draws_forecast(chart):
                continue
            created = tc.parsed_result() if tc.result else None
            ref = created.get("ref") if isinstance(created, dict) else None
            if isinstance(ref, str):
                by_ref[ref] = chart
            last = (chart, None)
        elif tc.function_name == "execute_forecast" and tc.result and last[0] is not None:
            args = tc.parsed_arguments() or {}
            target = args.get("visualization_ref") if isinstance(args, dict) else None
            latest = target is None or target == ref
            chart = last[0] if latest else by_ref.get(target) if isinstance(target, str) else None
            if chart is None:
                continue
            result = tc.parsed_result()
            if latest:
                last = (chart, result)
            if isinstance(result, dict) and result.get("success") is True:
                last_ran = (chart, result)
    return last_ran if last_ran[0] is not None else last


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
    final_turn_events: list[ToolCallEvent] | None = None,
    turn_results: list[dict[str, Any]] | None = None,
) -> ForecastEvaluation:
    """Score one run. ``events`` are every tool call of the run, ``answer`` the text of its last turn.

    A conversation (an item with ``turns``) passes ``final_turn_events``, the tool calls of its last
    turn, and ``turn_results``, the checks of its earlier turns. A single question passes neither.
    """
    events = events or []
    flag = expected_output.get("expect_forecast")
    shown: dict[str, bool] | None = None
    if flag == _EITHER:
        shown = _shown_in_run(events, viz_args, execute_result)
        expect_forecast = shown["ran"] or shown["unexecuted"]
        if expect_forecast and events:
            # A forecast chart nobody ran is on screen next to any forecast that ran: score it, so the run fails.
            unsettled = _settle_forecasts(events)[1]
            viz_args, execute_result = (unsettled[-1], None) if unsettled else _last_forecast_pair(events)
    else:
        expect_forecast = flag is not False
    triggered = execute_result is not None or viz_args is not None
    executed = execute_result is not None
    success = executed and execute_result.get("success") is True
    # None is "not set", which the tool treats as disabled -- only an explicit true enables it.
    forecast_enabled = _forecast_config(viz_args).get("forecast_enabled") is True
    date_attribute = _date_attribute(viz_args)

    specs = _content_specs(expected_output)
    contents = [_content_checks(viz_args, spec, date_attribute) for spec in specs]
    option_index = _pick_option(contents)
    content = contents[option_index]
    asserted = list(content.asserted)
    detail: dict[str, Any] = {}
    unscored: list[str] = []
    judge_error: str | None = None

    if flag == _EITHER:
        detail["forecast_either"] = {"forecast_shown": expect_forecast}
        if not expect_forecast:
            # Nothing on this branch checks the content keys.
            asserted = [key for key in asserted if key not in _ASSERTED_FIELD]
    not_run = True
    if not expect_forecast and final_turn_events is not None:
        asserted.append("expect_forecast")
        none_shown, shown_detail = _no_forecast_shown(events[: len(events) - len(final_turn_events)], final_turn_events)
        not_run = turn_completed and none_shown
        detail["forecast_not_run"] = {**shown_detail, "answered": turn_completed}
    elif not expect_forecast:
        asserted.append("expect_forecast")
        shown = shown or _shown_in_run(events, viz_args, execute_result)
        # A run whose chat failed before any complete answer proves no refusal.
        not_run = turn_completed and not shown["ran"] and not shown["unexecuted"]
        detail["forecast_not_run"] = {
            "forecast_ran": shown["ran"],
            "forecast_chart_unexecuted": shown["unexecuted"],
            "answered": turn_completed,
        }

    filters_correct = True
    expected_filters = expected_output.get("filters")
    # Under "either", a run without a forecast has no chart to carry them.
    if expected_filters is not None and expect_forecast:
        asserted.append("filters")
        filters_correct = _filters_met(expected_filters, viz_args)
        detail["forecast_filters_correct"] = {"expected": expected_filters, "actual": _chart_filters(viz_args)}

    date_dataset_allowed = True
    forbidden = expected_output.get("forbid_date_datasets")
    if forbidden is not None:
        asserted.append("forbid_date_datasets")
        forbidden = {forbidden} if isinstance(forbidden, str) else set(forbidden)
        # The scored chart stands in only for a caller that passes no events.
        charts = _charts(events) if events else ([viz_args] if viz_args else [])
        trends = [attribute for attribute in (_date_attribute(chart) for chart in charts) if attribute]
        used = sorted({dataset for dataset, _ in trends} & forbidden)
        date_dataset_allowed = not used
        detail["forecast_date_dataset_allowed"] = {"forbidden_used": used}

    rubric_passed = True
    rubric = expected_output.get("rubric")
    if rubric is not None:
        asserted.append("rubric")
        if judge is None:
            rubric_passed = False
            unscored.append("forecast_rubric")
            judge_error = "no judge to grade the rubric"
        else:
            if flag == _EITHER:
                # The judge sees only the words: a forecast value the tool never computed would read as one.
                # A forecast chart shown without execute_forecast computed nothing.
                ran = bool(shown and shown["ran"])
                state = "none" if not ran else "partly" if shown and shown["unexecuted"] else "computed"
                rubric = f"{rubric} {_EITHER_RUN_FACT[state]}"
            # A caller that passes no transcript has the question and the answer of one turn.
            verdict = _judge(judge, rubric, question, transcript or [("User", question), ("Assistant", answer)])
            rubric_passed = verdict.passed and verdict.error is None
            if verdict.error is not None:
                unscored.append("forecast_rubric")
                judge_error = f"judge gave no verdict: {verdict.error}"
            else:
                detail["forecast_rubric"] = {"reasoning": verdict.reasoning}

    answer_grounded = True
    if expected_output.get("check_answer") is True and expect_forecast:
        asserted.append("check_answer")
        answer_grounded, detail["forecast_answer_grounded"] = check_answer_grounded(execute_result, answer)

    turns_correct = True
    if turn_results:
        asserted.append("turns")
        turns_correct = all(result["ok"] for result in turn_results)
        detail["forecast_turns_correct"] = {
            "first_failed_turn": next((r["turn"] for r in turn_results if not r["ok"]), None),
            "turns": turn_results,
        }

    return ForecastEvaluation(
        triggered=triggered,
        executed=executed,
        success=success,
        turn_completed=turn_completed,
        forecast_enabled=forecast_enabled,
        **content.checks,
        asserted=asserted,
        disambiguated=disambiguated,
        actual_date_attribute=f"{date_attribute[0]}.{date_attribute[1].lower()}" if date_attribute else None,
        expect_forecast=expect_forecast,
        filters_correct=filters_correct,
        not_run=not_run,
        date_dataset_allowed=date_dataset_allowed,
        rubric_passed=rubric_passed,
        answer_grounded=answer_grounded,
        turns_correct=turns_correct,
        option_index=option_index if expected_output.get("any_of") is not None and expect_forecast else None,
        unscored=tuple(unscored),
        judge_error=judge_error,
        behaviour_detail=detail,
    )


@dataclass(frozen=True)
class _PlannedTurn:
    """One user turn of a conversation item: its message, what is checked after it, and how it is run."""

    message: str
    # The expectation checked right after this turn. None for the last turn, which the item's own
    # keys check; validation gives every other turn one.
    expected: dict | None
    # Whether the turn waits for a forecast: the simulated user answers its questions until one runs.
    waits: bool
    # The fields the simulated user answers this turn's questions from.
    hints: dict


def _conversation_plan(question: str, expected_output: dict) -> list[_PlannedTurn]:
    """The turns of a conversation item: the question with ``first_turn``, then each of ``turns``."""
    entries: list[dict] = [{"message": question, "expected": expected_output.get("first_turn")}]
    entries += [{"message": entry} if isinstance(entry, str) else entry for entry in expected_output["turns"]]
    plan: list[_PlannedTurn] = []
    for index, entry in enumerate(entries):
        if index == len(entries) - 1:
            waits = expected_output.get("expect_forecast") is not False
            plan.append(_PlannedTurn(entry["message"], None, waits, _content_specs(expected_output)[0]))
            continue
        expected = entry.get("expected")
        waits = expected is not None and expected.get("expect_forecast") is not False
        hints = {key: value for key, value in (expected or {}).items() if key in _CONTENT_KEYS}
        plan.append(_PlannedTurn(entry["message"], expected, waits, hints))
    return plan


def run_agentic_forecasting(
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
) -> AgenticForecastSummary:
    """Run the forecasting agentic evaluation K times and return a summary.

    A run ends as soon as execute_forecast returns, which is the goal signal. Short of that
    it keeps sending simulated replies up to ``max_iterations``, with no attempt to classify
    whether the agent's text was really a question: missing a genuine clarifying question
    hard-fails the run, while answering a final answer costs one harmless extra turn.

    An item with ``expect_forecast: false`` or ``"either"`` ends at the agent's first answer instead: a
    simulated reply would only push it towards a forecast.

    An item with ``turns`` is a conversation and runs in ``_run_turns`` instead. Each turn sends its
    message. A turn that expects a forecast takes up to ``max_iterations - 1`` simulated replies to
    reach one, as a single question does; any other turn takes the agent's first answer, so a turn
    that asks for a forecast needs an expectation. The last turn is scored by the item's own keys.
    Turns are numbered from 1, the question.

    Raises:
        ImportError, OSError: The item has a rubric and the LLM judge cannot be built.
    """
    if k < 1:
        raise ValueError(f"k must be >= 1, got {k}")
    _validate_expectation(expected_output)
    # A run that need not forecast ends at the first answer.
    flag = expected_output.get("expect_forecast")
    ends_at_first_answer = flag is False or flag == _EITHER
    # The simulated user answers from one whole any_of option, so its answers fit the checks of one.
    hint_source = _content_specs(expected_output)[0]
    # Built before the first request: a missing judge is a setup error, not one to find after every run.
    judge = (
        LLMJudge(_RUBRIC_STEPS, model=os.environ.get(JUDGE_MODEL_ENV_VAR, "").strip() or _RUBRIC_JUDGE_MODEL)
        if expected_output.get("rubric") is not None
        else None
    )
    run_results: list[ForecastRunResult] = []
    client = ChatClient(
        host=host,
        token=token,
        workspace_id=workspace_id,
        reasoning_effort=reasoning_effort,
        agent_id=agent_id,
        user_context=user_context,
    )

    def _run_once(conv_id: str) -> ForecastRunResult:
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
        for iteration in range(max_iterations):
            # The answer of this turn only: a turn whose chat failed has none to ground a forecast on.
            answer = ""
            try:
                chat_result = client.send_message(conv_id, current_question)
            except (ChatError, httpx.HTTPError) as exc:
                # Chat faults only: ChatError is what ChatClient raises on purpose (a mid-stream
                # drop included), httpx.HTTPError a request that failed before its stream began, such
                # as a connect error or a 5xx past its retries. Anything else is a bug in this package
                # and must surface, not end the run as if GoodData had failed.
                _log.warning("Forecast send_message failed for conversation %s: %s", conv_id, exc)
                partial = getattr(exc, "partial_result", None)
                if partial is not None:
                    reasoning_steps.extend(partial.reasoning_steps or [])
                    response_id = partial.response_id or response_id
                    _accumulate(partial)
                    viz_args, execute_result = _extract_forecast_calls(all_tool_call_events)
                turn_completed = False
                break
            reasoning_steps.extend(chat_result.reasoning_steps or [])
            response_id = chat_result.response_id or response_id
            _accumulate(chat_result)
            # Over every turn so far, not just this one: the agent may build the chart on
            # one turn and forecast on the next, and reading a single turn would drop the
            # visualization the forecast actually ran on.
            viz_args, execute_result = _extract_forecast_calls(all_tool_call_events)
            response_text = render_answer_text(chat_result)
            answer = response_text
            if response_text:
                transcript.append(("Assistant", response_text))
            turn_completed = chat_result.stream_ended and bool(response_text)
            if execute_result is not None:
                # The turn that actually forecast, not an earlier disambiguation turn.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                break
            if not response_text:
                break
            if ends_at_first_answer:
                # The answer without a forecast is the goal.
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                break
            if iteration >= max_iterations - 1:
                break
            try:
                current_question = generate_simulated_forecast_response(response_text, hint_source)
                transcript.append(("User", current_question))
                disambiguated = True
            except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                _log.warning("Simulated forecast user reply failed for conversation %s: %s", conv_id, exc)
                break

        return ForecastRunResult(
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
            ),
            actual_visualization=viz_args,
            actual_execute_result=execute_result,
            turn_wall_clock_sec=turn_wall_clock_sec,
            reasoning_steps=reasoning_steps,
            response_id=response_id,
            tool_call_events=all_tool_call_events,
            reasoning_step_events=all_reasoning_step_events,
            run_latency_s=time.monotonic() - run_started,
        )

    def _run_turns(conv_id: str) -> ForecastRunResult:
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
            events: list[ToolCallEvent] = []
            current = turn.message
            completed = False
            stopped = False
            for reply in range(replies_per_turn + 1):
                transcript.append(("User", current))
                answer = ""
                try:
                    chat_result = client.send_message(conv_id, current)
                except (ChatError, httpx.HTTPError) as exc:
                    # Chat faults only: ChatError is what ChatClient raises on purpose (a mid-stream
                    # drop included), httpx.HTTPError a request that failed before its stream began, such
                    # as a connect error or a 5xx past its retries. Anything else is a bug in this package
                    # and must surface, not end the run as if GoodData had failed.
                    _log.warning("Forecast send_message failed for conversation %s: %s", conv_id, exc)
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
                # A reply that is a chart without prose is an answer too.
                shows_chart = bool(_charts(chat_result.tool_call_events or []))
                completed = chat_result.stream_ended and (bool(answer) or shows_chart)
                turn_wall_clock_sec = chat_result.turn_wall_clock_sec
                forecast_ran = any(tc.function_name == "execute_forecast" and tc.result for tc in events)
                # A reply cut off before the stream ended is not one to answer: the turn ends incomplete.
                if (
                    forecast_ran
                    or not turn.waits
                    or not answer
                    or not chat_result.stream_ended
                    or reply == replies_per_turn
                ):
                    break
                try:
                    current = generate_simulated_forecast_response(answer, turn.hints)
                    disambiguated = True
                except Exception as exc:  # noqa: BLE001 -- harness-side fault; end only this run
                    _log.warning("Simulated forecast user reply failed for conversation %s: %s", conv_id, exc)
                    stopped = True
                    exit_reason = LoopExit.SIMULATED_USER_FAILED
                    break
            turn_events.append(events)
            turn_completed.append(completed)
            # A later turn builds on this one, so a turn that broke off ends the conversation.
            if stopped or not completed:
                break

        reached_last = len(turn_events) == len(plan)
        final_events = turn_events[-1] if reached_last else []
        prior = [tc for events in turn_events[:-1] for tc in events] if reached_last else all_tool_call_events
        if reached_last:
            viz_args, execute_result = _turn_pair(prior, final_events)
        else:
            viz_args, execute_result = _extract_forecast_calls(all_tool_call_events)[0], None
        turn_results: list[dict[str, Any]] = []
        for index, turn in enumerate(plan[:-1]):
            if index < len(turn_events):
                before = [tc for events in turn_events[:index] for tc in events]
                spec = turn.expected or {}
                ok, turn_detail = _turn_check(spec, before, turn_events[index], turn_completed[index])
            else:
                ok, turn_detail = False, {"reached": False}
            turn_results.append({"turn": index + 1, "message": turn.message, "ok": ok, **turn_detail})

        return ForecastRunResult(
            conversation_id=conv_id,
            evaluation=_evaluate_run(
                viz_args,
                execute_result,
                expected_output,
                reached_last and turn_completed[-1],
                disambiguated,
                events=all_tool_call_events,
                answer=answer if reached_last else "",
                question=question,
                transcript=transcript,
                judge=judge,
                final_turn_events=final_events,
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
    # A passing run first: an any_of option that pins fewer keys gives a run fewer checks to pass.
    best = max(
        run_results,
        key=lambda r: (
            r.evaluation.strict_pass,
            # A graded failure describes the item better than a run the judge could not grade.
            _harness_error_of(r) is None,
            sum(r.evaluation.checks.values()) / len(r.evaluation.checks),
        ),
    )
    return AgenticForecastSummary(
        run_results=run_results,
        pass_at_k=pass_at_k,
        pass_power_k=pass_power_k,
        best=best,
    )


class ForecastingAssertionError(AgenticAssertionError):
    """Raised when a forecasting evaluation fails."""


def _detail(best: ForecastRunResult) -> dict[str, Any]:
    ev = best.evaluation
    # Every boolean here counts in ItemReport.quality_score. An unpinned period, metric, confidence or
    # seasonality reads True; granularity and the behaviour checks are left out unless pinned.
    if ev.expect_forecast:
        checks: dict[str, bool] = {
            "triggered": ev.triggered,
            "executed": ev.executed,
            "success": ev.success,
            "turn_completed": ev.turn_completed,
            "forecast_enabled": ev.forecast_enabled,
            "period_correct": ev.period_correct,
            "metric_correct": ev.metric_correct,
            "confidence_correct": ev.confidence_correct,
            "seasonal_correct": ev.seasonal_correct,
            # Only when pinned: an always-true key would raise the score of every item that does
            # not pin a granularity.
            **({"granularity_correct": ev.granularity_correct} if "granularity" in ev.asserted else {}),
        }
    else:
        checks = {"turn_completed": ev.turn_completed, "not_run": ev.not_run}
    checks.update(
        {
            score.removeprefix("forecast_"): getattr(ev, attr)
            for key, attr, score in _BEHAVIOUR_CHECKS
            if key in ev.asserted and score not in ev.unscored
        }
    )
    return {
        **checks,
        # Which checks the fixture pinned. Without it a run where nothing was
        # asserted is indistinguishable in the report from one where everything matched.
        "asserted": ev.asserted,
        # A single question that expects no forecast ends before any simulated reply, so it reports none;
        # a conversation can reply in an earlier turn.
        **({"disambiguated": ev.disambiguated} if ev.expect_forecast or ev.disambiguated else {}),
        **({"any_of_option": ev.option_index} if ev.option_index is not None else {}),
        **({"behaviour_detail": ev.behaviour_detail} if ev.behaviour_detail else {}),
        **({"judge_error": ev.judge_error} if ev.judge_error else {}),
        "actual_forecast_config": _forecast_config(best.actual_visualization),
        "actual_metrics": sorted(_metric_uris(best.actual_visualization)),
        "actual_date_attribute": ev.actual_date_attribute,
        "actual_execute_result": best.actual_execute_result,
        "latency_breakdown": build_latency_breakdown(best.tool_call_events, best.reasoning_step_events),
    }


def _harness_error_of(run: ForecastRunResult) -> str | None:
    """The judge failure, only when it is what left the run without a verdict.

    A run that failed a check the harness did grade is a FAIL whatever the rubric would have said.
    """
    ev = run.evaluation
    if not ev.judge_error:
        return None
    graded = [ok for name, ok in ev.checks.items() if name not in ev.unscored]
    return ev.judge_error if all(graded) else None


def evaluate_agentic_forecasting(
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
    dataset_name: str = "forecasting",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    user_context: dict | None = None,
) -> AgenticEvalOutcome:
    """Run forecasting evaluation, log to Langfuse, and raise ForecastingAssertionError on failure."""
    # Before the trace window opens: a malformed item must fail without touching Langfuse or the chat.
    _validate_expectation(expected_output)
    langfuse, window_start = open_trace_window(langfuse)
    summary = run_agentic_forecasting(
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
                with ctx.observe(pt, run_idx) as tid:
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
            dataset_item_id=dataset_item_id,
            conversation_ids=[r.conversation_id for r in summary.run_results],
            window_start=window_start,
            window_end=window_end,
            suffix_runs=len(summary.run_results) > 1,
            write_scores=_write_scores,
            # The question this run answered, so a score is readable without resolving the
            # conversation back to its item.
            item_input=question,
        )

    best = summary.best
    ev = best.evaluation
    detail = _detail(best)
    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)
    # The run labels say which runs did not pass, so an item's failed_runs and its counts
    # cannot disagree about which runs failed.
    failed_runs = build_failed_runs(summary.run_results, labels=run_labels, detail=_detail)

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs)
        checks = ", ".join(f"{name}={value}" for name, value in detail.items() if isinstance(value, bool))
        message = (
            f"Forecasting assertion failed. {gate_note} strict_pass={ev.strict_pass} ({checks}). "
            f"Actual date attribute: {ev.actual_date_attribute}. "
            f"Actual forecast config: {detail['actual_forecast_config']}. "
            f"Actual execute result: {best.actual_execute_result}."
        )
        raise_agentic_failure(
            ForecastingAssertionError,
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
