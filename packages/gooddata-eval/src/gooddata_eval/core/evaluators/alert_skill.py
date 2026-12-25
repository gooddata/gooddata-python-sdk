# (C) 2026 GoodData Corporation
"""Evaluator for alert_skill: agent must create the correct metric alert."""

import re
from typing import Any

from gooddata_eval.core._expectation import is_number, refuse_padded_keys, require_object
from gooddata_eval.core.evaluators._deep_subset import deep_subset
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.models import ChatResult, DatasetItem, build_latency_breakdown

_TRIGGER_MAP = {"Every time": "ALWAYS", "One time": "ONCE"}
# The keys `evaluate` reads; an item that states none of them passes on any alert.
_GRADED_KEYS = frozenset(
    {"Operator", "Threshold", "Threshold_from", "Threshold_to", "Trigger", "Filters", "Metric", "Recipient(s)"}
)
# Other spellings of them, lower-cased: `agentic_alert_skill` reads these, `evaluate` does not.
_UNREAD_SPELLINGS = {**{key.lower(): key for key in _GRADED_KEYS}, "recipients": "Recipient(s)", "metric_id": "Metric"}


def _coerce_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_metric_id(metric_str: str) -> str | None:
    match = re.search(r"\(([^)]+)\)\s*$", metric_str)
    return match.group(1) if match else None


def _extract_automation_id(tool_event) -> str | None:
    """Real server-assigned id of the automation this call created.

    Mirrors ``core/agentic/alert_skill.py``'s ``_created_alert_id`` — the id
    lives in the tool *result* (what the server assigned), not the tool call
    *arguments* (what the agent asked for).
    """
    result_data = tool_event.parsed_result()
    if not isinstance(result_data, dict):
        return None
    nested_data = result_data.get("data")
    return result_data.get("id") or (nested_data.get("id") if isinstance(nested_data, dict) else None)


def _check_threshold(expected: dict, actual_args: dict) -> bool:
    operator = expected.get("Operator", "")
    if operator == "ANOMALY":
        return True
    if "Threshold_from" in expected or "Threshold_to" in expected:
        exp_from = _coerce_number(expected.get("Threshold_from"))
        exp_to = _coerce_number(expected.get("Threshold_to"))
        act_from = _coerce_number(
            actual_args["threshold_from"] if "threshold_from" in actual_args else actual_args.get("from")
        )
        act_to = _coerce_number(actual_args["threshold_to"] if "threshold_to" in actual_args else actual_args.get("to"))
        return exp_from == act_from and exp_to == act_to
    if "Threshold" in expected:
        exp = _coerce_number(expected["Threshold"])
        act = _coerce_number(actual_args["threshold"] if "threshold" in actual_args else actual_args.get("value"))
        return exp == act
    return True


class AlertSkillEvaluator:
    test_kind = "alert_skill"

    def evaluate(self, item: DatasetItem, chat_result: ChatResult) -> ItemEvaluation:
        expected = item.expected_output
        tool_event = next(
            (ev for ev in chat_result.tool_call_events if ev.function_name == "create_metric_alert"),
            None,
        )

        if tool_event is None:
            return ItemEvaluation(
                passed=False,
                rank_key=(False,) * 7,
                detail={
                    "alert_created": False,
                    "automation_id": None,
                    "latency_breakdown": build_latency_breakdown(
                        chat_result.tool_call_events, chat_result.reasoning_step_events
                    ),
                },
            )

        args = tool_event.parsed_arguments()
        automation_id = _extract_automation_id(tool_event)

        operator_correct = True
        threshold_correct = True
        trigger_correct = True
        filters_correct = True
        metric_correct = True
        recipients_correct = True

        if "Operator" in expected:
            operator_correct = args.get("operator") == expected["Operator"]

        if any(k in expected for k in ("Threshold", "Threshold_from", "Threshold_to")):
            threshold_correct = _check_threshold(expected, args)

        if "Trigger" in expected:
            expected_trigger = _TRIGGER_MAP.get(expected["Trigger"], expected["Trigger"])
            # Omitted/null trigger persists as the product default ALWAYS ("Every time").
            actual_trigger = args.get("trigger") or "ALWAYS"
            trigger_correct = actual_trigger == expected_trigger

        if "Filters" in expected:
            actual_filters = args.get("filters") or []
            filters_correct = deep_subset(expected["Filters"], actual_filters)

        if "Metric" in expected:
            expected_id = _extract_metric_id(expected["Metric"])
            actual_metric = args.get("metric") or args.get("metricId") or args.get("metric_id")
            metric_correct = expected_id is not None and actual_metric == expected_id

        if "Recipient(s)" in expected:
            exp_recips = sorted(r.strip() for r in expected["Recipient(s)"].split(",") if r.strip())
            act_recips = sorted(args.get("recipients") or args.get("externalRecipients") or [])
            recipients_correct = exp_recips == act_recips

        passed = all(
            [
                operator_correct,
                threshold_correct,
                trigger_correct,
                filters_correct,
                metric_correct,
                recipients_correct,
            ]
        )

        return ItemEvaluation(
            passed=passed,
            rank_key=(
                passed,
                int(operator_correct),
                int(threshold_correct),
                int(trigger_correct),
                int(filters_correct),
                int(metric_correct),
                int(recipients_correct),
            ),
            detail={
                "alert_created": True,
                "operator_correct": operator_correct,
                "threshold_correct": threshold_correct,
                "trigger_correct": trigger_correct,
                "filters_correct": filters_correct,
                "metric_correct": metric_correct,
                "recipients_correct": recipients_correct,
                # Real server-assigned id of the automation this run created —
                # lets a caller (e.g. a cleanup step) delete the exact object
                # created instead of diffing the workspace catalog before/after.
                "automation_id": automation_id,
                "latency_breakdown": build_latency_breakdown(
                    chat_result.tool_call_events, chat_result.reasoning_step_events
                ),
            },
        )


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    expected = require_object(item)
    refuse_padded_keys(expected)
    for key, value in expected.items():
        graded = _UNREAD_SPELLINGS.get(str(key).lower(), key)
        if value is not None and expected.get(graded) is None:
            raise ValueError(f"this kind does not read the key {key!r}; write it as {graded!r}")
    if not _GRADED_KEYS & set(expected):
        raise ValueError(f"expected_output states none of the graded keys {sorted(_GRADED_KEYS)}")
    for key in ("Operator", "Metric", "Recipient(s)", "Trigger"):
        if not isinstance(expected.get(key, ""), str):
            raise ValueError(f"{key} must be a string, got {expected[key]!r}")
    if "Metric" in expected and _extract_metric_id(expected["Metric"]) is None:
        raise ValueError(
            f"Metric must end with the metric id, as in 'Net Sales (net_sales)', got {expected['Metric']!r}"
        )
    if not isinstance(expected.get("Filters", []), list):
        raise ValueError(f"Filters must be a list, got {expected['Filters']!r}")
    is_range = "Threshold_from" in expected or "Threshold_to" in expected
    read = ("Threshold_from", "Threshold_to") if is_range else ("Threshold",)
    if expected.get("Operator") == "ANOMALY":
        return  # Its thresholds are not graded.
    if is_range and expected.get("Threshold") is not None and all(expected.get(key) is None for key in read):
        raise ValueError("Threshold is not read next to Threshold_from or Threshold_to, and those state no value")
    for key in read:
        # Read as "no threshold", which an alert without one would match.
        if expected.get(key) is not None and not is_number(expected[key]):
            raise ValueError(f"{key} must be a number, got {expected[key]!r}")
