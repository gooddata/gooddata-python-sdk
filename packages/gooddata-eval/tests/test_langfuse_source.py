# (C) 2026 GoodData Corporation
import re
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gooddata_eval.core.dataset.langfuse_source import (
    DatasetItemNotFoundError,
    _infer_test_kind,
    _item_from_raw,
    _make_client,
    load_langfuse_dataset,
)
from gooddata_eval.core.evaluators.semantic_search import SemanticSearchEvaluator
from gooddata_eval.core.models import DatasetItem
from gooddata_eval.core.validation import validate_item


def _raw_item(item_id, question, expected_output, dataset_name="ds"):
    return {
        "id": item_id,
        "datasetName": dataset_name,
        "input": {"question": question},
        "expectedOutput": expected_output,
    }


def test_item_from_raw_dict_input():
    raw = _raw_item("lf-1", "Show revenue", {"visualization": {"id": "x", "type": "", "query": {"fields": {}}}})
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.id == "lf-1"
    assert item.question == "Show revenue"
    # expected_output carries a "visualization" key, so _infer_test_kind classifies it as production agentic vis
    assert item.test_kind == "vis_agentic"
    assert item.dataset_name == "ds"


def test_item_from_raw_plain_string_input():
    raw = {
        "id": "lf-2",
        "datasetName": "ds",
        "input": "Show orders",
        "expectedOutput": {"visualization": {"id": "x", "type": "", "query": {"fields": {}}}},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.question == "Show orders"


def test_item_from_raw_maps_summary_input_from_input_object():
    raw = {
        "id": "lf-sum-1",
        "datasetName": "ds",
        "input": {"question": "Summarize the dashboard", "summary_input": {"dashboard_id": "dash1"}},
        "expectedOutput": {"test_kind": "dashboard_summary", "must_include": ["x"]},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "dashboard_summary"
    assert item.question == "Summarize the dashboard"
    assert item.summary_input is not None
    assert item.summary_input.dashboard_id == "dash1"


def test_item_from_raw_maps_summary_input_from_metadata():
    raw = {
        "id": "lf-sum-2",
        "datasetName": "ds",
        "input": "Summarize it",
        "metadata": {"summary_input": {"dashboard_id": "dash2", "visualizations": ["v1"]}},
        "expectedOutput": {"test_kind": "dashboard_summary"},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="dashboard_summary")
    assert item.summary_input.dashboard_id == "dash2"
    assert item.summary_input.visualizations == ["v1"]


def test_item_from_raw_rejects_an_unknown_summary_input_key_naming_the_item() -> None:
    raw = {
        "id": "lf-sum-3",
        "datasetName": "ds",
        "input": {"question": "Summarize it", "summary_input": {"dashboard_id": "dash1", "agentId": "a1"}},
        "expectedOutput": {"test_kind": "dashboard_summary", "must_include": ["x"]},
    }
    with pytest.raises(ValueError, match="(?s)'lf-sum-3': invalid summary_input.*agentId"):
        _item_from_raw(raw, dataset_name="ds", test_kind="dashboard_summary")


@pytest.mark.parametrize(
    ("raw_input", "metadata", "expected_extra"),
    [
        ({"question": "Summarize it", "summary_input": "dash1"}, {"summary_input": {"dashboard_id": "dash2"}}, {}),
        ("Summarize it", {"summary_input": "dash1"}, {"summary_input": {"dashboard_id": "dash2"}}),
        ("Summarize it", {}, {"summary_input": "dash1"}),
    ],
)
def test_item_from_raw_rejects_a_summary_input_that_is_not_an_object(
    raw_input: Any, metadata: dict, expected_extra: dict
) -> None:
    raw = {
        "id": "lf-sum-4",
        "datasetName": "ds",
        "input": raw_input,
        "metadata": metadata,
        "expectedOutput": {"test_kind": "dashboard_summary", "must_include": ["x"], **expected_extra},
    }
    with pytest.raises(ValueError, match="'lf-sum-4': summary_input must be a JSON object, got str"):
        _item_from_raw(raw, dataset_name="ds", test_kind="dashboard_summary")


def test_item_from_raw_summary_input_absent_is_none():
    raw = _raw_item("lf-3", "Show revenue", {"visualization": {"id": "x", "type": "", "query": {"fields": {}}}})
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.summary_input is None


def test_langfuse_item_takeaway_input_from_input_object() -> None:
    raw = {
        "id": "lf-tk-1",
        "datasetName": "ds",
        "input": {"question": "Takeaway for the page", "takeaway_input": {"visualizations": ["v1"]}},
        "metadata": {"takeaway_input": {"visualizations": ["from-metadata"]}},
        "expectedOutput": {"test_kind": "document_takeaway"},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.takeaway_input is not None
    assert item.takeaway_input.visualizations == ["v1"]


def test_langfuse_item_takeaway_input_from_metadata() -> None:
    raw = {
        "id": "lf-tk-2",
        "datasetName": "ds",
        "input": "Takeaway for the page",
        "metadata": {"takeaway_input": {"visualizations": ["v2"], "max_characters": 1000}},
        "expectedOutput": {"must_include": ["revenue"]},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "document_takeaway"
    assert item.takeaway_input.visualizations == ["v2"]
    assert item.takeaway_input.max_characters == 1000


def test_langfuse_item_takeaway_input_from_expected_output() -> None:
    raw = {
        "id": "lf-tk-5",
        "datasetName": "ds",
        "input": "Takeaway for the page",
        "expectedOutput": {"takeaway_input": {"visualizations": ["v3"]}},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "document_takeaway"
    assert item.takeaway_input.visualizations == ["v3"]


def test_langfuse_item_structural_kind_beats_takeaway_input() -> None:
    raw = {
        "id": "lf-tk-6",
        "datasetName": "ds",
        "input": {"question": "Show revenue", "takeaway_input": {"visualizations": ["v1"]}},
        "expectedOutput": {"visualization": {"id": "x", "type": "", "query": {"fields": {}}}},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "vis_agentic"


def test_langfuse_item_invalid_takeaway_input_names_the_item() -> None:
    raw = {
        "id": "lf-tk-bad",
        "datasetName": "ds",
        "input": {"question": "Takeaway", "takeaway_input": {"visualizations": ["v1"], "max_chars": 400}},
        "expectedOutput": {},
    }
    with pytest.raises(ValueError, match=r"(?s)'lf-tk-bad'.*max_chars"):
        _item_from_raw(raw, dataset_name="ds", test_kind="visualization")


@pytest.mark.parametrize("takeaway_input", ["v1", ["v1"]])
def test_langfuse_item_non_object_takeaway_input_names_the_item(takeaway_input: object) -> None:
    raw = {
        "id": "lf-tk-shape",
        "datasetName": "ds",
        "input": "Takeaway",
        "metadata": {"takeaway_input": takeaway_input},
        "expectedOutput": {},
    }
    with pytest.raises(ValueError, match="'lf-tk-shape'.*takeaway_input"):
        _item_from_raw(raw, dataset_name="ds", test_kind="visualization")


def test_langfuse_item_infers_document_takeaway_kind() -> None:
    raw = {
        "id": "lf-tk-3",
        "datasetName": "ds",
        "input": {"question": "Takeaway for the page", "takeaway_input": {"visualizations": ["v1"]}},
        "expectedOutput": {"no_data": False, "must_include": ["revenue"]},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "document_takeaway"


def test_langfuse_item_explicit_kind_beats_takeaway_input() -> None:
    raw = {
        "id": "lf-tk-4",
        "datasetName": "ds",
        "input": {"question": "Takeaway for the page", "takeaway_input": {"visualizations": ["v1"]}},
        "expectedOutput": {"test_kind": "agentic_general_question"},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "agentic_general_question"


def test_load_langfuse_dataset_calls_rest_api(monkeypatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")

    item = _raw_item("i1", "How many orders?", {"visualization": {"id": "v", "type": "", "query": {"fields": {}}}})
    api_response = {"data": [item], "meta": {"totalItems": 1}}

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = api_response

    mock_client = MagicMock()
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    mock_client.get.return_value = mock_resp

    with patch("gooddata_eval.core.dataset.langfuse_source.httpx.Client", return_value=mock_client):
        items = load_langfuse_dataset("my_dataset")

    assert len(items) == 1
    assert items[0].id == "i1"
    assert items[0].question == "How many orders?"
    mock_client.get.assert_called_once()
    call_args = mock_client.get.call_args
    assert call_args[0][0] == "/api/public/dataset-items"
    assert call_args[1]["params"]["datasetName"] == "my_dataset"


def test_make_client_prefers_langfuse_base_url_over_host(monkeypatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://base.example.com")
    monkeypatch.setenv("LANGFUSE_HOST", "https://host.example.com")

    client = _make_client()
    try:
        assert str(client.base_url).rstrip("/") == "https://base.example.com"
    finally:
        client.close()


def test_load_langfuse_dataset_raises_on_missing_credentials(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)

    with pytest.raises(RuntimeError, match="credentials not set"):
        load_langfuse_dataset("any_dataset")


def test_item_from_raw_maps_user_context_from_metadata():
    """A widget/view attachment lives in metadata and must survive the round trip.

    Without this, an attachment-driven item silently runs as a bare question and
    fails for the wrong reason.
    """
    raw = {
        "id": "lf-ctx-1",
        "datasetName": "ds",
        "input": "What does the visualization I attached show?",
        "metadata": {
            "user_context": {"referencedObjects": [{"objects": [{"type": "WIDGET", "id": "campaign_spend"}]}]}
        },
        "expectedOutput": "PASS if it describes the attached chart.",
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="agentic_general_question")
    assert item.user_context == {"referencedObjects": [{"objects": [{"type": "WIDGET", "id": "campaign_spend"}]}]}


def test_item_from_raw_maps_user_context_from_input_object():
    raw = {
        "id": "lf-ctx-2",
        "datasetName": "ds",
        "input": {
            "question": "Summarize the chart I attached.",
            "user_context": {"referencedObjects": [{"objects": [{"type": "WIDGET", "id": "w1"}]}]},
        },
        "expectedOutput": "PASS if summarized.",
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="agentic_general_question")
    assert item.question == "Summarize the chart I attached."
    assert item.user_context == {"referencedObjects": [{"objects": [{"type": "WIDGET", "id": "w1"}]}]}


def test_item_from_raw_user_context_absent_is_none():
    raw = _raw_item("lf-ctx-3", "No attachment here", "PASS if answered.")
    item = _item_from_raw(raw, dataset_name="ds", test_kind="agentic_general_question")
    assert item.user_context is None


@pytest.mark.parametrize("value", ["dashboard_000", ["dashboard_000"], 42])
def test_item_from_raw_rejects_a_user_context_that_is_not_an_object(value: object) -> None:
    """Skipped, it would ask the item without its context and fail for an unrelated reason."""
    raw = {**_raw_item("lf-ctx-4", "What does this show?", "PASS if described."), "metadata": {"user_context": value}}
    with pytest.raises(ValueError, match="lf-ctx-4.*must be a JSON object"):
        _item_from_raw(raw, dataset_name="ds", test_kind="agentic_general_question")


def test_item_from_raw_user_context_null_is_none() -> None:
    raw = {**_raw_item("lf-ctx-5", "Anything?", "PASS if answered."), "metadata": {"user_context": None}}
    assert _item_from_raw(raw, dataset_name="ds", test_kind="agentic_general_question").user_context is None


def test_item_from_raw_test_kind_from_metadata_beats_default():
    """A string expectedOutput gives _infer_test_kind nothing to work with, so a
    judge-rubric dataset has to carry its kind in metadata or rely on --kind."""
    raw = {
        "id": "lf-kind-1",
        "datasetName": "ds",
        "input": "What is data normalization?",
        "metadata": {"test_kind": "agentic_general_question"},
        "expectedOutput": "PASS if it explains normalization.",
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "agentic_general_question"


def test_item_from_raw_expected_output_test_kind_beats_metadata():
    """expectedOutput.test_kind is the pre-existing explicit override; keep it winning."""
    raw = {
        "id": "lf-kind-2",
        "datasetName": "ds",
        "input": "Summarize it",
        "metadata": {"test_kind": "agentic_general_question"},
        "expectedOutput": {"test_kind": "dashboard_summary"},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "dashboard_summary"


def test_a_blank_test_kind_declaration_falls_back_to_the_default():
    # "" is a str, so a blank declaration used to beat both the structural checks and the
    # CLI --kind default; the item was then skipped as an unsupported test_kind.
    assert _infer_test_kind({"test_kind": ""}, "visualization") == "visualization"
    assert _infer_test_kind({"test_kind": "   "}, "visualization") == "visualization"
    assert _infer_test_kind({}, "visualization", {"test_kind": ""}) == "visualization"
    # A real declaration still wins, and is stripped.
    assert _infer_test_kind({"test_kind": " agentic_guardrail "}, "visualization") == "agentic_guardrail"


_EXPECTED = {"visualization": {"id": "x", "type": "", "query": {"fields": {}}}}

# One question, four locales -- the shape every published fixture dataset actually has.
_LOCALE_ITEMS = [
    {**_raw_item(f"q1-{lang}", "Show revenue", _EXPECTED), "metadata": {"language": lang, "complexity": "Basic"}}
    for lang in ("en", "es", "fr", "pt")
]


@pytest.fixture
def locale_dataset(monkeypatch):
    """Serve `_LOCALE_ITEMS` from a mocked REST API, and hand back the mock client."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"data": _LOCALE_ITEMS, "meta": {"totalItems": len(_LOCALE_ITEMS)}}

    mock_client = MagicMock()
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    mock_client.get.return_value = mock_resp

    with patch("gooddata_eval.core.dataset.langfuse_source.httpx.Client", return_value=mock_client):
        yield mock_client


def test_item_metadata_survives_the_load(locale_dataset):
    """The Langfuse item metadata reaches DatasetItem.metadata verbatim."""
    items = load_langfuse_dataset("search_tool_dataset")
    assert items[0].metadata == {"language": "en", "complexity": "Basic"}


def test_an_item_without_metadata_gets_an_empty_dict(monkeypatch):
    item = _item_from_raw(_raw_item("lf-nometa", "Show revenue", _EXPECTED), dataset_name="ds", test_kind="vis_agentic")
    assert item.metadata == {}


def test_no_filter_returns_every_item(locale_dataset):
    assert len(load_langfuse_dataset("search_tool_dataset")) == 4


def test_metadata_filter_selects_one_locale(locale_dataset):
    items = load_langfuse_dataset("search_tool_dataset", metadata_filter={"language": "es"})
    assert [item.id for item in items] == ["q1-es"]


def test_metadata_filter_requires_every_key_to_match(locale_dataset):
    """Keys are ANDed; a dataset-wide key plus a selective one still narrows."""
    items = load_langfuse_dataset("search_tool_dataset", metadata_filter={"language": "fr", "complexity": "Basic"})
    assert [item.id for item in items] == ["q1-fr"]


def test_metadata_filter_matching_nothing_raises_rather_than_running_zero_items(locale_dataset):
    with pytest.raises(ValueError, match="none matched the requested filter"):
        load_langfuse_dataset("search_tool_dataset", metadata_filter={"language": "de"})


def test_item_ids_selects_a_subset_and_keeps_source_order(locale_dataset):
    items = load_langfuse_dataset("search_tool_dataset", item_ids=["q1-pt", "q1-en"])
    assert [item.id for item in items] == ["q1-en", "q1-pt"]


def test_item_ids_and_metadata_filter_intersect(locale_dataset):
    items = load_langfuse_dataset(
        "search_tool_dataset", item_ids=["q1-en", "q1-es"], metadata_filter={"language": "es"}
    )
    assert [item.id for item in items] == ["q1-es"]


def test_an_unknown_item_id_raises_and_names_what_is_missing(locale_dataset):
    """Silently returning the ids that did exist would read downstream as a pass-rate change."""
    with pytest.raises(DatasetItemNotFoundError) as excinfo:
        load_langfuse_dataset("search_tool_dataset", item_ids=["q1-en", "q1-de", "q1-zz"])
    assert excinfo.value.missing == ["q1-de", "q1-zz"]
    assert "q1-de, q1-zz" in str(excinfo.value)


def test_a_filter_key_the_item_does_not_have_never_matches(locale_dataset):
    """An item with no `runner` is not an item for every runner."""
    with pytest.raises(ValueError, match="none matched the requested filter"):
        load_langfuse_dataset("search_tool_dataset", metadata_filter={"runner": "1"})


def test_metadata_values_compare_as_strings(monkeypatch):
    """The filter arrives from a CLI `KEY=VALUE`, so the item's own int/bool must still match."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")

    raw = [{**_raw_item("q-num", "Show revenue", _EXPECTED), "metadata": {"runner": 1, "critical": False}}]
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"data": raw, "meta": {"totalItems": 1}}
    mock_client = MagicMock()
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    mock_client.get.return_value = mock_resp

    with patch("gooddata_eval.core.dataset.langfuse_source.httpx.Client", return_value=mock_client):
        items = load_langfuse_dataset("ds", metadata_filter={"runner": "1", "critical": "False"})
    assert [item.id for item in items] == ["q-num"]


def _serve(monkeypatch, raw_items):
    """Patch the REST client to return `raw_items` as one page."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    monkeypatch.setenv("LANGFUSE_HOST", "https://cloud.langfuse.com")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"data": raw_items, "meta": {"totalItems": len(raw_items)}}
    mock_client = MagicMock()
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    mock_client.get.return_value = mock_resp
    return patch("gooddata_eval.core.dataset.langfuse_source.httpx.Client", return_value=mock_client)


def test_an_unknown_item_id_in_an_empty_dataset_still_names_the_id(monkeypatch):
    """Asking an empty dataset for an id names the missing id, not just "dataset is empty"."""
    with _serve(monkeypatch, []), pytest.raises(DatasetItemNotFoundError) as excinfo:
        load_langfuse_dataset("ds", item_ids=["q-zz"])
    assert excinfo.value.missing == ["q-zz"]


def test_an_empty_dataset_without_item_ids_still_says_it_is_empty(monkeypatch):
    with _serve(monkeypatch, []), pytest.raises(ValueError, match="contains no items"):
        load_langfuse_dataset("ds")


# Input shape `{"prompt": ...}` has no `question`, so parsing this item raises.
_UNPARSEABLE = {"id": "q-bad", "input": {"prompt": "Other question"}, "metadata": {"language": "de"}}


def test_an_unselected_unparseable_item_does_not_fail_selection_by_id(monkeypatch):
    raw = [{**_raw_item("q-ok", "Show revenue", _EXPECTED), "metadata": {"language": "en"}}, _UNPARSEABLE]
    with _serve(monkeypatch, raw):
        items = load_langfuse_dataset("ds", item_ids=["q-ok"])
    assert [item.id for item in items] == ["q-ok"]


def test_an_unselected_unparseable_item_does_not_fail_selection_by_metadata(monkeypatch):
    raw = [{**_raw_item("q-ok", "Show revenue", _EXPECTED), "metadata": {"language": "en"}}, _UNPARSEABLE]
    with _serve(monkeypatch, raw):
        items = load_langfuse_dataset("ds", metadata_filter={"language": "en"})
    assert [item.id for item in items] == ["q-ok"]


def test_a_selected_unparseable_item_still_raises(monkeypatch):
    """Selecting first must not turn a broken item into a silently skipped one."""
    with _serve(monkeypatch, [_UNPARSEABLE]), pytest.raises(ValueError, match="Unsupported Langfuse item input"):
        load_langfuse_dataset("ds", item_ids=["q-bad"])


def test_filtering_does_not_change_the_request_sent_to_langfuse(locale_dataset):
    """The endpoint cannot select by item id or metadata; filtering is ours, after the fetch.

    Guards against a later "optimisation" that passes these through as query params, which
    Langfuse would ignore -- the filter would silently stop working.
    """
    load_langfuse_dataset("search_tool_dataset", item_ids=["q1-en"], metadata_filter={"language": "en"})
    params = locale_dataset.get.call_args[1]["params"]
    assert set(params) == {"datasetName", "limit", "page"}


def test_a_blank_declaration_does_not_hide_a_real_one_behind_it():
    # The lookup must not stop at the first *string* it finds: a blank
    # expectedOutput.test_kind used to shadow a valid metadata.test_kind, and the item
    # then fell through to structural inference or the CLI default.
    assert _infer_test_kind({"test_kind": ""}, "visualization", {"test_kind": "agentic_guardrail"}) == (
        "agentic_guardrail"
    )
    assert _infer_test_kind({"test_kind": "  "}, "visualization", {"test_kind": "agentic_guardrail"}) == (
        "agentic_guardrail"
    )
    # expectedOutput still wins when it actually declares something.
    assert _infer_test_kind({"test_kind": "agentic_search"}, "visualization", {"test_kind": "agentic_guardrail"}) == (
        "agentic_search"
    )


def test_langfuse_item_catalog_input_from_metadata_sets_the_kind() -> None:
    raw = {
        "id": "lf-cat-1",
        "datasetName": "ds",
        "input": "Title for the metric 'ARPU'",
        "metadata": {"catalog_input": {"object_type": "Metric", "object_id": "arpu", "output": "title"}},
        "expectedOutput": {"must_include": ["average revenue"]},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "catalog_metadata"
    assert item.catalog_input is not None
    assert item.catalog_input.object_id == "arpu"


def test_langfuse_item_invalid_catalog_input_raises() -> None:
    raw = {
        "id": "lf-cat-2",
        "datasetName": "ds",
        "input": "Title",
        "metadata": {"catalog_input": {"object_type": "Metric", "object_id": "arpu", "output": "summary"}},
        "expectedOutput": {},
    }
    with pytest.raises(ValueError, match="invalid catalog_input"):
        _item_from_raw(raw, dataset_name="ds", test_kind="visualization")


def test_langfuse_item_catalog_input_that_is_not_an_object_raises() -> None:
    raw = {
        "id": "lf-cat-3",
        "datasetName": "ds",
        "input": "Title",
        "metadata": {"catalog_input": "arpu"},
        "expectedOutput": {},
    }
    with pytest.raises(ValueError, match="must be a JSON object"):
        _item_from_raw(raw, dataset_name="ds", test_kind="visualization")


def test_langfuse_item_explicit_test_kind_beats_catalog_input() -> None:
    raw = {
        "id": "lf-cat-4",
        "datasetName": "ds",
        "input": "Title",
        "metadata": {
            "test_kind": "general_question",
            "catalog_input": {"object_type": "Metric", "object_id": "arpu", "output": "title"},
        },
        "expectedOutput": {},
    }
    assert _item_from_raw(raw, dataset_name="ds", test_kind="visualization").test_kind == "general_question"


def test_langfuse_item_metadata_test_kind_routes_to_agentic_knowledge() -> None:
    """No other marker: metadata.test_kind alone beats the CLI default."""
    raw = {
        "id": "lf-kn-1",
        "datasetName": "agent_knowledge",
        "input": "And 45 %?",
        "metadata": {"test_kind": "agentic_knowledge"},
        "expectedOutput": {"setup_turns": ["Who must approve a 30 % discount?"], "expected_documents": ["x"]},
    }
    item = _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    assert item.test_kind == "agentic_knowledge"
    assert item.question == "And 45 %?"
    assert item.expected_output == raw["expectedOutput"]


def test_langfuse_item_semantic_search_input_from_input_sets_the_kind() -> None:
    raw = {
        "id": "lf-ss-1",
        "datasetName": "semantic_search",
        "input": {
            "question": "revenue",
            "semantic_search_input": {"object_types": ["metric"], "deep_search": False, "limit": 10},
        },
        "expectedOutput": {"expected_objects": ["metric/net_sales"], "top_k": 5},
    }
    item = _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")
    assert item.test_kind == "semantic_search"
    assert item.question == "revenue"
    assert item.semantic_search_input is not None
    assert item.semantic_search_input.object_types == ["metric"]
    assert item.semantic_search_input.deep_search is False


def test_langfuse_item_semantic_search_input_from_metadata_sets_the_kind() -> None:
    raw = {
        "id": "lf-ss-2",
        "datasetName": "semantic_search",
        "input": "revenue",
        "metadata": {"semantic_search_input": {"object_types": ["visualization"], "deep_search": True}},
        "expectedOutput": {"max_results": 0},
    }
    item = _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")
    assert item.test_kind == "semantic_search"
    assert item.semantic_search_input is not None
    assert item.semantic_search_input.deep_search is True


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"object_types": [], "deep_search": False}, "invalid semantic_search_input"),
        ({"object_types": ["metric"], "deep_search": 1}, "invalid semantic_search_input"),
        ({"object_types": ["metric"], "deep_search": False, "limit": True}, "invalid semantic_search_input"),
        ({"object_types": ["metric"]}, "invalid semantic_search_input"),
        ({"object_types": ["metric"], "deep_search": False, "include_hidden": "yes"}, "invalid semantic_search_input"),
        ("metric", "must be a JSON object"),
    ],
)
def test_langfuse_item_invalid_semantic_search_input_raises(value: object, message: str) -> None:
    raw = {
        "id": "lf-ss-3",
        "datasetName": "semantic_search",
        "input": "revenue",
        "metadata": {"semantic_search_input": value},
        "expectedOutput": {"max_results": 0},
    }
    with pytest.raises(ValueError, match=message):
        _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")


def test_langfuse_item_semantic_search_input_in_expected_output_is_refused() -> None:
    raw = {
        "id": "lf-ss-4",
        "datasetName": "semantic_search",
        "input": "revenue",
        "expectedOutput": {
            "semantic_search_input": {"object_types": ["metric"], "deep_search": False},
            "max_results": 0,
        },
    }
    with pytest.raises(ValueError, match="belongs in the item's input or metadata, not expectedOutput"):
        _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")


def test_langfuse_item_semantic_search_input_in_snake_case_expected_output_is_refused() -> None:
    raw = {
        "id": "lf-ss-5",
        "datasetName": "semantic_search",
        "input": "revenue",
        "expected_output": {
            "semantic_search_input": {"object_types": ["metric"], "deep_search": False},
            "max_results": 0,
        },
    }
    with pytest.raises(ValueError, match="belongs in the item's input or metadata, not expectedOutput"):
        _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")


def test_a_parsed_semantic_search_item_passes_its_validator() -> None:
    raw = {
        "id": "lf-ss-7",
        "datasetName": "semantic_search",
        "input": {"question": "revenue", "semantic_search_input": {"object_types": ["metric"], "deep_search": False}},
        "expectedOutput": {"expected_objects": ["metric/net_sales"], "top_k": 5},
    }
    item = _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")
    SemanticSearchEvaluator.validate(item)
    assert item.expected_output == {"expected_objects": ["metric/net_sales"], "top_k": 5}


def test_langfuse_item_semantic_search_input_in_input_wins_over_metadata() -> None:
    raw = {
        "id": "lf-ss-5",
        "datasetName": "semantic_search",
        "input": {
            "question": "revenue",
            "semantic_search_input": {"object_types": ["visualization"], "deep_search": False},
        },
        "metadata": {"semantic_search_input": {"object_types": ["metric"], "deep_search": False}},
        "expectedOutput": {"max_results": 0},
    }
    item = _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")
    assert item.semantic_search_input is not None
    assert item.semantic_search_input.object_types == ["visualization"]


def test_langfuse_item_explicit_test_kind_beats_semantic_search_input() -> None:
    raw = {
        "id": "lf-ss-6",
        "datasetName": "semantic_search",
        "input": "revenue",
        "metadata": {
            "test_kind": "search_tool",
            "semantic_search_input": {"object_types": ["metric"], "deep_search": False},
        },
        "expectedOutput": {"max_results": 0},
    }
    item = _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")
    assert item.test_kind == "search_tool"


def test_a_semantic_search_item_declaring_its_kind_in_expected_output_passes_its_validator() -> None:
    raw = {
        "id": "lf-ss-8",
        "datasetName": "semantic_search",
        "input": "revenue",
        "metadata": {"semantic_search_input": {"object_types": ["metric"], "deep_search": False}},
        "expectedOutput": {"test_kind": "semantic_search", "expected_objects": ["metric/net_sales"]},
    }
    item = _item_from_raw(raw, dataset_name="semantic_search", test_kind="visualization")
    assert item.test_kind == "semantic_search"
    SemanticSearchEvaluator.validate(item)


def test_an_empty_object_is_kept_as_the_expectation() -> None:
    raw = {"id": "i1", "input": "Q?", "expectedOutput": {}, "expected_output": "other"}
    assert _item_from_raw(raw, dataset_name="ds", test_kind="agentic_document_skill").expected_output == {}


@pytest.mark.parametrize("stored", [None, "", []])
def test_an_expectation_that_states_nothing_falls_back_to_the_other_spelling(stored: object) -> None:
    raw = {"id": "i1", "input": "Q?", "expectedOutput": stored, "expected_output": "other"}
    assert _item_from_raw(raw, dataset_name="ds", test_kind="guardrail").expected_output == "other"


@pytest.mark.parametrize(
    ("raw_input", "question"),
    [
        ({"query": "From query?"}, "From query?"),
        ({"query": "From query?", "question": "From question?"}, "From question?"),
        ({"query": None, "question": "From question?"}, "From question?"),
    ],
)
def test_the_question_may_be_stored_as_query(raw_input: dict, question: str) -> None:
    raw = {"id": "i1", "input": {**raw_input, "user_context": {"view": {}}}, "expectedOutput": "x"}
    item = _item_from_raw(raw, dataset_name="ds", test_kind="guardrail")
    assert (item.question, item.user_context) == (question, {"view": {}})


_TURN_DEFS = [
    {"turn_id": "t1", "expected_skill": "metric", "expected_output_type": "metric"},
    {"turn_id": "t2", "forbidden_skills": ["alert"]},
    {"turn_id": "t3", "expected_skill": "alert"},
    {"turn_id": "t4", "expected_skill": "metric"},
]
_MESSAGES = ["Create it.", "Thanks.", "Alert me.", "Rename it."]
_TURNS = [{"message": message, **turn} for message, turn in zip(_MESSAGES, _TURN_DEFS, strict=True)]


def _conversation_item(expected_output: object, messages: object) -> DatasetItem:
    raw = {
        "id": "i1",
        "datasetName": "conversations",
        "input": messages,
        "metadata": {"user_context": {"view": {}}},
        "expectedOutput": expected_output,
    }
    return _item_from_raw(raw, dataset_name="other", test_kind="agentic_conversation")


@pytest.mark.parametrize(
    "expected_output",
    [
        _TURN_DEFS,
        {"id": "own", "dataset_name": "own", "turns": _TURNS},
        {"id": "own", "expected_skills": [], "turns": _TURNS},
        {"fixture": {"id": "own", "turns": _TURNS}},
        {"fixture": None, "turns": _TURNS},
    ],
)
def test_a_conversation_may_list_one_message_per_turn(expected_output: object) -> None:
    item = _conversation_item(expected_output, _MESSAGES)
    assert (item.id, item.question, item.user_context) == ("i1", "Create it.", {"view": {}})
    fixture = item.expected_output
    assert (fixture["id"], fixture["dataset_name"]) == ("i1", "conversations")
    assert (fixture["expected_skills"], fixture["turns"]) == (["metric", "alert"], _TURNS)
    validate_item(item)


def test_a_conversation_fixture_keeps_what_it_states() -> None:
    fixture = {"expected_skills": ["what_if"], "turns": _TURNS, "note": "kept"}
    expected = _conversation_item(fixture, _MESSAGES).expected_output
    assert (expected["expected_skills"], expected["note"]) == (["what_if"], "kept")


@pytest.mark.parametrize(
    ("expected_output", "reason"),
    [
        ([*_TURN_DEFS, _TURN_DEFS[0]], "4 message(s), but expected_output has 5 turn(s)"),
        (_TURN_DEFS[:2], "'i1': the input has 4 message(s), but expected_output has 2 turn(s)"),
        ({"turns": _TURNS[:1]}, "4 message(s), but expected_output has 1 turn(s)"),
        (
            {"turns": [*_TURNS[:3], {**_TURNS[3], "message": "Drop it."}]},
            "'i1': message 4 of the input is 'Rename it.'",
        ),
        ({"turns": _TURN_DEFS}, "message 1 of the input is 'Create it.', but its turn has None"),
        ([{**_TURN_DEFS[0], "message": "Drop it."}, *_TURN_DEFS[1:]], "message 1 of the input"),
        (
            {"expected_skills": ["metric"]},
            "'i1': the input lists messages, so expected_output must hold a list of turns",
        ),
        ({"fixture": "turns"}, "must hold a list of turns"),
        (["a", "b", "c", "d"], "must hold a list of turns"),
        ("The metric is created.", "must hold a list of turns"),
        (None, "must hold a list of turns"),
    ],
)
def test_a_conversation_whose_turns_do_not_match_its_messages_raises(expected_output: object, reason: str) -> None:
    with pytest.raises(ValueError, match=re.escape(reason)):
        _conversation_item(expected_output, _MESSAGES)


@pytest.mark.parametrize("messages", [[], ["Create it.", 2], [{"query": "Create it."}]])
def test_an_input_list_that_is_not_all_messages_raises(messages: object) -> None:
    with pytest.raises(ValueError, match="Unsupported Langfuse item input"):
        _conversation_item(_TURN_DEFS, messages)


def test_a_list_of_messages_needs_the_conversation_kind() -> None:
    raw = {"id": "i1", "input": _MESSAGES, "expectedOutput": _TURN_DEFS}
    with pytest.raises(ValueError, match="read as visualization; make that the item's test_kind, or pass --kind"):
        _item_from_raw(raw, dataset_name="ds", test_kind="visualization")
    with pytest.raises(ValueError, match="'i1': .* only agentic_conversation reads; make"):
        _item_from_raw(raw, dataset_name="ds", test_kind="")
    stated = {**raw, "metadata": {"test_kind": "agentic_conversation"}}
    assert _item_from_raw(stated, dataset_name="ds", test_kind="visualization").question == "Create it."


@pytest.mark.parametrize("context", [None, {"view": {}}])
def test_a_fixture_may_repeat_the_context_of_the_item(context: object) -> None:
    item = _conversation_item({"turns": _TURNS, "user_context": context}, _MESSAGES)
    validate_item(item)
    assert item.user_context == {"view": {}}


def test_a_fixture_with_another_context_than_the_item_is_refused() -> None:
    item = _conversation_item({"turns": _TURNS, "user_context": {"view": {"dashboard": {}}}}, _MESSAGES)
    with pytest.raises(ValueError, match="user_context is not read from the conversation fixture"):
        validate_item(item)


def test_a_skill_that_is_not_a_string_is_left_for_the_check_of_the_item() -> None:
    item = _conversation_item([{**_TURN_DEFS[0], "expected_skill": ["metric"]}, *_TURN_DEFS[1:]], _MESSAGES)
    with pytest.raises(ValueError, match="valid string"):
        validate_item(item)
