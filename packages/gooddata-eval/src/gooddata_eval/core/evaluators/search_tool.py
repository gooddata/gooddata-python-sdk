# (C) 2026 GoodData Corporation
"""Evaluator for search_tool: agent must call the catalog search with expected parameters."""

from gooddata_eval.core._expectation import check_search_lists, is_exact_string, require_object
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.models import ChatResult, DatasetItem, timeline_detail


def _normalize_str_list(value: object, *, lowercase: bool = False) -> list[str]:
    # Arguments come from raw model-emitted JSON. The search_objects schema
    # declares keywords/object_types as list[str], but a malformed tool call may
    # send a non-list or non-string entries. Drop the offending entries defensively
    # so bad input can't raise (.lower()/sorted() on a non-str) and abort the whole
    # evaluation run; a non-list collapses to [] and the surviving strings are
    # still compared normally.
    if not isinstance(value, list):
        return []
    items = [item for item in value if isinstance(item, str)]
    return sorted(item.lower() if lowercase else item for item in items)


def _args_match(actual_args: dict, expected_args: dict) -> bool:
    # Only keywords and object_types determine semantic correctness.
    # limit is optional with a server-side default; emit_widget was renamed to
    # user_requested_search in the tool schema — neither affects search quality.
    actual_kw = _normalize_str_list(actual_args.get("keywords"), lowercase=True)
    expected_kw = _normalize_str_list(expected_args.get("keywords"), lowercase=True)
    if actual_kw != expected_kw:
        return False
    # object_types is compared case-sensitively (no lowercase=True): they are
    # controlled ObjectType StrEnum values the model emits verbatim ("metric",
    # "dashboard"), so a case mismatch is a genuine error, not a formatting quirk.
    return _normalize_str_list(actual_args.get("object_types")) == _normalize_str_list(
        expected_args.get("object_types")
    )


class SearchToolEvaluator:
    test_kind = "search_tool"

    def evaluate(self, item: DatasetItem, chat_result: ChatResult) -> ItemEvaluation:
        expected_call = (item.expected_output or {}).get("tool_call", {})
        expected_fn = expected_call.get("function_name", "search_objects")
        expected_args = expected_call.get("function_arguments", {})

        matching_events = [ev for ev in chat_result.tool_call_events if ev.function_name == expected_fn]
        tool_selection = len(matching_events) > 0
        tool_correctness = any(_args_match(ev.parsed_arguments(), expected_args) for ev in matching_events)

        # tool_selection is the hard gate; tool_correctness is scored but not blocking
        return ItemEvaluation(
            passed=tool_selection,
            rank_key=(int(tool_selection), int(tool_correctness)),
            detail={
                "tool_selection": tool_selection,
                "tool_correctness": tool_correctness,
                "expected_function": expected_fn,
                "calls_found": len(matching_events),
                **timeline_detail(chat_result.tool_call_events, chat_result.reasoning_step_events),
            },
        )


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    call = require_object(item).get("tool_call")
    if not isinstance(call, dict) or not call:
        raise ValueError(f"tool_call must be an object with the expected call, got {call!r}")
    if "function_name" in call and not is_exact_string(call["function_name"]):
        raise ValueError(f"tool_call.function_name must be the name of a tool, got {call['function_name']!r}")
    arguments = call.get("function_arguments", {})
    if not isinstance(arguments, dict):
        raise ValueError(f"tool_call.function_arguments must be an object, got {arguments!r}")
    check_search_lists(arguments)
