# (C) 2026 GoodData Corporation
from __future__ import annotations

import pytest
from gooddata_sdk import AbsoluteGranularityDateFilter, RelativeDateFilter
from gooddata_sdk.compute.visualization_to_sdk_converter import VisualizationToSdkConverter


@pytest.mark.parametrize(
    "granularity,bounds,expected_from,expected_to",
    [
        ("MONTH", {"from": "2026-01", "to": "2026-06"}, "2026-01", "2026-06"),
        ("QUARTER", {"from": "2026-1"}, "2026-1", None),
        ("YEAR", {"to": "2026"}, None, "2026"),
        ("WEEK", {"from": "2026-05", "to": None}, "2026-05", None),
    ],
)
def test_absolute_granularity_date_filter(granularity, bounds, expected_from, expected_to):
    result = VisualizationToSdkConverter.convert_filter(
        {"type": "date_filter", "using": "date", "granularity": granularity, **bounds}
    )

    assert isinstance(result, AbsoluteGranularityDateFilter)
    assert result.dataset.id == "date"
    assert result.granularity == granularity
    assert result.from_literal == expected_from
    assert result.to_literal == expected_to


def test_relative_date_filter_on_period_granularity_is_still_relative():
    result = VisualizationToSdkConverter.convert_filter(
        {"type": "date_filter", "using": "date", "granularity": "MONTH", "from": -3, "to": 0}
    )

    assert isinstance(result, RelativeDateFilter)
    assert result.from_shift == -3
    assert result.to_shift == 0
