# (C) 2021 GoodData Corporation
from __future__ import annotations

import json
import os

import pytest
from gooddata_sdk import Visualization
from gooddata_sdk.compute.model.execution import compute_model_to_api_model

from tests.visualization.fixtures import load_vis_obj

_current_dir = os.path.dirname(os.path.abspath(__file__))
_resources_dir = os.path.join(_current_dir, "resources")


def _visualization_filename_to_snapshot_name(absolute_path):
    return os.path.basename(absolute_path).replace(".json", ".snapshot.json")


@pytest.mark.parametrize("filename", [os.path.join(_resources_dir, d) for d in os.listdir(_resources_dir)])
def test_attribute_filters_to_api_model(filename, snapshot):
    vis_obj = load_vis_obj(filename)
    visualization = Visualization(vis_obj)

    # it is essential to define snapshot dir using absolute path, otherwise snapshots cannot be found when
    # running in tox
    snapshot.snapshot_dir = os.path.join(_current_dir, "snapshots")

    attributes = [a.as_computable() for a in visualization.attributes]
    metrics = [m.as_computable() for m in visualization.metrics]
    filters = [f.as_computable() for f in visualization.filters]

    afm = compute_model_to_api_model(attributes, metrics, filters)

    snapshot.assert_match(
        json.dumps(afm.to_dict(), indent=4, sort_keys=True),
        _visualization_filename_to_snapshot_name(filename),
    )


def test_fiscal_absolute_granularity_filter_is_rejected():
    # the backend has no literal format for fiscal granularities, so the filter is rejected at construction,
    # which also makes get_filters_description() fail for such a saved visualization
    vis_obj = load_vis_obj(os.path.join(_resources_dir, "with_absolute_granularity_date_filters.json"))
    for f in vis_obj["attributes"]["content"]["filters"]:
        if "absoluteGranularityDateFilter" in f:
            f["absoluteGranularityDateFilter"]["granularity"] = "GDC.time.fiscal_month"
    with pytest.raises(ValueError, match="FISCAL_MONTH"):
        [f.as_computable() for f in Visualization(vis_obj).filters]
