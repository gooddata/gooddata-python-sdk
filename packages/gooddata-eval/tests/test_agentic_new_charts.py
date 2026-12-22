# (C) 2026 GoodData Corporation
"""The filters of the charts a response created (``new_chart_filters``), read from their AAC bodies."""

import pytest
from gooddata_eval.core.agentic._new_charts import (
    authored_charts,
    chart_filter_labels,
    new_chart_filter_misses,
    validate_new_chart_filters,
)

# Trimmed from a GoodData.AI run of "a chart of Net Sales by month for the Nike product category"
# on ecommerce_demo: Nike is a brand, filtered as a product category.
NIKE_AS_CATEGORY = {
    "id": "net_sales_trend_nike",
    "type": "line_chart",
    "title": "Net Sales Trend - Nike",
    "query": {
        "fields": {"m_net_sales": {"using": "metric/net_sales"}, "d_month": {"using": "label/date.month"}},
        "filter_by": {
            "product_category_filter": {
                "type": "attribute_filter",
                "using": "label/product_category",
                "state": {"include": ["Nike"]},
            }
        },
    },
    "metrics": ["m_net_sales"],
    "view_by": ["d_month"],
}
# The same chart as OpenAI wrote it: on the brand, beside a date filter.
NIKE_AS_BRAND = {
    **NIKE_AS_CATEGORY,
    "id": "nike_net_sales_by_month",
    "query": {
        "fields": NIKE_AS_CATEGORY["query"]["fields"],
        "filter_by": {
            "year_2024": {"type": "date_filter", "using": "dataset/date", "from": "2024-01-01", "to": "2024-12-31"},
            "brand_filter": {
                "type": "attribute_filter",
                "using": "label/product_brand",
                "state": {"include": ["Nike"]},
            },
        },
    },
}
UNFILTERED = {**NIKE_AS_CATEGORY, "id": "net_sales_by_month", "query": {"fields": NIKE_AS_CATEGORY["query"]["fields"]}}
SPEC = {"must_use": ["label/product_brand"], "must_not_use": ["label/product_category"]}


def test_a_chart_filters_on_the_labels_its_attribute_filters_name() -> None:
    assert chart_filter_labels(NIKE_AS_BRAND) == {"product_brand"}
    assert chart_filter_labels(NIKE_AS_CATEGORY) == {"product_category"}


def test_an_attribute_uri_names_the_same_filter_as_its_label() -> None:
    body = {
        "query": {
            "filter_by": {
                "f": {"type": "attribute_filter", "using": "attribute/product_brand", "state": {"include": ["Nike"]}}
            }
        }
    }
    assert chart_filter_labels(body) == {"product_brand"}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"query": None},
        {"query": {"filter_by": None}},
        {"query": {"filter_by": "label/product_brand"}},
        {"query": {"filter_by": {"f": ["label/product_brand"]}}},
        {"query": {"filter_by": {"f": {"using": 7}}}},
        {"query": {"filter_by": {"top": {"type": "ranking_filter", "using": "m_net_sales", "top": 5}}}},
    ],
    ids=["no-query", "null-query", "null-filters", "string-filters", "list-entry", "non-string-using", "ranking"],
)
def test_a_body_without_a_readable_attribute_filter_filters_on_nothing(body: dict) -> None:
    assert chart_filter_labels(body) == set()


def test_a_filter_list_is_read_like_an_object() -> None:
    body = {
        "query": {
            "filter_by": [{"type": "attribute_filter", "using": "label/product_brand", "state": {"include": ["Nike"]}}]
        }
    }
    assert chart_filter_labels(body) == {"product_brand"}


def test_authored_charts_are_read_by_id_and_skip_unusable_entries() -> None:
    references = {"new_visualizations": [NIKE_AS_BRAND, {"id": ""}, {"title": "no id"}, "x", None]}
    assert authored_charts(references) == {"nike_net_sales_by_month": NIKE_AS_BRAND}
    assert authored_charts(None) == {}
    assert authored_charts({"new_visualizations": None}) == {}


def test_a_chart_on_the_required_label_passes() -> None:
    assert new_chart_filter_misses(SPEC, {"nike_net_sales_by_month": NIKE_AS_BRAND}) == []


def test_a_chart_on_a_forbidden_label_fails() -> None:
    assert new_chart_filter_misses(SPEC, {"net_sales_trend_nike": NIKE_AS_CATEGORY}) == [
        "chart 'net_sales_trend_nike' filters on ['product_category'], which the item forbids",
        "chart 'net_sales_trend_nike' filters on ['product_category'], expected one of ['product_brand']",
    ]


def test_must_not_use_alone_lets_an_unfiltered_chart_pass() -> None:
    spec = {"must_not_use": ["label/product_category"]}
    assert new_chart_filter_misses(spec, {"net_sales_by_month": UNFILTERED}) == []


def test_every_chart_must_use_a_required_label() -> None:
    charts = {"nike_net_sales_by_month": NIKE_AS_BRAND, "net_sales_by_month": UNFILTERED}
    assert new_chart_filter_misses({"must_use": ["attribute/product_brand"]}, charts) == [
        "chart 'net_sales_by_month' filters on [], expected one of ['product_brand']"
    ]


def test_no_created_chart_fails_rather_than_passing_on_nothing() -> None:
    assert new_chart_filter_misses(SPEC, {}) == [
        "the draft places no chart the response created, so its filters cannot be checked"
    ]


@pytest.mark.parametrize(
    "spec",
    [
        None,
        [],
        {},
        {"must_use": []},
        {"must_use": "label/product_brand"},
        {"must_use": ["product_brand"]},
        {"must_use": ["dataset/date"]},
        {"must_use": ["label/"]},
        {"must_use": [None]},
        {"Must_Use": ["label/product_brand"]},
        {"must_use": ["label/product_brand"], "must_not_use": ["attribute/product_brand"]},
        {"must_not_use": ["label/product_category "]},
        {"must_not_use": [" label/product_category"]},
        {"must_not_use": ["label/product category"]},
    ],
    ids=[
        "null",
        "list",
        "empty",
        "no-label",
        "string",
        "bare-id",
        "dataset",
        "empty-id",
        "null-entry",
        "misspelt-key",
        "required-and-forbidden",
        "trailing-space",
        "leading-space",
        "inner-space",
    ],
)
def test_a_malformed_spec_is_rejected(spec: object) -> None:
    with pytest.raises(ValueError, match="new_chart_filters"):
        validate_new_chart_filters(spec)


def test_a_well_formed_spec_is_accepted() -> None:
    validate_new_chart_filters(SPEC)
    validate_new_chart_filters({"must_not_use": ["attribute/product_category"]})


def test_a_filter_on_one_measure_counts() -> None:
    body = {
        "query": {
            "fields": {
                "m_net_sales": {
                    "using": "metric/net_sales",
                    "filter_by": {
                        "f": {
                            "type": "attribute_filter",
                            "using": "label/product_category",
                            "state": {"include": ["Nike"]},
                        }
                    },
                },
                "d_month": {"using": "label/date.month"},
            }
        }
    }
    assert chart_filter_labels(body) == {"product_category"}
    assert new_chart_filter_misses({"must_not_use": ["label/product_category"]}, {"c": body}) == [
        "chart 'c' filters on ['product_category'], which the item forbids"
    ]


def test_a_filter_nested_in_a_date_filter_counts_in_one_date_spelling() -> None:
    body = {
        "query": {
            "filter_by": {
                "d": {
                    "type": "date_filter",
                    "using": "dataset/date",
                    "with": {
                        "y": {
                            "type": "attribute_filter",
                            "using": "attribute/date.year",
                            "state": {"include": ["2023"]},
                        }
                    },
                }
            }
        }
    }
    assert chart_filter_labels(body) == {"date.year"}
    assert new_chart_filter_misses({"must_use": ["label/date.year"]}, {"c": body}) == []


@pytest.mark.parametrize(
    "entry",
    [
        {"type": "attribute_filter", "using": "label/product_brand"},
        {"type": "attribute_filter", "using": "label/product_brand", "state": {}},
        {"type": "attribute_filter", "using": "label/product_brand", "state": {"include": []}},
        {"type": "text_filter", "using": "label/product_brand", "values": []},
    ],
    ids=["no-state", "empty-state", "include-none", "text-no-value"],
)
def test_a_filter_that_keeps_every_value_filters_on_nothing(entry: dict) -> None:
    body = {"query": {"filter_by": {"f": entry}}}
    assert chart_filter_labels(body) == set()
    assert new_chart_filter_misses({"must_use": ["label/product_brand"]}, {"c": body}) == [
        "chart 'c' filters on [], expected one of ['product_brand']"
    ]


def test_an_exclusion_and_a_text_value_select_values() -> None:
    exclude = {"type": "attribute_filter", "using": "label/product_category", "state": {"exclude": ["Shoes"]}}
    text = {"type": "text_filter", "using": "label/product_brand", "values": ["Nike"]}
    assert chart_filter_labels({"query": {"filter_by": {"a": exclude, "b": text}}}) == {
        "product_category",
        "product_brand",
    }


def test_a_filter_naming_a_field_alias_reads_the_fields_label() -> None:
    body = {
        "query": {
            "fields": {"d1": {"using": "label/product_category"}, "m0": {"using": "metric/net_sales"}},
            "filter_by": {"f": {"type": "attribute_filter", "using": "d1", "state": {"include": ["Nike"]}}},
        }
    }
    assert chart_filter_labels(body) == {"product_category"}
    assert new_chart_filter_misses({"must_not_use": ["label/product_category"]}, {"c": body}) == [
        "chart 'c' filters on ['product_category'], which the item forbids"
    ]
