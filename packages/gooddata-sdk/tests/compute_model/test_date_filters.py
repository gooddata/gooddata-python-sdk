# (C) 2021 GoodData Corporation
from __future__ import annotations

import json
import os
from importlib.util import find_spec
from typing import Any, cast

import pytest
from gooddata_sdk import AbsoluteDateFilter, AbsoluteGranularityDateFilter, AllTimeDateFilter, ObjId, RelativeDateFilter

_current_dir = os.path.dirname(os.path.abspath(__file__))


def _scenario_to_snapshot_name(scenario: str):
    return f"{scenario.replace(' ', '_')}.snapshot.json"


description_labels = {
    "dataset.id": "DataSet ID",
}

test_filters = [
    [
        "absolute date filter",
        AbsoluteDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            from_date="2021-07-01 18:23",
            to_date="2021-07-16 18:23",
        ),
        {
            "default": "DataSet ID: 7/1/2021 - 7/16/2021",
            "cs-CZ": "DataSet ID: 1. 7. 2021 - 16. 7. 2021",
        },
    ],
    [
        "absolute date filter with empty value handling",
        AbsoluteDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            from_date="2021-07-01 18:23",
            to_date="2021-07-16 18:23",
            empty_value_handling="ONLY",
        ),
        {
            "default": "DataSet ID: 7/1/2021 - 7/16/2021",
        },
    ],
    [
        "relative date filter",
        RelativeDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="DAY",
            from_shift=-10,
            to_shift=-1,
        ),
        {
            "default": "DataSet ID: From 10 days to 1 day ago",
        },
    ],
    [
        "relative date filter with empty value handling",
        RelativeDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="DAY",
            from_shift=-10,
            to_shift=-1,
            empty_value_handling="ONLY",
        ),
        {
            "default": "DataSet ID: From 10 days to 1 day ago",
        },
    ],
    [
        "absolute granularity date filter",
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="MONTH",
            from_literal="2024-01",
            to_literal="2024-06",
        ),
        {
            "default": "DataSet ID: 2024-01 - 2024-06",
        },
    ],
    [
        "absolute granularity date filter with empty value handling",
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="WEEK",
            from_literal="2026-05",
            to_literal="2026-10",
            empty_value_handling="INCLUDE",
        ),
        {
            "default": "DataSet ID: 2026-05 - 2026-10",
        },
    ],
    [
        "absolute granularity date filter open ended from",
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="YEAR",
            from_literal="2022",
        ),
        {
            "default": "DataSet ID: from 2022",
        },
    ],
    [
        "absolute granularity date filter open ended to",
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="QUARTER",
            to_literal="2026-3",
        ),
        {
            "default": "DataSet ID: until 2026-3",
        },
    ],
    [
        "all time date filter",
        AllTimeDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            empty_value_handling="EXCLUDE",
        ),
        {
            "default": "DataSet ID: All time",
        },
    ],
]


@pytest.mark.parametrize("scenario,filter", [sublist[:2] for sublist in test_filters])
def test_date_filters_to_api_model(scenario, filter, snapshot):
    # it is essential to define snapshot dir using absolute path, otherwise snapshots cannot be found when
    # running in tox
    snapshot.snapshot_dir = os.path.join(_current_dir, "date_filters")

    snapshot.assert_match(
        json.dumps(filter.as_api_model().to_dict(), indent=4, sort_keys=True),
        _scenario_to_snapshot_name(scenario),
    )


@pytest.mark.parametrize("scenario,filter,descriptions", test_filters)
def test_date_filters_description(scenario, filter, descriptions):
    for locale, description in descriptions.items():
        if locale == "default":
            assert filter.description(description_labels) == description
        else:
            if find_spec("icu"):
                assert filter.description(description_labels, format_locale=locale) == description
            else:
                pytest.skip("ICU library not found")


def test_all_time_date_filter_is_noop_by_default():
    f = AllTimeDateFilter(dataset=ObjId(type="dataset", id="dataset.id"))
    assert f.is_noop()


@pytest.mark.parametrize(
    "granularity",
    [
        "YEAR",
        "QUARTER",
        "MONTH",
        "WEEK",
        "DAY",
        "HOUR",
        "MINUTE",
        "SECOND",
        "QUARTER_OF_YEAR",
        "MONTH_OF_YEAR",
        "WEEK_OF_YEAR",
        "DAY_OF_YEAR",
        "DAY_OF_MONTH",
        "DAY_OF_WEEK",
        "HOUR_OF_DAY",
        "MINUTE_OF_HOUR",
        "MINUTE_OF_DAY",
        "SECOND_OF_DAY",
        "SECOND_OF_MINUTE",
        "FISCAL_MONTH",
        "FISCAL_QUARTER",
        "FISCAL_YEAR",
    ],
)
def test_relative_date_filter_accepts_all_supported_granularities(granularity):
    f = RelativeDateFilter(
        dataset=ObjId(type="dataset", id="dataset.id"),
        granularity=granularity,
        from_shift=-30,
        to_shift=-1,
    )
    assert f.granularity == granularity


def test_absolute_granularity_date_filter_rejects_unknown_granularity():
    with pytest.raises(ValueError, match="granularity"):
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="DECADE",
            from_literal="2020",
        )


@pytest.mark.parametrize("granularity", ["FISCAL_QUARTER", "FISCAL_YEAR", "FISCAL_MONTH_OF_FISCAL_YEAR"])
def test_absolute_granularity_date_filter_rejects_fiscal_granularity(granularity):
    # in the API enum, but the backend has no literal format for them
    with pytest.raises(ValueError, match="granularity"):
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity=granularity,
            from_literal="1",
        )


@pytest.mark.parametrize(
    "granularity,literal",
    [
        ("YEAR", "2026"),
        ("DAY", "2026-05-14"),
        ("HOUR", "2026-05-14 13"),
        ("SECOND", "2026-05-14 13:30:45"),
        ("DAY_OF_WEEK", "3"),
        ("QUARTER_OF_YEAR", "2"),
    ],
)
def test_absolute_granularity_date_filter_accepts_backend_granularities(granularity, literal):
    f = AbsoluteGranularityDateFilter(
        dataset=ObjId(type="dataset", id="dataset.id"), granularity=granularity, from_literal=literal
    )
    assert f.as_api_model().to_dict()["absolute_granularity_date_filter"]["granularity"] == granularity


def test_absolute_granularity_date_filter_rejects_unknown_empty_value_handling():
    with pytest.raises(ValueError, match="empty value handling"):
        AbsoluteGranularityDateFilter(
            dataset=ObjId(type="dataset", id="dataset.id"),
            granularity="YEAR",
            from_literal="2020",
            empty_value_handling=cast("Any", "SKIP"),
        )


def test_absolute_granularity_date_filter_is_not_noop():
    f = AbsoluteGranularityDateFilter(
        dataset=ObjId(type="dataset", id="dataset.id"), granularity="YEAR", from_literal="2026"
    )
    assert not f.is_noop()


def test_absolute_granularity_date_filter_requires_a_bound():
    with pytest.raises(ValueError, match="at least one"):
        AbsoluteGranularityDateFilter(dataset=ObjId(type="dataset", id="dataset.id"), granularity="YEAR")


def test_absolute_granularity_date_filter_equality():
    dataset = ObjId(type="dataset", id="dataset.id")
    a = AbsoluteGranularityDateFilter(dataset, "MONTH", "2024-01", "2024-06")
    assert a == AbsoluteGranularityDateFilter(dataset, "MONTH", "2024-01", "2024-06")
    assert a != AbsoluteGranularityDateFilter(dataset, "MONTH", "2024-01", "2024-07")
    assert a != AbsoluteGranularityDateFilter(dataset, "QUARTER", "2024-01", "2024-06")
