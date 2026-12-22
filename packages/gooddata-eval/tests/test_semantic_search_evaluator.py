# (C) 2026 GoodData Corporation
from typing import Any

import pytest
from gooddata_eval.core.evaluators import get_evaluator, supported_test_kinds
from gooddata_eval.core.evaluators.semantic_search import SemanticSearchEvaluator
from gooddata_eval.core.models import ChatResult, DatasetItem, SemanticSearchInput

_TYPES: list[Any] = ["attribute", "metric", "visualization"]


def _item(
    expected_output: Any, *, limit: int = 10, object_types: list[Any] | None = None, include_hidden: bool = False
) -> DatasetItem:
    return DatasetItem(
        id="s1",
        dataset_name="semantic_search",
        test_kind="semantic_search",
        question="revenue",
        expected_output=expected_output,
        semantic_search_input=SemanticSearchInput(
            object_types=object_types or _TYPES, deep_search=False, limit=limit, include_hidden=include_hidden
        ),
    )


def _result(*refs: str, error: dict | None = None) -> ChatResult:
    results = [{"type": ref.split("/", 1)[0], "id": ref.split("/", 1)[1], "title": ref} for ref in refs]
    body: dict[str, Any] = {"results": results, "relationships": []}
    if error is not None:
        body["error"] = error
    return ChatResult(text_response=", ".join(refs), raw_response=body)


def _evaluate(expected_output: Any, chat: ChatResult, *, limit: int = 10, include_hidden: bool = False) -> Any:
    ev = SemanticSearchEvaluator()
    item = _item(expected_output, limit=limit, include_hidden=include_hidden)
    ev.validate(item)
    return ev.evaluate(item, chat)


def test_is_registered_without_the_llm_judge_extra() -> None:
    assert "semantic_search" in supported_test_kinds()
    assert isinstance(get_evaluator("semantic_search"), SemanticSearchEvaluator)


def test_expected_id_inside_top_k_passes() -> None:
    ev = _evaluate(
        {"expected_objects": ["metric/net_sales"], "top_k": 3},
        _result("metric/total_sales", "metric/gross_profit", "metric/net_sales", "metric/cogs"),
    )
    assert ev.passed is True
    assert ev.detail["expected_found"] is True
    assert ev.detail["expected_ranks"] == {"metric/net_sales": 3}


def test_expected_id_below_top_k_fails_and_reports_its_rank() -> None:
    ev = _evaluate(
        {"expected_objects": ["metric/net_sales"], "top_k": 2},
        _result("metric/total_sales", "metric/gross_profit", "metric/net_sales"),
    )
    assert ev.passed is False
    assert ev.detail["expected_found"] is False
    assert ev.detail["expected_ranks"] == {"metric/net_sales": 3}


def test_missing_expected_id_has_no_rank() -> None:
    ev = _evaluate({"expected_objects": ["metric/net_sales"]}, _result("metric/cogs"))
    assert ev.passed is False
    assert ev.detail["expected_ranks"] == {"metric/net_sales": None}


def test_any_of_group_passes_on_one_member_and_every_group_is_needed() -> None:
    expected = {"expected_objects": [["metric/net_sales", "metric/total_sales"], "metric/gross_profit"], "top_k": 5}
    ok = _evaluate(expected, _result("metric/total_sales", "metric/gross_profit"))
    one_missing = _evaluate(expected, _result("metric/total_sales", "metric/cogs"))
    assert ok.passed is True
    assert ok.detail["expected_ranks"] == {"metric/net_sales | metric/total_sales": 1, "metric/gross_profit": 2}
    assert one_missing.passed is False


def test_same_id_with_another_type_does_not_count() -> None:
    ev = _evaluate({"expected_objects": ["metric/product_rating"]}, _result("attribute/product_rating"))
    assert ev.passed is False


def test_top_k_defaults_to_the_request_limit() -> None:
    refs = [f"metric/m{i}" for i in range(4)] + ["metric/net_sales"]
    assert _evaluate({"expected_objects": ["metric/net_sales"]}, _result(*refs), limit=5).passed is True
    assert _evaluate({"expected_objects": ["metric/net_sales"]}, _result(*refs, "metric/x"), limit=4).passed is False


def test_forbidden_id_anywhere_in_the_results_fails() -> None:
    expected = {"forbidden_objects": ["visualization/hidden_viz"]}
    assert _evaluate(expected, _result("visualization/a")).passed is True
    failed = _evaluate(expected, _result("visualization/a", "visualization/hidden_viz"))
    assert failed.passed is False
    assert failed.detail["forbidden_absent"] is False
    assert failed.detail["forbidden_returned"] == ["visualization/hidden_viz"]


def test_allowed_types_fails_on_a_result_of_another_type() -> None:
    expected = {"allowed_types": ["visualization"]}
    assert _evaluate(expected, _result("visualization/a", "visualization/b")).passed is True
    failed = _evaluate(expected, _result("visualization/a", "metric/net_sales"))
    assert failed.passed is False
    assert failed.detail["types_allowed"] is False
    assert failed.detail["unexpected_types"] == ["metric"]


def test_max_results_zero_needs_an_empty_list() -> None:
    assert _evaluate({"max_results": 0}, _result()).passed is True
    failed = _evaluate({"max_results": 0}, _result("metric/active_customers"))
    assert failed.passed is False
    assert failed.detail["within_max_results"] is False
    assert failed.detail["result_count"] == 1


def test_a_search_error_never_passes_even_with_an_empty_list() -> None:
    chat = _result(error={"statusCode": 503, "reason": "METADATA_SYNC_IN_PROGRESS"})
    ev = _evaluate({"max_results": 0}, chat)
    assert ev.passed is False
    assert ev.detail["search_error"] == "METADATA_SYNC_IN_PROGRESS"
    assert ev.error is not None


def test_a_result_without_type_or_id_is_not_read_as_a_match() -> None:
    chat = ChatResult(raw_response={"results": [{"title": "Net Sales"}]})
    assert _evaluate({"expected_objects": ["metric/net_sales"]}, chat).passed is False


def test_only_the_checks_the_item_asks_for_are_reported() -> None:
    ev = _evaluate({"expected_objects": ["metric/net_sales"]}, _result("metric/net_sales"))
    assert {k for k, v in ev.detail.items() if isinstance(v, bool)} == {"expected_found", "hidden_absent"}


@pytest.mark.parametrize(
    ("expected_output", "message"),
    [
        ({}, "at least one"),
        ({"test_kind": "semantic_search"}, "at least one"),
        (None, "JSON object"),
        ({"expected_objects": []}, "expected_objects"),
        ({"expected_objects": ["net_sales"]}, "type/id"),
        ({"expected_objects": ["/net_sales"]}, "type/id"),
        ({"expected_objects": ["metric:net_sales"]}, "type/id"),
        ({"expected_objects": [[]]}, "expected_objects"),
        ({"expected_objects": ["metric/a"], "top_k": 0}, "top_k"),
        ({"expected_objects": ["metric/a"], "top_k": True}, "top_k"),
        ({"expected_objects": ["metric/a"], "top_k": 11}, "top_k"),
        ({"max_results": -1}, "max_results"),
        ({"max_results": False}, "max_results"),
        ({"max_results": 0, "expected_objects": ["metric/a"]}, "max_results"),
        ({"forbidden_objects": "visualization/a"}, "forbidden_objects"),
        ({"allowed_types": []}, "allowed_types"),
        ({"expected_objects": ["metric/a"], "expectd_ids": ["metric/b"]}, "expectd_ids"),
        ({"forbidden_objects": ["visualization/a"], "top_k": 3}, "top_k grades expected_objects only"),
        ({"max_results": 10}, "max_results"),
        ({"expected_objects": ["metric/ net_sales"]}, "no spaces"),
        ({"expected_objects": ["metric/net_sales "]}, "no spaces"),
        ({"forbidden_objects": [" visualization/a"]}, "no spaces"),
        ({"expected_objects": ["Metric/net_sales"]}, "uppercase"),
        ({"forbidden_objects": ["visualization/hidden viz"]}, "no spaces"),
        ({"forbidden_objects": ["visualization/hidden\tviz"]}, "no spaces"),
        ({"expected_objects": ["metric//net_sales"]}, "type/id"),
        ({"expected_objects": ["metric/a/b"]}, "type/id"),
        ({"expected_objects": ["metric/"]}, "type/id"),
    ],
)
def test_validate_rejects_a_malformed_expected_output(expected_output: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SemanticSearchEvaluator().validate(_item(expected_output))


def test_validate_is_callable_on_the_class_like_its_siblings() -> None:
    SemanticSearchEvaluator.validate(_item({"max_results": 0}))
    with pytest.raises(ValueError, match="at least one"):
        SemanticSearchEvaluator.validate(_item({}))


def test_validate_rejects_an_item_without_its_input() -> None:
    item = DatasetItem(
        id="s1", dataset_name="d", test_kind="semantic_search", question="q", expected_output={"max_results": 0}
    )
    with pytest.raises(ValueError, match="semantic_search_input"):
        SemanticSearchEvaluator().validate(item)


def test_evaluate_without_validate_reports_the_malformed_item() -> None:
    ev = SemanticSearchEvaluator().evaluate(_item({}), _result("metric/a"))
    assert ev.passed is False
    assert ev.error is not None


@pytest.mark.parametrize(
    "expected_output", [{"forbidden_objects": ["visualization/hidden_viz"]}, {"allowed_types": ["metric"]}]
)
def test_forbidden_or_allowed_alone_fails_on_an_empty_list(expected_output: dict) -> None:
    ev = _evaluate(expected_output, _result())
    assert ev.passed is False
    assert ev.detail["has_results"] is False


def test_has_results_is_not_added_when_expected_objects_already_need_a_result() -> None:
    ev = _evaluate({"expected_objects": ["metric/a"], "forbidden_objects": ["metric/b"]}, _result("metric/a"))
    assert ev.passed is True
    assert "has_results" not in ev.detail


@pytest.mark.parametrize(
    ("expected_output", "message"),
    [
        ({"forbidden_objects": ["insight/hidden_viz"]}, "insight"),
        ({"forbidden_objects": ["viz/hidden_viz"]}, "viz"),
        ({"forbidden_objects": ["fact/price"]}, "not among the requested object_types"),
        ({"expected_objects": ["dashboard/d1"]}, "not among the requested object_types"),
        ({"allowed_types": ["Visualization"]}, "not among the requested object_types"),
        ({"allowed_types": ["fact"]}, "not among the requested object_types"),
        (
            {"expected_objects": ["metric/a"], "forbidden_objects": ["metric/a"]},
            "both expected_objects and forbidden_objects",
        ),
        ({"expected_objects": ["metric/a", ["metric/a", "metric/b"]]}, "more than one expected_objects entry"),
        (
            {"expected_objects": [["metric/a", "metric/b"], ["metric/b", "metric/c"]]},
            "more than one expected_objects entry",
        ),
        ({"expected_objects": [["metric/a", "metric/a"]]}, "metric/a listed twice in one expected_objects entry"),
        ({"expected_objects": [["metric/a", "metric/b"]], "forbidden_objects": ["metric/b"]}, "both expected_objects"),
    ],
)
def test_validate_rejects_an_object_the_search_can_never_return(expected_output: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SemanticSearchEvaluator.validate(_item(expected_output))


def test_the_date_and_parameter_types_are_accepted_when_requested() -> None:
    item = _item(
        {"expected_objects": ["parameter/p1"], "allowed_types": ["date", "parameter"]},
        object_types=["date", "parameter"],
    )
    SemanticSearchEvaluator.validate(item)


@pytest.mark.parametrize(
    "expected_output",
    [
        {"forbidden_objects": ["visualization/hidden_viz"], "max_results": 3},
        {"allowed_types": ["metric"], "max_results": 5},
        {"max_results": 5},
    ],
)
def test_a_positive_max_results_without_expected_objects_still_needs_a_result(expected_output: dict) -> None:
    ev = _evaluate(expected_output, _result())
    assert ev.passed is False
    assert ev.detail["has_results"] is False


def test_max_results_zero_is_the_only_check_that_passes_on_an_empty_list() -> None:
    ev = _evaluate({"max_results": 0}, _result())
    assert ev.passed is True
    assert "has_results" not in ev.detail


def test_the_results_are_read_from_the_raw_response_not_from_chat_parts() -> None:
    chat = ChatResult(
        search_results=[{"objects": [{"type": "metric", "id": "net_sales"}]}],
        raw_response={"results": [{"type": "metric", "id": "net_sales"}]},
    )
    ev = _evaluate({"expected_objects": ["metric/net_sales"], "top_k": 1}, chat)
    assert ev.passed is True
    assert ev.detail["returned"] == ["metric/net_sales"]


def test_an_any_of_group_is_ranked_by_its_best_member() -> None:
    refs = ["metric/a", *[f"metric/x{i}" for i in range(5)], "metric/b"]
    ev = _evaluate({"expected_objects": [["metric/b", "metric/a"]], "top_k": 5}, _result(*refs))
    assert ev.passed is True
    assert ev.detail["expected_ranks"] == {"metric/b | metric/a": 1}


def test_overlapping_expected_and_forbidden_is_called_contradictory_not_impossible() -> None:
    with pytest.raises(ValueError, match="contradictory") as raised:
        SemanticSearchEvaluator.validate(
            _item({"expected_objects": [["metric/a", "metric/b"]], "forbidden_objects": ["metric/b"]})
        )
    assert "never pass" not in str(raised.value)


def test_a_result_without_a_type_is_named_as_such() -> None:
    chat = ChatResult(raw_response={"results": [{"id": "a"}]})
    ev = _evaluate({"allowed_types": ["visualization"]}, chat)
    assert ev.passed is False
    assert ev.detail["unexpected_types"] == ["(result without a type)"]


def test_a_hidden_result_fails_every_item() -> None:
    chat = ChatResult(
        raw_response={
            "results": [
                {"type": "metric", "id": "net_sales", "isHidden": False},
                {"type": "visualization", "id": "secret", "isHidden": True},
            ]
        }
    )
    ev = _evaluate({"expected_objects": ["metric/net_sales"]}, chat)
    assert ev.passed is False
    assert ev.detail["expected_found"] is True
    assert ev.detail["hidden_absent"] is False
    assert ev.detail["hidden_returned"] == ["visualization/secret"]


def test_a_result_without_the_hidden_flag_counts_as_visible() -> None:
    ev = _evaluate({"expected_objects": ["metric/net_sales"]}, _result("metric/net_sales"))
    assert ev.detail["hidden_absent"] is True


def test_an_item_that_includes_hidden_objects_does_not_grade_them() -> None:
    chat = ChatResult(raw_response={"results": [{"type": "visualization", "id": "secret", "isHidden": True}]})
    ev = _evaluate({"expected_objects": ["visualization/secret"]}, chat, include_hidden=True)
    assert ev.passed is True
    assert "hidden_absent" not in ev.detail


def test_a_hidden_result_without_a_type_or_id_is_named_as_such() -> None:
    chat = ChatResult(raw_response={"results": [{"type": "metric", "id": "net_sales"}, {"isHidden": True}]})
    ev = _evaluate({"expected_objects": ["metric/net_sales"]}, chat)
    assert ev.detail["hidden_returned"] == ["(result without a type or id)"]


def test_validate_rejects_an_object_that_is_not_a_string() -> None:
    with pytest.raises(ValueError, match="each object must be a 'type/id' string, got int"):
        SemanticSearchEvaluator.validate(_item({"expected_objects": [5]}))


def test_a_result_that_is_not_an_object_has_no_ref_and_no_type() -> None:
    chat = ChatResult(raw_response={"results": ["metric/net_sales", {"type": "metric", "id": "net_sales"}]})
    ev = _evaluate({"expected_objects": ["metric/net_sales"], "allowed_types": ["metric"]}, chat)
    assert ev.detail["expected_ranks"] == {"metric/net_sales": 2}
    assert ev.detail["returned"] == ["metric/net_sales"]
    assert ev.detail["unexpected_types"] == ["(result without a type)"]
    assert ev.detail["hidden_absent"] is True


@pytest.mark.parametrize(
    ("expected_output", "message"),
    [
        (
            {"expected_objects": ["metric/a"], "allowed_types": ["attribute"]},
            "metric/a has no object of an allowed_types type",
        ),
        (
            {"expected_objects": [["metric/a", "metric/b"]], "allowed_types": ["attribute"]},
            "metric/a | metric/b has no object of an allowed_types type",
        ),
        ({"expected_objects": ["metric/a", "metric/b"], "top_k": 1}, "2 expected_objects entries, more than top_k 1"),
        (
            {"expected_objects": ["metric/a", "metric/b"], "max_results": 1},
            "2 expected_objects entries, more than max_results 1",
        ),
    ],
)
def test_validate_rejects_checks_no_response_can_pass(expected_output: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        SemanticSearchEvaluator.validate(_item(expected_output))


def test_validate_rejects_more_expected_entries_than_the_default_top_k() -> None:
    expected = {"expected_objects": ["metric/a", "metric/b", "metric/c"]}
    with pytest.raises(ValueError, match="3 expected_objects entries, more than top_k 2"):
        SemanticSearchEvaluator.validate(_item(expected, limit=2))


@pytest.mark.parametrize(
    "expected_output",
    [
        {"expected_objects": [["metric/a", "attribute/b"]], "allowed_types": ["attribute"]},
        {"expected_objects": ["metric/a", "metric/b"], "top_k": 2},
        {"expected_objects": ["metric/a", "metric/b"], "max_results": 2},
        {"expected_objects": [["metric/a", "metric/b", "metric/c"]], "top_k": 1, "max_results": 1},
    ],
)
def test_validate_keeps_checks_a_response_can_pass(expected_output: dict) -> None:
    SemanticSearchEvaluator.validate(_item(expected_output))


@pytest.mark.parametrize(
    "expected_output",
    [
        {"expected_objects": ["metric/a"], "top_k": 20},
        {"expected_objects": ["metric/a b"]},
        {"allowed_types": ["fact"]},
        {"max_results": 10},
        {"top_k": 3},
        {},
        [],
    ],
)
def test_every_validation_error_names_the_item_once(expected_output: Any) -> None:
    with pytest.raises(ValueError, match="^semantic_search item 's1': ") as raised:
        SemanticSearchEvaluator.validate(_item(expected_output))
    assert str(raised.value).count("semantic_search item") == 1
