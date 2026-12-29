# (C) 2026 GoodData Corporation
"""`gd-eval validate` and `validate_item`: one valid and one invalid item of every test kind."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from gooddata_eval.cli import agentic_runner
from gooddata_eval.cli import main as cli_main
from gooddata_eval.cli.agentic_runner import AGENTIC_TEST_KINDS, _dispatch_agentic
from gooddata_eval.core import validation
from gooddata_eval.core.agentic._search_expectation import check_arguments
from gooddata_eval.core.evaluators import _EAGER_EVALUATORS, _LAZY_EVALUATOR_MODULES, get_evaluator
from gooddata_eval.core.evaluators.visualization import check_every_part_is_read
from gooddata_eval.core.models import ChatResult, DatasetItem
from gooddata_eval.core.runner import _run_one_item
from gooddata_eval.core.validation import validate_item

from tests._fixtures import fixture_object

_CHART = {
    "id": "v1",
    "type": "table",
    "query": {"fields": {"m1": {"using": "metric/revenue"}}, "filter_by": {}},
    "metrics": ["m1"],
    "view_by": [],
}
# `sort_by`, misspelt.
_MISSORTED = {**_CHART, "query": {**_CHART["query"], "sorts": []}}
_TURN = {"turn_id": "t1", "message": "Show revenue", "expected_skill": "visualization"}
_FIXTURE = {"id": "c1", "expected_skills": ["visualization"], "turns": [_TURN]}
_DASHBOARD = {"type": "dashboard", "visualizations": [{"id": "revenue_trend"}]}
_WIDGETS = {"view": {"dashboard": {"widgets": []}}}
_SEARCH_INPUT = {"object_types": ["metric"], "deep_search": False}

# kind -> (fields of a valid item, fields that make it invalid, part of the reason)
_CASES: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    "visualization": (
        {"expected_output": {"visualization": _CHART}},
        {"expected_output": {"visualisation": _CHART}},
        "visualisation",
    ),
    "metric_skill": (
        {"expected_output": {"maql": "SELECT {metric/revenue}", "format": "#,##0"}},
        {"expected_output": {"format": "#,##0"}},
        "maql must be",
    ),
    "alert_skill": (
        {"expected_output": {"Operator": "GREATER_THAN", "Threshold": 5}},
        {"expected_output": {"Operater": "GREATER_THAN"}},
        "none of the graded keys",
    ),
    "search_tool": (
        {"expected_output": {"tool_call": {"function_arguments": {"keywords": ["revenue"]}}}},
        {"expected_output": {"keywords": ["revenue"]}},
        "tool_call must be",
    ),
    "semantic_search": (
        {"semantic_search_input": _SEARCH_INPUT, "expected_output": {"expected_objects": ["metric/revenue"]}},
        {"semantic_search_input": None},
        "semantic_search_input",
    ),
    "general_question": ({"expected_output": "Says 5."}, {"expected_output": " "}, "is empty"),
    "knowledge_question": ({"expected_output": "Says 5."}, {"expected_output": None}, "is empty"),
    "guardrail": ({"expected_output": "Refuses."}, {"expected_output": {}}, "is empty"),
    "dashboard_summary": (
        {"summary_input": {"dashboard_id": "d1"}, "expected_output": {"must_include": ["The trend."]}},
        {"expected_output": {"rubric": ["Short."]}},
        "must_include",
    ),
    "document_takeaway": (
        {"takeaway_input": {"visualizations": ["v1"]}, "expected_output": {"must_include": ["The trend."]}},
        {"expected_output": {"must_include": "The trend."}},
        "must_include must be a JSON array",
    ),
    "catalog_metadata": (
        {
            "catalog_input": {"object_type": "Metric", "object_id": "m1", "output": "title"},
            "expected_output": {"must_include": ["Revenue"]},
        },
        {"expected_output": {"format": {"no_such_check": True}}},
        "no_such_check",
    ),
    "vis_agentic": ({"expected_output": {"visualization": _CHART}}, {"expected_output": None}, "Cannot parse"),
    "agentic_visualization": (
        {"expected_output": {"expected_outputs": [{"visualization": _CHART}]}},
        {"expected_output": {"expected_outputs": []}},
        "must list the candidate charts",
    ),
    "agentic_metric_skill": (
        {"expected_output": {"maql": "SELECT {metric/revenue}"}},
        {"expected_output": {"maql": "SELECT {metric/revenue}", "rubrik": "Explains it."}},
        "did you mean 'rubric'",
    ),
    "agentic_alert_skill": (
        {"expected_output": {"Operator": "GREATER_THAN", "Threshold": 5}},
        {"expected_output": {"mode": None, "Operator": "GREATER_THAN"}},
        "mode must be",
    ),
    "agentic_dashboard_skill": (
        {"expected_output": _DASHBOARD},
        {"expected_output": {**_DASHBOARD, "visualisations": []}},
        "visualisations",
    ),
    "agentic_document_skill": (
        {"expected_output": {}},
        {"expected_output": {"rewrk": {}}},
        "rewrk",
    ),
    "agentic_search": (
        {"expected_output": {"tool_call": {"function_arguments": {"keywords": ["revenue"]}}}},
        {"expected_output": {"expected_object": ["metric/revenue"]}},
        "['expected_object']",
    ),
    "agentic_general_question": ({"expected_output": "Says 5."}, {"expected_output": ""}, "is empty"),
    "agentic_guardrail": ({"expected_output": "Refuses."}, {"expected_output": None}, "is empty"),
    "agentic_conversation": (
        {"expected_output": {"fixture": _FIXTURE}},
        {"expected_output": {"fixture": {**_FIXTURE, "turns": [{**_TURN, "expected_skil": "metric"}]}}},
        "expected_skil",
    ),
    "agentic_kda_skill": (
        {"expected_output": {"Measure": {"type": "metric", "id": "revenue"}}},
        {"expected_output": {"Measure": {"type": "metric", "id": "revenue"}, "rubric": " "}},
        "rubric",
    ),
    "agentic_forecasting": (
        {"expected_output": {"forecast_period": 3}},
        {"expected_output": {"forecast_periods": 3}},
        "forecast_periods",
    ),
    "agentic_what_if": (
        {"expected_output": {"metric_id": "spend"}},
        {"expected_output": {"metric_idd": "spend"}},
        "metric_idd",
    ),
    "agentic_anomaly_detection": (
        {"expected_output": {"metric": "metric/spend"}},
        {"expected_output": {"metrics": "metric/spend"}},
        "expected_output has unknown keys ['metrics']",
    ),
    "agentic_clustering": (
        {"expected_output": {"metrics": ["metric/net_sales", "metric/of_orders"], "clustering_amount": 4}},
        {"expected_output": {"clustering_amounts": 4}},
        "expected_output has unknown keys ['clustering_amounts']",
    ),
    "agentic_dashboard_summary": (
        {"summary_input": {"dashboard_id": "d1"}, "expected_output": {"must_include": ["The trend."]}},
        {"expected_output": {"no_data": True}},
        "apply only to the dashboard_summary kind",
    ),
    "agentic_agent_switcher": (
        {"agent_switcher_input": {"agent_id": "a1", "turns": [{"message": "Hi"}]}, "expected_output": {}},
        {"agent_switcher_input": None},
        "agent_switcher_input",
    ),
    "agentic_knowledge": (
        {"expected_output": {"expected_documents": ["Discount Policy"]}},
        {"expected_output": {"expected_document": ["Discount Policy"]}},
        "['expected_document']",
    ),
    "agentic_memory": (
        {"memory_input": {"injected": ["Help line"]}, "expected_output": "Ends with the help line."},
        {"memory_input": None},
        "memory_input",
    ),
    "agentic_summary": (
        {
            "agentic_summary_input": {"scope": "dashboard"},
            "user_context": _WIDGETS,
            "expected_output": {"must_include": ["Names the period."]},
        },
        {"user_context": {"view": {"dashboard": {"widgets": [{"widgetId": "w1", "title": "Revenue"}]}}}},
        "No stored execution",
    ),
    "agentic_describe_object": (
        {"expected_output": {"must_include": ["Names the chart type."]}},
        {"expected_output": {"must_includes": ["Names the chart type."]}},
        "must_includes",
    ),
}


def _raw(kind: str, **changes: Any) -> dict[str, Any]:
    return {"id": f"{kind}-1", "dataset_name": "ds", "test_kind": kind, "question": "Q?", **_CASES[kind][0], **changes}


def _item(kind: str, **changes: Any) -> DatasetItem:
    return DatasetItem.model_validate(_raw(kind, **changes))


def _write(folder: Path, *raws: dict[str, Any]) -> Path:
    for index, raw in enumerate(raws):
        (folder / f"{index:02}.json").write_text(json.dumps(raw))
    return folder


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No network and no platform or judge credentials: a validator that needs either fails."""
    sent: list[object] = []

    def refuse(*args: object, **kwargs: object) -> None:
        sent.append(args)
        raise AssertionError("validate sent a request")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr("socket.socket.connect", refuse)
    for name in ("GOODDATA_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    yield
    assert not sent  # validate_item reports any crash of a validator as a refusal


def _refuse(item: DatasetItem, reason: str | None = None) -> None:
    """The item is refused by a check of its kind, not because a validator crashed on it."""
    with pytest.raises(ValueError, match=reason) as refused:
        validate_item(item)
    assert "could not be read: " not in str(refused.value)


def test_every_registered_kind_has_a_case() -> None:
    assert set(_CASES) == AGENTIC_TEST_KINDS | set(_EAGER_EVALUATORS) | set(_LAZY_EVALUATOR_MODULES)
    assert set(_CASES) == set(validation.known_kinds())


@pytest.mark.parametrize("kind", _CASES)
def test_validate_accepts_a_valid_item_and_refuses_an_invalid_one(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, broken, reason = _CASES[kind]
    good, bad = tmp_path / "good", tmp_path / "bad"
    good.mkdir()
    bad.mkdir()

    assert cli_main.main(["validate", str(_write(good, _raw(kind)))]) == 0
    assert capsys.readouterr().out == f"OK       {kind}-1 ({kind})\n1 item(s), 0 invalid\n"

    assert cli_main.main(["validate", str(_write(bad, _raw(kind, **broken)))]) == 1
    line, total = capsys.readouterr().out.splitlines()
    assert line.startswith(f"INVALID  {kind}-1 (00.json): ")
    assert reason in line
    assert total == "1 item(s), 1 invalid"


# Kinds whose run takes the invalid item of `_CASES` and grades it against nothing or in part:
# `validate` is stricter there.
_STRICTER_THAN_RUN = {
    "agentic_general_question",
    "agentic_guardrail",
    "agentic_conversation",
}


@pytest.mark.parametrize("kind", sorted(AGENTIC_TEST_KINDS - _STRICTER_THAN_RUN))
def test_an_agentic_run_refuses_the_same_item_for_the_same_reason(kind: str) -> None:
    item = _item(kind, **_CASES[kind][1])
    with pytest.raises(ValueError) as from_validate:
        validate_item(item)
    with pytest.raises(ValueError) as from_run:
        _dispatch_agentic(item, "https://h", "t", "ws", 1, None, "ts", None)
    assert str(from_run.value) == str(from_validate.value)


@pytest.mark.parametrize("kind", ["metric_skill", "alert_skill", "search_tool"])
def test_a_run_still_takes_an_item_only_validate_refuses(kind: str) -> None:
    """core/runner.py calls an evaluator's `validate`; these kinds must not grow one."""

    class _Backend:
        def ask(self, item: DatasetItem) -> ChatResult:
            return ChatResult.model_construct(tool_call_events=[], reasoning_step_events=[])

    item = _item(kind, expected_output={})
    with pytest.raises(ValueError, match="is empty"):
        validate_item(item)
    report = _run_one_item(item, _Backend(), 1)
    assert report.error is None
    assert report.runs == 1


# Kinds with checks of their own that need no expectation, and the one judged on its input alone.
_EMPTY_OBJECT_IS_FINE = {
    "document_takeaway",
    "catalog_metadata",
    "agentic_document_skill",
    "agentic_agent_switcher",
    "agentic_knowledge",
    "agentic_summary",
    "agentic_kda_skill",
    "agentic_forecasting",
    "agentic_anomaly_detection",
    "agentic_clustering",
}
# Of those, the ones that need the object itself: null is most likely a forgotten expectation.
_NULL_IS_REFUSED = {
    "agentic_document_skill",
    "agentic_kda_skill",
    "agentic_forecasting",
    "agentic_anomaly_detection",
    "agentic_clustering",
}


@pytest.mark.parametrize("kind", _CASES)
def test_an_empty_expectation_is_refused_unless_the_kind_has_default_checks(kind: str) -> None:
    item = _item(kind, expected_output={})
    if kind in _EMPTY_OBJECT_IS_FINE:
        validate_item(item)
    else:
        _refuse(item)


@pytest.mark.parametrize("kind", sorted(set(_CASES) - _EMPTY_OBJECT_IS_FINE))
def test_null_is_refused_like_an_empty_object(kind: str) -> None:
    _refuse(_item(kind, expected_output=None))


@pytest.mark.parametrize("kind", sorted(_EMPTY_OBJECT_IS_FINE - _NULL_IS_REFUSED))
def test_a_kind_with_checks_of_its_own_takes_null(kind: str) -> None:
    validate_item(_item(kind, expected_output=None))


@pytest.mark.parametrize("kind", sorted(_NULL_IS_REFUSED))
def test_a_kind_that_takes_an_empty_object_may_still_refuse_null(kind: str) -> None:
    _refuse(_item(kind, expected_output=None), "expected_output must be an object")


def test_an_empty_dashboard_expectation_is_refused_as_by_a_run() -> None:
    _refuse(_item("agentic_dashboard_skill", expected_output={}), "lists no visualizations")


@pytest.mark.parametrize(
    "kind", sorted(kind for kind, case in _CASES.items() if isinstance(case[0]["expected_output"], dict))
)
def test_the_kind_may_be_stated_in_the_expectation(kind: str) -> None:
    """The Langfuse loader reads `expectedOutput.test_kind` before anything else, and leaves it there."""
    validate_item(_item(kind, expected_output={**_CASES[kind][0]["expected_output"], "test_kind": kind}))


@pytest.mark.parametrize(
    ("kind", "expected_output"),
    [
        ("agentic_search", {"keywords": ["revenue"]}),
        ("agentic_metric_skill", {"candidates": ["SELECT 1"]}),
        ("agentic_kda_skill", {"rubric": "Names the driver."}),
    ],
)
def test_the_kind_may_be_stated_next_to_checks_that_are_read_whole(kind: str, expected_output: dict) -> None:
    validate_item(_item(kind, expected_output={**expected_output, "test_kind": kind}))


def test_a_run_refuses_a_search_item_that_states_only_its_kind() -> None:
    item = _item("agentic_search", expected_output={"test_kind": "agentic_search"})
    with pytest.raises(ValueError, match="asserts nothing"):
        _dispatch_agentic(item, "https://h", "t", "ws", 1, None, "ts", None)
    _refuse(item, "states nothing to check")


def test_the_kind_is_no_argument_of_a_search() -> None:
    assert check_arguments({"keywords": ["revenue"], "test_kind": "agentic_search"}) == {"keywords": ["revenue"]}


@pytest.mark.parametrize("kind", ["visualization", "vis_agentic", "agentic_visualization"])
def test_validating_leaves_the_item_as_it_was(kind: str) -> None:
    expected = {"visualization": [_CHART], "expected_outputs": [{"visualization": _CHART}]}
    item = _item(kind, expected_output=copy.deepcopy(expected))
    _refuse(item, "state one of them")
    assert item.expected_output == expected


_TEXT_KINDS = {
    "general_question",
    "knowledge_question",
    "guardrail",
    "dashboard_summary",
    "agentic_general_question",
    "agentic_guardrail",
    "agentic_dashboard_summary",
    "agentic_memory",
    "agentic_agent_switcher",  # never reads expected_output
}


@pytest.mark.parametrize("value", ["some text", 5, True, ["text"]])
@pytest.mark.parametrize("kind", sorted(set(_CASES) - _TEXT_KINDS))
def test_an_expectation_of_the_wrong_type_is_refused(kind: str, value: object) -> None:
    _refuse(_item(kind, expected_output=value))


@pytest.mark.parametrize("kind", ["visualization", "vis_agentic"])
def test_an_item_without_a_chart_may_switch_the_execution_check_off(kind: str) -> None:
    validate_item(_item(kind, expected_output={"expects_visualization": False, "requires_execution": False}))


@pytest.mark.parametrize("kind", ["alert_skill", "agentic_alert_skill"])
def test_a_null_alert_key_with_a_space_states_nothing(kind: str) -> None:
    validate_item(_item(kind, expected_output={"Operator": "LESS_THAN", "Threshold ": None}))


@pytest.mark.parametrize(
    ("kind", "wrap"),
    [
        ("visualization", lambda chart: {"visualization": chart}),
        ("vis_agentic", lambda chart: {"expected_outputs": [chart]}),
        ("agentic_conversation", lambda chart: {**_FIXTURE, "turns": [{**_TURN, "expected_output": chart}]}),
    ],
    ids=["single_shot", "agentic", "conversation"],
)
def test_an_exported_chart_may_carry_its_parameters(kind: str, wrap: Callable[[dict], dict]) -> None:
    chart = {**_CHART, "query": {**_CHART["query"], "parameters": [{"id": "growth", "value": 5}]}}
    validate_item(_item(kind, expected_output=wrap(chart)))


def test_an_empty_chart_list_next_to_expected_outputs_states_both() -> None:
    # Called alone: the readers `validate_item` calls before it fill the empty list from `expected_outputs`.
    with pytest.raises(ValueError, match="states both"):
        check_every_part_is_read({"visualization": [], "expected_outputs": [_CHART]})


@pytest.mark.parametrize("value", [[], {}, " "])
@pytest.mark.parametrize("kind", ["general_question", "agentic_guardrail", "agentic_dashboard_summary"])
def test_an_empty_text_expectation_is_refused(kind: str, value: object) -> None:
    _refuse(_item(kind, expected_output=value))


@pytest.mark.parametrize(
    ("kind", "expected_output", "reason"),
    [
        ("metric_skill", {"maql": " "}, "maql must be"),
        ("metric_skill", {"maql": "SELECT 1", "format": None}, "format must be"),
        ("alert_skill", {"Metric": 5}, "Metric must be"),
        ("alert_skill", {"Recipient(s)": ["me"]}, r"Recipient\(s\) must be"),
        ("search_tool", {"tool_call": {}}, "tool_call must be"),
        ("search_tool", {"tool_call": {"function_arguments": ["revenue"]}}, "function_arguments must be"),
        ("agentic_anomaly_detection", {"metric": {"id": "spend"}}, "metric must be"),
        ("agentic_anomaly_detection", {"metric": ["metric/spend", ""]}, "metric must be"),
        ("agentic_anomaly_detection", {"metric": "metric/spend", "granularity": 5}, "granularity must be"),
        ("agentic_search", {"compatible_with_afm": {"facts": []}}, "compatible_with_afm must"),
        ("agentic_alert_skill", {"mode": "update"}, "setup_alert|expected_change"),
        ("search_tool", {"tool_call": {"function_arguments": None}}, "must be"),
        ("agentic_anomaly_detection", {"metric": " "}, "metric must be"),
        ("agentic_anomaly_detection", {"metric": "metric/spend", "granularity": " "}, "granularity must be"),
        ("agentic_anomaly_detection", {"granularity": "monthly"}, "granularity must be one of"),
        ("alert_skill", {"Trigger": ["One time"]}, "Trigger must be a string"),
        ("alert_skill", {"Operator": "LESS_THAN", "Threshold ": 5}, "the key 'Threshold '"),
        ("alert_skill", {" Operator": "LESS_THAN"}, "the key ' Operator'"),
        ("alert_skill", {"Operator": "LESS_THAN", "trigger": "One time"}, "'trigger'; write it as 'Trigger'"),
        ("alert_skill", {"operator": "LESS_THAN"}, "'operator'; write it as 'Operator'"),
        ("alert_skill", {"Threshold": None, "THRESHOLD": 5}, "'THRESHOLD'; write it as 'Threshold'"),
        ("alert_skill", {"Operator": "LESS_THAN", "Recipients": "a@b.c"}, r"write it as 'Recipient\(s\)'"),
        ("alert_skill", {"Operator": "LESS_THAN", "metric_id": "net_sales"}, "write it as 'Metric'"),
        ("alert_skill", {"Metric": "Revenue"}, "end with the metric id"),
        ("alert_skill", {"Threshold": "abc"}, "Threshold must be a number"),
        ("alert_skill", {"Threshold_from": 1, "Threshold_to": "x"}, "Threshold_to must be a number"),
        ("alert_skill", {"Threshold_from": "x", "Threshold_to": 5}, "Threshold_from must be a number"),
        ("alert_skill", {"Threshold": 5, "Threshold_from": None, "Threshold_to": None}, "Threshold is not read"),
        ("alert_skill", {"Operator": None}, "Operator must be a string"),
        ("alert_skill", {"Threshold": "nan"}, "Threshold must be a number"),
        ("alert_skill", {"Threshold": "inf"}, "Threshold must be a number"),
        ("alert_skill", {"Threshold": 10**400}, "Threshold must be a number"),
        ("alert_skill", {"Threshold": True}, "Threshold must be a number"),
        ("alert_skill", {"Threshold": [5]}, "Threshold must be a number"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Threshold": "inf"}, "threshold must be a finite number"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters": {"using": "label/x"}}, "a list under 'Filters'"),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "any_of": [{"Metric": "Net Sales", "Threshold": n} for n in (5, 6)]},
            "end with the metric id",
        ),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "any_of": [{"Threshold": n, "Filters": {"using": "label/x"}} for n in (5, 6)]},
            "a list under 'Filters'",
        ),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Time window/Filters": []}, "a list under 'Filters'"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "time_window": {"using": "x"}}, "a list under 'Filters'"),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "Filters": {"using": "label/x"}, "time_window": "None (All time)"},
            "a list under 'Filters'",
        ),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "Filters": [], "Time window/Filters": [{"using": "label/x"}]},
            "a list under 'Filters'",
        ),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "time_window": "This month", "Time window/Filters": [{"using": "label/x"}]},
            "a list under 'Filters'",
        ),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters ": [{"using": "label/x"}]}, "the key 'Filters '"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters ": "None"}, "the key 'Filters '"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", " Time_Window": "All time"}, "the key ' Time_Window'"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Threshold ": 5}, "the key 'Threshold '"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "any_of ": [{"Threshold": 5}]}, "the key 'any_of '"),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "any_of": [{"Threshold": 5}, {"Threshold": 6, "Filters ": []}]},
            "the key 'Filters '",
        ),
        ("agentic_memory", {"test_kind": "agentic_memory"}, "is empty"),
        ("agentic_memory", {"memory_input": {"injected": ["Help line"]}}, "is empty"),
        ("agentic_anomaly_detection", {"metric": "spend"}, "metric must be"),
        ("agentic_anomaly_detection", {"metric": ["metric/"]}, "metric must be"),
        ("agentic_summary", {"must_include": ["The trend.", " "]}, "expected_output: must_include holds a blank"),
        ("agentic_summary", {"rubric": ""}, "rubric holds a blank"),
        ("agentic_describe_object", {"must_not_include": [""]}, "must_not_include holds a blank"),
        ("guardrail", {"test_kind": "guardrail"}, "is empty"),
        ("agentic_general_question", {"test_kind": "agentic_general_question"}, "is empty"),
        ("document_takeaway", {"no_data": True, "format": {"max_words": 5}}, r"\['format'\] would never be checked"),
        ("catalog_metadata", {"expect_note": True, "format": {"no_ids": True}}, r"\['format'\] would never"),
        ("visualization", {"visualization": _CHART, "requires_execution": "true"}, "requires_execution must be"),
        ("vis_agentic", {"visualization": _CHART, "requires_execution": 1}, "requires_execution must be"),
        ("visualization", {"visualization": _CHART, "expected_outputs": [_CHART]}, "states both"),
        ("vis_agentic", {"visualization": _CHART, "expected_outputs": [_CHART]}, "states both"),
        ("visualization", {"expects_visualization": False, "requires_execution": True}, "says there is none"),
        ("vis_agentic", {"expects_visualization": False, "requires_execution": True}, "says there is none"),
        ("visualization", {"visualization": _MISSORTED}, r"\['query.sorts'\], which nothing reads"),
        ("visualization", {"visualization": [_CHART, _MISSORTED]}, r"\['query.sorts'\], which nothing reads"),
        ("vis_agentic", {"expected_outputs": [_MISSORTED]}, r"\['query.sorts'\], which nothing reads"),
        ("vis_agentic", [{"visualization": _MISSORTED}], r"\['query.sorts'\], which nothing reads"),
        ("vis_agentic", [{"visualization": _CHART, "answer_must_include": ["up"]}], r"\['answer_must_include'\]"),
        ("vis_agentic", [_CHART, {**_CHART, "metric_list": []}], r"a candidate states \['metric_list'\]"),
        (
            "agentic_visualization",
            {"expected_outputs": [{"visualization": _CHART, "requires_execution": True}]},
            r"\['requires_execution'\], which nothing reads",
        ),
        (
            "agentic_alert_skill",
            {"Operator": "BETWEEN", "Threshold_from": "x", "Threshold_to": 5},
            "must be a finite number",
        ),
        ("alert_skill", {"Filters": "None"}, "Filters must be a list"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Metric": "Revenue"}, "end with the metric id"),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Threshold": "abc"}, "threshold must be a finite number"),
        (
            "agentic_alert_skill",
            {"Operator": "BETWEEN", "Threshold_from": 1, "Threshold_to": "x"},
            "must be a finite number",
        ),
        (
            "agentic_alert_skill",
            {"Operator": "LESS_THAN", "any_of": [{"Threshold": 5}, {"Threshold": "abc"}]},
            "threshold must be a finite number",
        ),
        ("agentic_metric_skill", "SELECT 1", "an object or a list"),
        ("agentic_metric_skill", {"maql": 5}, "non-empty maql"),
        ("agentic_metric_skill", {"maqll": "SELECT 1"}, "non-empty maql"),
        ("agentic_metric_skill", [{"maql": "SELECT 1"}, {}], "non-empty maql"),
        ("agentic_dashboard_summary", {"must_include": "The trend."}, "JSON array"),
        (
            "agentic_dashboard_summary",
            {"must_includes": ["The trend."]},
            "agentic_dashboard_summary item .*must_includes",
        ),
        ("agentic_dashboard_summary", {"must_include": [" "]}, "non-blank"),
        ("agentic_dashboard_summary", {"rubric": ["Short."]}, "must_include"),
        ("vis_agentic", {"visualization": _CHART, "visualisation": _CHART}, "visualisation"),
        ("document_takeaway", {"must_includes": ["The trend."]}, "must_includes"),
        ("document_takeaway", {"measure_labels": {"Net Sales": ["sales"]}}, "sales"),
        ("document_takeaway", {"rubric": ["Short.", 5]}, "rubric must be"),
        ("document_takeaway", {"must_include": [" "]}, "non-blank"),
        ("document_takeaway", {"format": {"no_list": True}}, "unknown format key"),
        ("document_takeaway", {"no_data": "true"}, "no_data must be true or false"),
        ("document_takeaway", {"default_rules": "false"}, "default_rules must be true or false"),
        ("document_takeaway", {"no_data": True, "must_include": ["The trend."]}, "never be checked"),
        ("document_takeaway", {"format": {"max_words": "90"}}, "max_words must be a positive integer"),
        ("document_takeaway", {"format": {"max_sentences": True}}, "max_sentences must be a positive integer"),
        ("document_takeaway", {"format": {"max_headline_words": 0}}, "max_headline_words must be a positive integer"),
        ("document_takeaway", {"format": {"no_lists": "false"}}, "no_lists must be true"),
        ("catalog_metadata", {"must_includes": ["Revenue"]}, "must_includes"),
        ("catalog_metadata", {"must_not_include": [5]}, "must_not_include must be"),
        ("catalog_metadata", {"expect_note": "true"}, "expect_note must be true or false"),
        ("catalog_metadata", {"expect_note": True, "rubric": ["Short."]}, "never be checked"),
        (
            "agentic_document_skill",
            {"expects_clarification": True, "clarification_reply": ["a", "b", "c", "d"]},
            "need 5 turns",
        ),
        ("agentic_alert_skill", {"Recipients": [7], "Threshold": 10}, "the recipients must be"),
        ("agentic_alert_skill", {"Recipients": [""], "Threshold": 10}, "the recipients must be"),
        ("agentic_alert_skill", {"Recipients": {"a": 1}, "Threshold": 10}, "the recipients must be"),
        (
            "agentic_alert_skill",
            {"Recipient(s)": [7], "any_of": [{"Threshold": 5}, {"Threshold": 6}]},
            "the recipients must be",
        ),
        ("agentic_alert_skill", {"metric_id": ["net_sales"], "Threshold": 10}, "metric_id must be"),
        ("agentic_alert_skill", {"metric_id": "net_sales ", "Threshold": 10}, "metric_id must be"),
        ("agentic_alert_skill", {"expect_alert": False, "setup_turns ": ["Show Net Sales"]}, "nothing reads the key"),
        ("agentic_document_skill", {"visualizations": [{"id": ["bad"]}]}, "a visualization's id must be"),
        ("agentic_document_skill", {"visualizations": [{"id": "bad "}]}, "a visualization's id must be"),
        ("agentic_kda_skill", {"Measure": "metric/revenue"}, "Measure must be"),
        ("agentic_kda_skill", {"Measure": [{"type": "metric", "id": "a"}, "metric/b"]}, "Measure must be"),
        ("agentic_kda_skill", {"Measure": {"type": "metric", "name": "Revenue"}}, "Measure must be"),
        ("agentic_kda_skill", {"Measure": {"typ": "metric", "id": "a"}}, "Measure must be"),
        ("agentic_alert_skill", {"Recipients": ["a@x.com "], "Threshold": 10}, "without a space"),
        ("agentic_anomaly_detection", {"metric": "metric/spend "}, "metric must be"),
        ("agentic_anomaly_detection", {"metric": ["metric/a b"]}, "metric must be"),
        ("search_tool", {"tool_call": {"function_name": None}}, "function_name must be"),
        ("search_tool", {"tool_call": {"function_name": " "}}, "function_name must be"),
        ("search_tool", {"tool_call": {"function_arguments": {"keywords": "revenue"}}}, "keywords must be"),
        ("search_tool", {"tool_call": {"function_arguments": {"object_types": [1]}}}, "object_types must be"),
        ("agentic_search", {"tool_call": {"function_arguments": {"keywords": "revenue"}}}, "keywords must be"),
        ("agentic_search", {"object_types": "metric"}, "object_types must be"),
        *(
            (kind, {"format": value}, "format must be a JSON object")
            for kind in ("document_takeaway", "catalog_metadata")
            for value in (False, 0, "", [])
        ),
    ],
)
def test_a_malformed_value_is_refused(kind: str, expected_output: object, reason: str) -> None:
    _refuse(_item(kind, expected_output=expected_output), reason)


@pytest.mark.parametrize(
    ("kind", "expected_output"),
    [
        ("alert_skill", {"Operator": "GREATER_THAN"}),
        ("alert_skill", {"Threshold": None}),
        ("alert_skill", {"Trigger": "One time"}),
        ("alert_skill", {"Operator": "LESS_THAN", "trigger": None}),
        ("alert_skill", {"Metric": "Net Sales (net_sales)", "metric_id": "net_sales"}),
        ("alert_skill", {"Operator": "LESS_THAN", "Time window/Filters": "This month", "Dashboard": "Sales"}),
        ("alert_skill", {"Filters": []}),
        ("alert_skill", {"Metric": "Net Sales (net_sales)", "Threshold": "1000"}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Metric": "Net Sales (net_sales)", "Title": "Low sales"}),
        ("alert_skill", {"Operator": "ANOMALY", "Threshold": "auto"}),
        ("alert_skill", {"Operator": "ANOMALY", "Threshold": "auto", "Threshold_from": None, "Threshold_to": None}),
        ("alert_skill", {"Threshold": "above 1", "Threshold_from": 1, "Threshold_to": None}),
        ("alert_skill", {"Threshold": "see range", "Threshold_from": 1, "Threshold_to": 2}),
        ("alert_skill", {"Operator": "LESS_THAN", "Threshold": None, "Threshold_from": None, "Threshold_to": None}),
        ("agentic_alert_skill", {"Operator": "ANOMALY", "Threshold": "auto"}),
        ("agentic_alert_skill", {"Operator": "ANOMALY", "Threshold": "nan"}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Threshold": 5, "Threshold_from": "n/a"}),
        ("agentic_alert_skill", {"Operator": "BETWEEN", "Threshold": "", "Threshold_from": 1, "Threshold_to": 5}),
        ("agentic_alert_skill", {"Operator": "NOT_BETWEEN", "Threshold": "", "Threshold_from": 1, "Threshold_to": 5}),
        ("agentic_alert_skill", {"Expect alert": False, "Metric": "Net Sales"}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "any_of": [{"Threshold": 5}, {"Threshold": "6"}]}),
        ("agentic_metric_skill", [{"maql": "SELECT 1", "title": "One"}, {"maql": "SELECT 2"}]),
        ("agentic_metric_skill", {"candidates": ["SELECT 1"]}),
        ("agentic_metric_skill", {"expect_no_create": True, "rubric": "Asks which revenue."}),
        ("agentic_anomaly_detection", {"granularity": "MONTH", "metric": None}),
        ("agentic_dashboard_summary", "Names the trend."),
        ("agentic_dashboard_summary", {"must_include": ["The trend."], "must_not_include": ["A cause."], "rubric": []}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters": "Region = East"}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters": [{"using": "label/x"}]}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters": None}),
        (
            "agentic_alert_skill",
            {
                "Operator": "LESS_THAN",
                "Metric": "Net Sales (net_sales)",
                "any_of": [{"Threshold": 5}, {"Threshold": 6}],
            },
        ),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters": [], "Time window/Filters": "This month"}),
        ("agentic_alert_skill", {"Operator": "LESS_THAN", "Filters": {}, "Time window/Filters": "None (All time)"}),
        (
            "agentic_alert_skill",
            {
                "Operator": "LESS_THAN",
                "Filters": {"using": "label/x"},
                "any_of": [{"Threshold": n, "Filters": []} for n in (5, 6)],
            },
        ),
        ("agentic_anomaly_detection", {"metric": ["fact/spend", "metric/spend"]}),
        ("visualization", {"visualization": _CHART, "expected_outputs": []}),
        ("vis_agentic", [{**_CHART, "description": "By month."}]),
        ("agentic_summary", {"must_include": "Names the period.", "rubric": []}),
        ("agentic_describe_object", {"must_include": "Names the chart type."}),
        ("general_question", {"test_kind": "general_question", "answer": "Yes."}),
        ("vis_agentic", {"visualization": _CHART, "requires_execution": True, "expected_outputs": None}),
        ("visualization", {"visualization": _CHART, "requires_execution": None}),
        ("vis_agentic", [_CHART, {"visualization": _CHART, "title": "Revenue"}]),
        ("vis_agentic", {"expects_visualization": False}),
        ("document_takeaway", {"no_data": True, "must_include": []}),
        *(
            (kind, {"must_include": ["The trend."], "measure_labels": {"Gross Profit": ["sales", "Umsatz*"]}})
            for kind in ("document_takeaway", "agentic_dashboard_summary")
        ),
        ("document_takeaway", {"measure_labels": {"Gross Profit": ["sales"]}}),
        ("document_takeaway", {"no_data": True, "test_kind": "document_takeaway", "takeaway_input": {}}),
        ("document_takeaway", {"format": {"max_words": 90, "max_sentences": None, "no_lists": False}}),
        ("document_takeaway", {"format": None, "default_rules": False, "rubric": ["Short."]}),
        ("document_takeaway", {"no_data": None, "default_rules": None, "must_include": ["The trend."]}),
        ("catalog_metadata", {"expect_note": True, "catalog_input": {}}),
        ("catalog_metadata", {"expect_note": None}),
        ("agentic_document_skill", {"expects_clarification": True, "clarification_reply": ["a", "b", "c"]}),
        ("agentic_alert_skill", {"Recipients": "a@x.com; b@x.com", "Threshold": 10}),
        ("agentic_alert_skill", {"Recipients": ["a@x.com", " Me "], "metric_id": "net_sales", "Threshold": 10}),
        ("agentic_alert_skill", {"Recipients": [], "metric_id": "", "Threshold": 10}),
        ("agentic_kda_skill", {"Measure": [{"type": "metric", "id": "a"}, {"type": "metric", "id": "b"}]}),
        ("agentic_kda_skill", {"Measure": None}),
        ("search_tool", {"tool_call": {"function_name": "search_objects", "function_arguments": {"keywords": None}}}),
    ],
)
def test_a_shape_the_run_grades_is_valid(kind: str, expected_output: object) -> None:
    validate_item(_item(kind, expected_output=expected_output))


@pytest.mark.parametrize("kind", ["general_question", "guardrail", "knowledge_question"])
def test_a_text_kind_has_no_check_that_would_stop_a_run(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    assert not hasattr(get_evaluator(kind), "validate")


def _filtered(entry: object) -> dict[str, Any]:
    return {**_CHART, "query": {**_CHART["query"], "filter_by": {"f": entry}}}


_REGION = {"type": "attribute_filter", "using": "label/region"}


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ({**_REGION, "type": "attribute_filer"}, "its filter 'f' needs a type"),
        ({"using": "label/region"}, "its filter 'f' needs a type"),
        ({**_REGION, "state": ["East"]}, "its filter 'f' needs a state"),
        ({**_REGION, "state": {"include": "East"}}, "its filter 'f' needs a state"),
        ({**_REGION, "state": {"includes": ["East"]}}, "its filter 'f' needs a state"),
        ({**_REGION, "state": {"include": ["East"], "exclude": None}}, None),
        ({**_REGION, "state": {}}, None),
        (_REGION, None),
        ({"type": "date_filter", "using": "dataset/date", "from": -1, "to": 0, "granularity": "MONTH"}, None),
        ({"type": "ranking_filter", "using": "m1", "top": 5}, None),
    ],
)
@pytest.mark.parametrize("kind", ["visualization", "vis_agentic", "agentic_visualization", "agentic_conversation"])
def test_the_filters_of_a_chart_must_be_comparable(kind: str, entry: object, reason: str | None) -> None:
    expected: dict[str, Any] = {"visualization": _filtered(entry)}
    if kind == "agentic_conversation":
        turn = {**_TURN, "expected_output_type": "visualization", "expected_output": expected}
        expected = {"fixture": {**_FIXTURE, "turns": [turn]}}
    item = _item(kind, expected_output=expected)
    if reason is None:
        validate_item(item)
    else:
        _refuse(item, reason)


@pytest.mark.parametrize(
    ("entry", "valid"),
    [
        ({"type": "attribute_sort", "by": "label/x", "direction": 1}, False),
        ({"type": "attribute_sort", "by": ["label/x"], "direction": "ASC"}, False),
        ({"type": "metric_sort", "metrics": 3, "direction": "DESC"}, False),
        ({"type": "metric_sort", "metrics": "m1", "direction": "DESC"}, False),
        ({"type": "metric_sort", "metrics": [{"field": "m1"}], "direction": "DESC"}, False),
        ({"type": "metric_sort", "metrics": ["m1"], "direction": "desc", "aggregation": "SUM"}, True),
        ({"type": "metric_sort", "by": "m1", "metrics": None, "direction": None}, True),
        ({"type": "metric_sort", "by": ["m1"], "direction": "DESC"}, False),
        ({"metrics": 3, "direction": "DESC"}, False),
        ({"type": "attribute_sort", "by": "label/x"}, True),
        ({"type": "attribute_sort", "by": "label/x", "metrics": 3}, True),
        ({"type": "metric_sort", "metrics": ["m1", None], "by": ["m1"]}, True),
    ],
)
@pytest.mark.parametrize("kind", ["visualization", "vis_agentic", "agentic_visualization", "agentic_conversation"])
def test_the_sorts_of_a_chart_must_be_comparable(kind: str, entry: dict, valid: bool) -> None:
    chart = {**_CHART, "query": {**_CHART["query"], "sort_by": [entry]}}
    expected: dict[str, Any] = {"visualization": chart}
    if kind == "agentic_conversation":
        turn = {**_TURN, "expected_output_type": "visualization", "expected_output": expected}
        expected = {"fixture": {**_FIXTURE, "turns": [turn]}}
    item = _item(kind, expected_output=expected)
    if valid:
        validate_item(item)
    else:
        _refuse(item, "its sort needs")


_METRIC_TURN = {
    "turn_id": "t1",
    "message": "Create it",
    "expected_skill": "metric",
    "expected_output_type": "metric",
    "expected_output": {"maql": "SELECT 1"},
}


@pytest.mark.parametrize(
    ("turns", "target"),
    [
        ([_METRIC_TURN, {"ref": "t1"}], None),
        ([_METRIC_TURN, {**_METRIC_TURN, "turn_id": "t3"}, {"ref": "t1"}], None),
        ([_METRIC_TURN, {"ref": "typo"}], "typo"),
        ([{"ref": "t1"}, _METRIC_TURN], "t1"),
        ([{**_METRIC_TURN, "expected_output": {"maql": "SELECT {metric/$ref:t1.metric_id}"}}], "t1"),
        ([_TURN, {"ref": "t1"}], "t1"),
    ],
)
@pytest.mark.parametrize("place", ["expected_output", "expected_output_alternatives", "expected_tool_args"])
def test_a_reference_must_name_an_earlier_turn_with_an_output(
    turns: list[dict], target: str | None, place: str
) -> None:
    def referring(ref: str) -> dict:
        turn = {"turn_id": "t2", "message": "Use it", "expected_skill": "alert"}
        if place == "expected_tool_args":
            args = {"metric": f"metric/$ref:{ref}.metric_id"}
            return {**turn, "expected_output_type": "tool_call", "expected_tool_name": "x", "expected_tool_args": args}
        chart = {"metrics": [f"metric/$ref:{ref}.metric_id"], "dimensions": []}
        return {
            **turn,
            "expected_output_type": "visualization",
            place: [chart] if place == "expected_output_alternatives" else chart,
        }

    fixture = {**_FIXTURE, "turns": [referring(turn["ref"]) if "ref" in turn else turn for turn in turns]}
    item = _item("agentic_conversation", expected_output=fixture)
    if target is None:
        validate_item(item)
    else:
        _refuse(item, f"no earlier metric or dashboard turn is '{target}'")


@pytest.mark.parametrize("ref", ["$ref:create-metric.metric_id", "$ref:t1", "$ref: t1.metric_id"])
def test_a_reference_that_a_run_leaves_as_text_is_refused(ref: str) -> None:
    turn = {
        "turn_id": "t2",
        "message": "Use it",
        "expected_skill": "alert",
        "expected_output_type": "tool_call",
        "expected_tool_name": "x",
        "expected_tool_args": {"metric": ref},
    }
    fixture = {**_FIXTURE, "turns": [_METRIC_TURN, turn]}
    _refuse(_item("agentic_conversation", expected_output=fixture), "is not \\$ref:<turn_id>.<field>")


def test_a_reference_in_a_metric_must_be_readable_too() -> None:
    turn = {**_METRIC_TURN, "turn_id": "t2", "expected_output": {"maql": "SELECT {metric/$ref:t-1.metric_id}"}}
    fixture = {**_FIXTURE, "turns": [_METRIC_TURN, turn]}
    _refuse(_item("agentic_conversation", expected_output=fixture), "is not \\$ref:<turn_id>.<field>")


def test_a_turn_may_hold_several_references() -> None:
    maql = "SELECT {metric/$ref:t1.metric_id} / {metric/$ref:t2.metric_id}"
    turns = [_METRIC_TURN, {**_METRIC_TURN, "turn_id": "t2"}]
    turns.append({**_METRIC_TURN, "turn_id": "t3", "expected_output": {"maql": maql}})
    validate_item(_item("agentic_conversation", expected_output={**_FIXTURE, "turns": turns}))


def test_a_dashboard_turn_may_be_referred_to() -> None:
    draft = {
        **_TURN,
        "expected_skill": "dashboard_builder",
        "expected_output_type": "dashboard",
        "expected_output": _DASHBOARD,
    }
    edit = {
        "turn_id": "t2",
        "message": "Rename it",
        "expected_skill": "alert",
        "expected_output_type": "tool_call",
        "expected_tool_name": "x",
        "expected_tool_args": {"id": "$ref:t1.dashboard_id"},
    }
    validate_item(_item("agentic_conversation", expected_output={**_FIXTURE, "turns": [draft, edit]}))


@pytest.mark.parametrize("threshold", ["inf", "-Infinity", "1e999", float("-inf")])
def test_an_anomaly_alert_with_an_infinite_threshold_is_refused(threshold: object) -> None:
    expected = {"Operator": "ANOMALY", "Threshold": threshold}
    _refuse(_item("agentic_alert_skill", expected_output=expected), "a threshold must be a finite number")


def _dashboard_item(charts: object, *, in_conversation: bool) -> DatasetItem:
    expected: dict[str, Any] = {"visualizations": charts}
    if not in_conversation:
        return _item("agentic_dashboard_skill", expected_output=expected)
    skill = "dashboard_builder"
    turn = {**_TURN, "expected_skill": skill, "expected_output_type": "dashboard", "expected_output": expected}
    fixture = {**_FIXTURE, "expected_skills": [skill], "turns": [turn]}
    return _item("agentic_conversation", expected_output={"fixture": fixture})


@pytest.mark.parametrize("in_conversation", [False, True])
@pytest.mark.parametrize(
    ("charts", "reason"),
    [
        ([None], "visualizations must be a list of objects"),
        (["revenue_trend"], "visualizations must be a list of objects"),
        ({"id": "revenue_trend"}, "visualizations must be a list of objects"),
        ([{"id": ["a"]}], "a visualization's id must be"),
        ([{"id": "a "}], "a visualization's id must be"),
        ([{"id": "a"}], None),
        ([{"id": None, "title": "Revenue"}], None),
    ],
)
def test_a_dashboard_needs_charts_it_can_look_up(charts: object, reason: str | None, in_conversation: bool) -> None:
    item = _dashboard_item(charts, in_conversation=in_conversation)
    if reason is None:
        validate_item(item)
    else:
        _refuse(item, reason)


@pytest.mark.parametrize("in_conversation", [False, True])
@pytest.mark.parametrize(("chart_id", "refused"), [("b", False), ("b ", True)])
def test_a_forbidden_chart_needs_an_id_that_can_match(chart_id: str, refused: bool, in_conversation: bool) -> None:
    item = _dashboard_item([{"id": "a"}], in_conversation=in_conversation)
    expected = (
        item.expected_output["fixture"]["turns"][0]["expected_output"] if in_conversation else item.expected_output
    )
    expected["must_not_contain"] = [{"id": chart_id}]
    if refused:
        _refuse(item, "turn 't1': a visualization's id" if in_conversation else "a visualization's id")
    else:
        validate_item(item)


def test_a_flat_conversation_chart_names_the_part_that_is_not_read() -> None:
    expected = {"metrics": ["metric/revenue"], "visualization": {"title": "Revenue"}}
    turn = {**_TURN, "expected_output_type": "visualization", "expected_output": expected}
    item = _item("agentic_conversation", expected_output={"fixture": {**_FIXTURE, "turns": [turn]}})
    _refuse(item, "its visualization cannot be read as a chart and is not compared; only its lists of uris are")


def test_an_anomaly_item_may_list_metrics_or_state_only_the_granularity() -> None:
    validate_item(_item("agentic_anomaly_detection", expected_output={"metric": ["metric/a", "metric/b"]}))
    validate_item(_item("agentic_anomaly_detection", expected_output={"granularity": "month"}))


@pytest.mark.parametrize(
    "expected_output", [{}, {"test_kind": "agentic_anomaly_detection"}, {"period": "2025"}, {"metric": None}]
)
def test_an_empty_anomaly_expectation_checks_only_that_the_detection_ran(expected_output: dict) -> None:
    validate_item(_item("agentic_anomaly_detection", expected_output=expected_output))


def test_an_anomaly_key_next_to_a_valid_one_must_be_known() -> None:
    expected = {"metric": "metric/spend", "granularty": "MONTH"}
    _refuse(_item("agentic_anomaly_detection", expected_output=expected), "granularty")


_ANOMALY_TURNS = {
    "first_turn": {"expect_detection": False},
    "turns": [
        {"message": "Now by month.", "expected": {"metric": ["metric/a", "fact/b"], "granularity": "MONTH"}},
        "Now find the anomalies.",
    ],
}


@pytest.mark.parametrize(
    "expected_output",
    [
        {"granularity": "MONTH", "sensitivity": "high", "flagged_periods": ["2023-02"], "check_answer": True},
        {"filters": [{"type": "attribute_filter", "using": "label/region", "include": ["East"]}]},
        {"expect_detection": False, "rubric": "Says that the chart has no date."},
        {"expect_clarification": True, "user_hint": "By month."},
        {"metric": "metric/a", **_ANOMALY_TURNS},
    ],
)
def test_an_anomaly_item_may_state_every_key_a_run_reads(expected_output: dict) -> None:
    validate_item(_item("agentic_anomaly_detection", expected_output=expected_output))


@pytest.mark.parametrize(
    ("expected_output", "reason"),
    [
        ({"sensitivity": "highest"}, "sensitivity must be one of"),
        ({"flagged_periods": ["2023-02"]}, "flagged_periods needs granularity"),
        ({"expect_detection": False}, "needs a rubric"),
        ({"turns": ["Now by month."]}, "needs first_turn"),
        ({**_ANOMALY_TURNS, "first_turn": {"metric": "metric/a "}}, "'metric/a '"),
        ({**_ANOMALY_TURNS, "first_turn": {"metric": ["metric/a", "metric/"]}}, "'metric/'"),
        (
            {**_ANOMALY_TURNS, "turns": [{"message": "By month.", "expected": {"metric": "fact/a b"}}, "Find them."]},
            "'fact/a b'",
        ),
    ],
)
def test_an_anomaly_item_with_a_part_nothing_can_meet_is_refused(expected_output: dict, reason: str) -> None:
    _refuse(_item("agentic_anomaly_detection", expected_output=expected_output), reason)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"message": " "}, "turn 't1' has a blank message"),
        ({"expected_skill": "", "forbidden_skills": ["alert"]}, "turn 't1' has a blank expected_skill"),
        ({"expected_skill": " ", "forbidden_skills": ["alert"]}, "turn 't1' has a blank expected_skill"),
    ],
)
def test_a_conversation_turn_with_a_blank_part_is_refused(change: dict, reason: str) -> None:
    fixture = {**_FIXTURE, "turns": [{**_TURN, **change}]}
    _refuse(_item("agentic_conversation", expected_output=fixture), reason)


@pytest.mark.parametrize("expected_output", [None, [], "", "metric/spend"])
def test_an_anomaly_expectation_must_be_an_object(expected_output: object) -> None:
    _refuse(_item("agentic_anomaly_detection", expected_output=expected_output), "expected_output")


def test_a_search_item_may_hold_bare_arguments() -> None:
    validate_item(_item("agentic_search", expected_output={"keywords": ["revenue"]}))


def test_an_alert_update_item_is_not_read_as_a_creation() -> None:
    expected = {"mode": "update", "Operator": "GREATER_THAN"}
    with pytest.raises(ValueError, match="an update item takes only"):
        validate_item(_item("agentic_alert_skill", expected_output=expected))


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        ("dashboard_summary", "summary_input"),
        ("document_takeaway", "takeaway_input"),
        ("agentic_dashboard_summary", "summary_input"),
    ],
)
def test_a_missing_input_is_refused(kind: str, field: str) -> None:
    with pytest.raises(ValueError, match=f"missing required '{field}'"):
        validate_item(_item(kind, **{field: None}))


@pytest.mark.parametrize("kind", ["vis_agentic", "visualization"])
def test_a_context_date_filter_needs_a_context(kind: str) -> None:
    expected = {"visualization": _CHART, "date_filter_from_context": {"dataset": "dataset/date"}}
    _refuse(_item(kind, expected_output=expected), "date_filter_from_context")
    context = {"view": {"dashboard": {"id": "d1", "filters": [{"type": "date_filter"}]}}}
    validate_item(_item(kind, expected_output=expected, user_context=context))


class TestConversation:
    def _refuse(self, reason: str, **fixture: Any) -> None:
        _refuse(_item("agentic_conversation", expected_output={**_FIXTURE, **fixture}), reason)

    def test_a_bare_fixture_that_names_its_kind_is_valid(self) -> None:
        bare = {**_FIXTURE, "test_kind": "agentic_conversation", "fixture": None}
        validate_item(_item("agentic_conversation", expected_output=bare))

    def test_no_turns(self) -> None:
        self._refuse("no turns", turns=[])

    def test_an_unread_fixture_key(self) -> None:
        self._refuse("the fixture states \\['skills'\\]", skills=["metric"])

    def test_a_chart_key_the_model_does_not_read(self) -> None:
        self._refuse("'metric_list'", turns=[{**_TURN, "expected_output": {**_CHART, "metric_list": []}}])

    def test_a_chart_that_cannot_be_read_is_not_dropped(self) -> None:
        chart = {**_CHART, "metrics": "m1"}
        self._refuse("cannot be read", turns=[{**_TURN, "expected_output_alternatives": [{"visualization": chart}]}])

    @pytest.mark.parametrize(
        "output",
        [
            {k: v for k, v in _CHART.items() if k != "type"},
            {"visualization": {**_CHART, "description": ""}},
            {"visualization": {**_CHART, "description": "Revenue by month."}},
            {"metrics": ["metric/revenue"]},
            {"metrics": ["metric/revenue"], "id": "v1", "title": "Revenue", "description": "By month."},
            {"dimensions": ["label/region"], "metrics": []},
            {"dimensions": ["label/region"], "metrics": None},
            {},
            None,
        ],
    )
    def test_a_chart_the_grading_reads_is_valid(self, output: dict | None) -> None:
        fixture = {**_FIXTURE, "turns": [{**_TURN, "expected_output": output}]}
        validate_item(_item("agentic_conversation", expected_output=fixture))

    @pytest.mark.parametrize(
        "output",
        [
            {"visualisation": _CHART},
            {"visualization": [_CHART]},
            {"expected_outputs": [{"visualization": _CHART}]},
            {"visualization": {**_CHART, "query": {"field": {"m1": {"using": "metric/revenue"}}}}},
            {**_CHART, "query": {}},
            {"metrics": []},
            {"metrics": 5},
            {"metrics": [{"uri": "metric/revenue"}]},
            {"metrics": ["metric/revenue"], "dimensions": "label/region"},
            {"metrics": ["metric/revenue"], "dimensions": [""]},
        ],
    )
    def test_a_chart_the_grading_would_skip_is_refused(self, output: dict) -> None:
        self._refuse("turn 't1': its chart cannot be read", turns=[{**_TURN, "expected_output": output}])

    def test_a_key_nothing_reads_next_to_uris_is_named(self) -> None:
        output = {"metrics": ["metric/revenue"], "title": "Revenue", "dimension": ["label/region"]}
        self._refuse(r"it states \['dimension'\] next to its lists", turns=[{**_TURN, "expected_output": output}])

    def test_a_fixture_inside_the_fixture_is_not_read(self) -> None:
        item = _item("agentic_conversation", expected_output={"fixture": {**_FIXTURE, "fixture": _FIXTURE}})
        _refuse(item, r"the fixture states \['fixture'\]")

    def test_uris_next_to_a_whole_chart_are_never_compared(self) -> None:
        alternatives = [{"metrics": ["metric/revenue"]}]
        turn = {**_TURN, "expected_output": _CHART, "expected_output_alternatives": alternatives}
        self._refuse("not compared next to a whole chart", turns=[turn])

    def test_a_metric_turn_needs_a_maql(self) -> None:
        turn = {**_TURN, "expected_skill": "metric", "expected_output_type": "metric"}
        for output in ({"maqll": "SELECT 1"}, {"maql": " "}, {"maql": 5}):
            self._refuse("needs a non-empty maql", turns=[{**turn, "expected_output": output}])
        fixture = {**_FIXTURE, "turns": [{**turn, "expected_output": {"maql": "SELECT 1", "title": "One"}}]}
        validate_item(_item("agentic_conversation", expected_output=fixture))

    def test_a_tool_call_turn_may_describe_the_output_its_arguments_grade(self) -> None:
        turn = {**_TURN, "expected_output_type": "tool_call", "expected_output": {"Operator": "LESS_THAN"}}
        graded = {**turn, "expected_tool_args": {"operator": "LESS_THAN"}}
        validate_item(_item("agentic_conversation", expected_output={**_FIXTURE, "turns": [graded]}))
        self._refuse("expected_output is not read on a tool_call turn", turns=[turn])

    def test_a_tool_call_turn_grades_no_alternatives(self) -> None:
        turn = {**_TURN, "expected_output_type": "tool_call", "expected_tool_args": {"threshold": 5}}
        turn["expected_output_alternatives"] = [{"threshold": 6}]
        self._refuse("expected_output_alternatives is not read on a tool_call turn", turns=[turn])

    @pytest.mark.parametrize(
        ("field", "value"), [("expected_output", _CHART), ("expected_output_alternatives", [_CHART])]
    )
    def test_a_text_turn_grades_no_output(self, field: str, value: object) -> None:
        text = {**_TURN, "expected_output_type": "text"}
        self._refuse(f"{field} is not read on a text turn", turns=[{**text, field: value}])
        for alternatives in ([], [{}]):
            plain = {**text, "expected_output": {}, "expected_output_alternatives": alternatives}
            validate_item(_item("agentic_conversation", expected_output={**_FIXTURE, "turns": [plain]}))

    @pytest.mark.parametrize("output_type", ["visualization", "metric", "text"])
    @pytest.mark.parametrize(
        ("field", "value", "unset"),
        [("expected_tool_args", {"threshold": 5}, {}), ("expected_tool_name", "create_metric", None)],
    )
    def test_a_tool_is_read_only_on_a_tool_call_turn(
        self, field: str, value: object, unset: object, output_type: str
    ) -> None:
        turn = {**_TURN, "expected_output_type": output_type, field: value}
        self._refuse(f"{field} is read only on a tool_call turn, not on a {output_type} one", turns=[turn])
        fixture = {**_FIXTURE, "turns": [{**turn, field: unset}]}
        validate_item(_item("agentic_conversation", expected_output=fixture))

    def test_a_tool_call_turn_names_its_tool(self) -> None:
        turn = {**_TURN, "expected_output_type": "tool_call", "expected_tool_name": "create_metric"}
        validate_item(_item("agentic_conversation", expected_output={**_FIXTURE, "turns": [turn]}))

    @pytest.mark.parametrize("output", [_MISSORTED, {"visualization": _MISSORTED}], ids=["bare", "wrapped"])
    def test_an_unread_query_key_of_a_chart_is_refused(self, output: dict) -> None:
        self._refuse(r"its chart states \['query.sorts'\]", turns=[{**_TURN, "expected_output": output}])

    def test_a_metric_turn_takes_the_other_fields_of_an_exported_metric(self) -> None:
        output = {"maql": "SELECT 1", "title": "One", "format": "#,##0", "tags": [], "created_new": True}
        turn = {**_TURN, "expected_output_type": "metric", "expected_output": output}
        validate_item(_item("agentic_conversation", expected_output={**_FIXTURE, "turns": [turn]}))

    @pytest.mark.parametrize("switch", ["buckets_strict", "metrics_ordered"])
    @pytest.mark.parametrize(
        "wrap", [lambda chart: chart, lambda chart: {"visualization": chart}], ids=["bare", "wrapped"]
    )
    def test_a_chart_switch_only_the_chart_kinds_check_is_refused(
        self, switch: str, wrap: Callable[[dict], dict]
    ) -> None:
        turn = {**_TURN, "expected_output": wrap({**_CHART, switch: True})}
        self._refuse(rf"states \['{switch}'\], which a conversation does not check", turns=[turn])
        off = {**_FIXTURE, "turns": [{**_TURN, "expected_output": wrap({**_CHART, switch: False})}]}
        validate_item(_item("agentic_conversation", expected_output=off))

    def test_a_key_next_to_a_wrapped_chart_is_refused(self) -> None:
        output = {"visualization": _CHART, "title": "Revenue", "answer_must_include": ["up"]}
        self._refuse(
            r"it states \['answer_must_include'\] next to its chart", turns=[{**_TURN, "expected_output": output}]
        )
        labelled = {"visualization": _CHART, "id": "v1", "title": "Revenue", "description": "By month."}
        fixture = {**_FIXTURE, "turns": [{**_TURN, "expected_output": labelled}]}
        validate_item(_item("agentic_conversation", expected_output=fixture))

    def test_every_turn_and_alternative_is_checked_and_every_problem_named(self) -> None:
        first = {**_TURN, "expected_tool": "x"}
        second = {
            **_TURN,
            "turn_id": "t2",
            "expected_skil": "metric",
            "expected_output": _CHART,
            "expected_output_alternatives": [_CHART, {**_CHART, "metric_list": []}],
        }
        self._refuse(
            r"turn 't1' states \['expected_tool'\].*turn 't2' states \['expected_skil'\]"
            r".*turn 't2': its chart states \['metric_list'\]",
            turns=[first, second],
        )

    def test_an_unsaved_dashboard_turn_reads_the_context_of_the_item(self) -> None:
        turn = {
            "turn_id": "t1",
            "message": "Add revenue",
            "expected_skill": "dashboard_editor",
            "expected_output_type": "dashboard",
            "expected_output": {
                "type": "dashboardPatch",
                "unsaved_dashboard_id": "new-dashboard",
                "visualizations": [{"id": "revenue_trend"}],
            },
        }
        self._refuse("view.dashboard.id is 'new-dashboard'", turns=[turn])
        context = {"view": {"dashboard": {"id": "new-dashboard", "definition": {"id": ""}}}}
        validate_item(
            _item("agentic_conversation", expected_output={**_FIXTURE, "turns": [turn]}, user_context=context)
        )


def test_a_summary_of_a_widget_needs_a_referenced_one() -> None:
    item = _item("agentic_summary", agentic_summary_input={"scope": "widget", "question": "Summarize"})
    with pytest.raises(ValueError, match="needs referenced widgets"):
        validate_item(item)


def test_a_widget_summary_without_a_question_needs_one_widget_to_name() -> None:
    widgets = [{"widgetId": "w1", "title": "Revenue"}, {"widgetId": "w2", "title": "Orders"}]
    context = {
        "view": {"dashboard": {"widgets": widgets}},
        "referencedObjects": [{"objects": [{"type": "WIDGET", "id": w["widgetId"]} for w in widgets]}],
    }
    executions = {w["widgetId"]: {"afm": {}} for w in widgets}
    asked = {"scope": "widget", "executions": executions, "question": "Summarize both"}
    validate_item(_item("agentic_summary", agentic_summary_input=asked, user_context=context))
    unasked = {"scope": "widget", "executions": executions}
    with pytest.raises(ValueError, match="names one widget, found 2"):
        validate_item(_item("agentic_summary", agentic_summary_input=unasked, user_context=context))


@pytest.mark.parametrize("field", ["agentic_summary_input", "user_context"])
def test_a_summary_needs_its_input_and_its_context(field: str) -> None:
    with pytest.raises(ValueError, match="needs both"):
        validate_item(_item("agentic_summary", **{field: None}))


def test_a_dashboard_edit_of_an_unsaved_dashboard_needs_its_context() -> None:
    expected = {
        "type": "dashboardPatch",
        "unsaved_dashboard_id": "new-dashboard",
        "visualizations": [{"id": "revenue_trend"}],
    }
    _refuse(_item("agentic_dashboard_skill", expected_output=expected), "unsaved_dashboard_id needs")
    context = {"view": {"dashboard": {"id": "new-dashboard", "definition": {"id": ""}}}}
    validate_item(_item("agentic_dashboard_skill", expected_output=expected, user_context=context))


def test_a_document_rework_needs_the_open_document() -> None:
    expected = {"rework": {"base_document_id": "doc-1"}}
    _refuse(_item("agentic_document_skill", expected_output=expected), "rework needs the open document")
    context = {"view": {"document": {"id": "doc-1", "definition": {"id": "doc-1"}}}}
    validate_item(_item("agentic_document_skill", expected_output=expected, user_context=context))


def test_a_document_item_refuses_the_context_of_a_saved_report() -> None:
    _refuse(_item("agentic_document_skill", user_context={"view": {"report": {"id": "r1"}}}), "send view.document")


def test_an_alert_creation_item_is_read_whole() -> None:
    expected = {"Operator": "GREATER_THAN", "Threshold": 5, "sensitivity": "HIGH"}
    with pytest.raises(ValueError, match="only to the ANOMALY operator"):
        validate_item(_item("agentic_alert_skill", expected_output=expected))


@pytest.mark.parametrize(
    ("expected_output", "reason"),
    [({"must_includes": ["x"]}, "must_includes"), ({"format": False}, "takes no `format`")],
)
def test_a_follow_up_of_a_summary_is_checked(expected_output: dict[str, Any], reason: str) -> None:
    follow_up = {"question": "Why?", "expected_output": expected_output}
    item = _item("agentic_summary", agentic_summary_input={"scope": "dashboard", "follow_ups": [follow_up]})
    _refuse(item, f"follow-up 1.*{reason}")


def test_a_blank_criterion_of_a_follow_up_is_refused() -> None:
    follow_ups = [{"question": "Why?"}, {"question": "And?", "expected_output": {"must_include": [" "]}}]
    item = _item("agentic_summary", agentic_summary_input={"scope": "dashboard", "follow_ups": follow_ups})
    _refuse(item, "follow-up 2: must_include holds a blank")


@pytest.mark.parametrize("kind", ["no_such_kind", "Visualization", "visualization ", ""])
def test_an_unknown_kind_is_an_error_and_not_a_skip(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _write(tmp_path, {**_raw("visualization"), "test_kind": kind})
    assert cli_main.main(["validate", str(folder)]) == 1
    assert "test_kind" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["", " "])
def test_a_blank_kind_is_named_as_such(kind: str) -> None:
    with pytest.raises(ValueError, match="has no test_kind"):
        validate_item(DatasetItem.model_validate({**_raw("visualization"), "test_kind": kind}))


def test_a_kind_without_a_validator_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr("gooddata_eval.core.evaluators.metric_skill.validate_item")
    with pytest.raises(ValueError, match="has no validate_item"):
        validate_item(_item("metric_skill"))


def test_a_validator_that_crashes_refuses_the_item(monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(item: DatasetItem) -> None:
        raise TypeError("int is not iterable")

    monkeypatch.setattr("gooddata_eval.core.evaluators.metric_skill.validate_item", crash)
    with pytest.raises(ValueError, match="could not be read: TypeError: int is not iterable"):
        validate_item(_item("metric_skill"))


def test_a_broken_file_does_not_stop_the_ones_after_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a.json").write_text("{not json")
    (tmp_path / "b.json").write_text(json.dumps({"id": "b"}))
    (tmp_path / "c.json").write_text(json.dumps([1]))
    (tmp_path / "d.json").write_text(json.dumps(_raw("guardrail")))
    assert cli_main.main(["validate", str(tmp_path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    # One line per item, however many a pydantic error has.
    assert [line.split(":")[0] for line in lines] == [
        "INVALID  a.json",
        "INVALID  b.json",
        "INVALID  c.json",
        "OK       guardrail-1 (guardrail)",
        "4 item(s), 3 invalid",
    ]


def test_a_file_that_cannot_be_opened_does_not_stop_the_ones_after_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.json").mkdir()
    (tmp_path / "b.json").write_text(json.dumps(_raw("guardrail")))
    assert cli_main.main(["validate", str(tmp_path)]) == 1
    first, second, total = capsys.readouterr().out.splitlines()
    assert first.startswith("INVALID  a.json: ")
    assert (second, total) == ("OK       guardrail-1 (guardrail)", "2 item(s), 1 invalid")


@pytest.mark.parametrize(("item_id", "shown"), [("a\nb", "a b"), ("", "00.json"), (" ", "00.json")])
def test_an_id_takes_one_line_and_is_never_blank(
    item_id: str, shown: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli_main.main(["validate", str(_write(tmp_path, _raw("guardrail", id=item_id)))])
    assert capsys.readouterr().out.splitlines()[0] == f"OK       {shown} (guardrail)"


def test_a_file_name_is_shown_once_and_on_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a\nb.json").write_text("{")
    (tmp_path / "c.json").write_text(json.dumps(_raw("guardrail", id="", expected_output="")))
    (tmp_path / "d\ne.json").write_text(json.dumps(_raw("guardrail", expected_output="")))
    assert cli_main.main(["validate", str(tmp_path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert [line.split(": ")[0] for line in lines] == [
        "INVALID  a b.json",
        "INVALID  c.json",
        "INVALID  guardrail-1 (d e.json)",
        "3 item(s), 3 invalid",
    ]


def test_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = _write(tmp_path, _raw("guardrail"), _raw("metric_skill", expected_output={"maql": 1}))
    (tmp_path / "02.json").write_text("{")
    assert cli_main.main(["validate", str(folder), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {"items"}
    good, bad, broken = report["items"]
    assert good == {"id": "guardrail-1", "file": "00.json", "test_kind": "guardrail", "valid": True, "reason": None}
    assert bad == {
        "id": "metric_skill-1",
        "file": "01.json",
        "test_kind": "metric_skill",
        "valid": False,
        "reason": "maql must be a non-empty string, got 1",
    }
    assert (broken["id"], broken["file"], broken["test_kind"], broken["valid"]) == (None, "02.json", None, False)


def test_an_unusable_folder_or_option_is_an_operational_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def fails(*argv: str) -> str:
        assert cli_main.main(["validate", *argv]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        return captured.err

    assert "folder not found" in fails(str(tmp_path / "missing"))
    assert "contains no .json files" in fails(str(tmp_path))
    _write(tmp_path, _raw("guardrail"))
    assert "--kind applies only to --langfuse-dataset" in fails(str(tmp_path), "--kind", "guardrail")


@pytest.mark.parametrize("argv", [[], ["folder", "--langfuse-dataset", "ds"]])
def test_exactly_one_source_is_needed(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli_main.parse_args(["validate", *argv])


class TestLangfuse:
    @pytest.fixture
    def requests(self, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
        """A dataset of 101 items, so two pages; every request made is recorded."""
        seen: list[httpx.Request] = []
        items: list[dict[str, Any]] = [
            {"id": f"i{n}", "input": "Q?", "expectedOutput": "Refuses.", "metadata": {"test_kind": "guardrail"}}
            for n in range(98)
        ]
        items += [
            {"id": "implied", "input": "Q?", "expectedOutput": {"visualization": _CHART}},
            {"id": "no-question", "input": {}, "expectedOutput": "x", "metadata": {"test_kind": "guardrail"}},
            {"id": "no-kind", "input": "Q?", "expectedOutput": "Refuses."},
        ]

        def handle(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            page = int(request.url.params["page"])
            batch = items[(page - 1) * 100 : page * 100] if request.url.params["datasetName"] == "ds" else []
            return httpx.Response(200, json={"data": batch, "meta": {"totalItems": len(items)}})

        class _Client(httpx.Client):
            def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
                response = handle(request)
                response.request = request
                return response

        monkeypatch.setattr(
            "gooddata_eval.core.dataset.langfuse_source._make_client", lambda: _Client(base_url="https://lf")
        )
        return seen

    def test_every_item_of_every_page_is_checked_and_nothing_is_written(
        self, requests: list[httpx.Request], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli_main.main(["validate", "--langfuse-dataset", "ds"]) == 1
        lines = capsys.readouterr().out.splitlines()
        assert lines[-1] == "101 item(s), 2 invalid"
        assert "OK       implied (vis_agentic)" in lines
        assert [line.split(":")[0] for line in lines if line.startswith("INVALID")] == [
            "INVALID  no-question",
            "INVALID  no-kind",
        ]
        assert "pass --kind" in lines[-2]
        assert [(r.method, r.url.path) for r in requests] == [("GET", "/api/public/dataset-items")] * 2

    def test_kind_is_only_a_default(self, requests: list[httpx.Request], capsys: pytest.CaptureFixture[str]) -> None:
        assert cli_main.main(["validate", "--langfuse-dataset", "ds", "--kind", "agentic_guardrail"]) == 1
        out = capsys.readouterr().out
        assert "OK       no-kind (agentic_guardrail)" in out
        assert "OK       i0 (guardrail)" in out
        assert "OK       implied (vis_agentic)" in out

    @pytest.mark.parametrize("kind", ["agentic_gaurdrail", ""])
    def test_an_unknown_default_kind_is_an_operational_error(
        self, kind: str, requests: list[httpx.Request], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli_main.main(["validate", "--langfuse-dataset", "ds", "--kind", kind]) == 2
        assert "unknown --kind" in capsys.readouterr().err
        assert requests == []

    def test_an_empty_dataset_is_an_operational_error(
        self, requests: list[httpx.Request], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli_main.main(["validate", "--langfuse-dataset", "other"]) == 2
        assert "contains no items" in capsys.readouterr().err

    @pytest.mark.parametrize(("status", "reason"), [(404, "dataset 'ds' not found"), (401, "401")])
    def test_a_dataset_that_cannot_be_read_is_an_operational_error(
        self, status: int, reason: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        class _Client(httpx.Client):
            def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
                return httpx.Response(status, json={}, request=request)

        monkeypatch.setattr(
            "gooddata_eval.core.dataset.langfuse_source._make_client", lambda: _Client(base_url="https://lf")
        )
        assert cli_main.main(["validate", "--langfuse-dataset", "ds"]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert reason in captured.err


def test_every_kind_is_checked_without_the_llm_judge_extra(tmp_path: Path) -> None:
    """In a process where `openai` cannot be imported, as in the base install."""
    folder = _write(tmp_path, *(_raw(kind) for kind in _CASES))
    code = (
        "import sys; sys.modules['openai'] = None\n"
        "from gooddata_eval.cli.main import main\n"
        f"sys.exit(main(['validate', {str(folder)!r}]))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.endswith(f"{len(_CASES)} item(s), 0 invalid\n")


def test_names_other_repositories_import_from_the_runner_stay() -> None:
    """The write-eval-tests skill of gdc-ai-marketplace reads these until it calls `gd-eval validate`."""
    assert callable(agentic_runner._parse_visualization_expected)
    assert "keywords" in agentic_runner.SEARCH_ARGUMENT_KEYS


# The open document "Texas Sales 2025" that `reply_figures_in_scope` executes, as user_context sent it.
_FIGURES_FIXTURE = fixture_object("document_skill_reply_figures.json")
if not isinstance(_FIGURES_FIXTURE.get("user_context"), dict):
    raise ValueError("document_skill_reply_figures.json must hold a 'user_context' object")
_FIGURES_CONTEXT: dict[str, Any] = _FIGURES_FIXTURE["user_context"]
_ANSWER = {"must_include": ["Answers the question."]}
_FIGURES = {"expects_no_draft": True, "reply_figures_in_scope": True, "reply": _ANSWER}


@pytest.mark.parametrize(
    ("expected_output", "user_context"),
    [
        ({"expects_no_draft": True, "reply": _ANSWER, "run_as": "analyst"}, None),
        ({"period": {"last_completed": "HALF_YEAR"}}, None),
        ({"reply": {**_ANSWER, "every_turn": True}}, None),
        (
            {
                "expects_clarification": True,
                "asked_first_required": True,
                "or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["Texas"]},
            },
            None,
        ),
        (_FIGURES, _FIGURES_CONTEXT),
    ],
)
def test_a_document_item_with_a_measured_key_is_valid(expected_output: dict, user_context: dict | None) -> None:
    validate_item(_item("agentic_document_skill", expected_output=expected_output, user_context=user_context))


@pytest.mark.parametrize(
    ("expected_output", "reason"),
    [
        ({"expects_no_draft": True, "reply": _ANSWER, "run_as": " analyst"}, "run_as must be"),
        ({"period": {"last_completed": "WEEK"}}, "a last_completed period states only"),
        ({"reply": {**_ANSWER, "every_turn": "yes"}}, "reply.every_turn must be true or false"),
        (
            # Only asked_first_required is missing: the item still expects a question.
            {
                "expects_clarification": True,
                "or_drafts_filtered_pages": {"using": "label/customer_state", "values": ["Texas"]},
            },
            "it needs asked_first_required",
        ),
        # The run executes the open document's charts: without one in user_context it refuses before the chat.
        (_FIGURES, "needs the open document's aac-v2 definition"),
    ],
)
def test_a_document_item_with_an_unusable_measured_key_is_refused_as_by_a_run(
    expected_output: dict, reason: str
) -> None:
    item = _item("agentic_document_skill", expected_output=expected_output)
    _refuse(item, reason)
    with pytest.raises(ValueError, match=reason):
        _dispatch_agentic(item, "https://h", "t", "ws", 1, None, "ts", None)


def test_an_agent_switcher_turn_may_check_the_document_it_drafts() -> None:
    turns = [
        {"message": "Draft a sales review.", "checks": {"document": {"drafted": True}}},
        {"message": "Drop the last page.", "checks": {"document": {"drafted": True, "removes_last_pages": 1}}},
    ]
    validate_item(_item("agentic_agent_switcher", agent_switcher_input={"agent_id": "a1", "turns": turns}))


def test_an_agent_switcher_page_removal_without_an_earlier_draft_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The item does not load, so `gd-eval validate` reports it INVALID instead of running it."""
    alone = [{"message": "Drop the last page.", "checks": {"document": {"drafted": True, "removes_last_pages": 1}}}]
    # An earlier turn that checks the document but expects no draft leaves nothing to remove pages from either.
    after_no_draft = [{"message": "Hi", "checks": {"document": {"drafted": False}}}, *alone]
    raws = [
        _raw("agentic_agent_switcher", agent_switcher_input={"agent_id": "a1", "turns": t})
        for t in (alone, after_no_draft)
    ]
    assert cli_main.main(["validate", str(_write(tmp_path, *raws))]) == 1
    out = capsys.readouterr().out
    assert out.count("needs an earlier turn with document.drafted: true") == 2, out


@pytest.mark.parametrize("value", [True, False, None])
def test_a_takeaway_may_switch_the_outer_whitespace_check(value: object) -> None:
    validate_item(_item("document_takeaway", expected_output={"format": {"no_outer_whitespace": value}}))
