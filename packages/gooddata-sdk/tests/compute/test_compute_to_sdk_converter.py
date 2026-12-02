# (C) 2024 GoodData Corporation
import json

import pytest
from gooddata_sdk import (
    AbsoluteDateFilter,
    AbsoluteGranularityDateFilter,
    ArithmeticMetric,
    Attribute,
    CompoundMetricValueFilter,
    ComputeToSdkConverter,
    InlineFilter,
    MatchAttributeFilter,
    MetricValueComparisonCondition,
    MetricValueFilter,
    MetricValueRangeCondition,
    NegativeAttributeFilter,
    ObjId,
    PopDateMetric,
    PopDatesetMetric,
    PositiveAttributeFilter,
    RankingFilter,
    RelativeDateFilter,
    SimpleMetric,
)


def test_attribute_conversion():
    attribute_dict = json.loads(
        """
        {
          "label": {
            "identifier": { "id": "attribute1", "type": "label" }
          },
          "localIdentifier": "a_attribute1",
          "showAllValues": true
        }
        """
    )

    result = ComputeToSdkConverter.convert_attribute(attribute_dict)

    assert isinstance(result, Attribute)
    assert result.local_id == "a_attribute1"
    assert result.label.id == "attribute1"
    assert result.show_all_values is True


def test_positive_attribute_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "positiveAttributeFilter": {
            "label": {
              "identifier": { "id": "attribute1", "type": "label" }
            },
            "in": {
              "values": [ "val1", "val2" ]
            }
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, PositiveAttributeFilter)
    assert result.label.id == "attribute1"
    assert result.values == ["val1", "val2"]


def test_negative_attribute_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "negativeAttributeFilter": {
            "label": {
              "identifier": { "id": "attribute1", "type": "label" }
            },
            "notIn": {
              "values": [ "val1", "val2" ]
            }
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, NegativeAttributeFilter)
    assert result.label.id == "attribute1"
    assert result.values == ["val1", "val2"]


def test_match_attribute_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "matchAttributeFilter": {
            "label": {
              "identifier": { "id": "attribute1", "type": "label" }
            },
            "matchType": "CONTAINS",
            "literal": "search term",
            "caseSensitive": false,
            "negate": false
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, MatchAttributeFilter)
    assert result.label.id == "attribute1"
    assert result.match_type == "CONTAINS"
    assert result.literal == "search term"
    assert result.case_sensitive is False
    assert result.negate is False


def test_match_attribute_filter_negated_case_sensitive():
    filter_dict = json.loads(
        """
        {
          "matchAttributeFilter": {
            "label": {
              "identifier": { "id": "product_name", "type": "label" }
            },
            "matchType": "STARTS_WITH",
            "literal": "Premium",
            "caseSensitive": true,
            "negate": true
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, MatchAttributeFilter)
    assert result.label.id == "product_name"
    assert result.match_type == "STARTS_WITH"
    assert result.literal == "Premium"
    assert result.case_sensitive is True
    assert result.negate is True


def test_relative_date_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "relativeDateFilter": {
            "dataset": {
              "identifier": { "id": "date", "type": "dataset" }
            },
            "granularity": "QUARTER",
            "from": -3,
            "to": 0
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, RelativeDateFilter)
    assert result.dataset.id == "date"
    assert result.granularity == "QUARTER"
    assert result.from_shift == -3
    assert result.to_shift == 0


def test_absolute_date_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "absoluteDateFilter": {
            "dataset": {
              "identifier": { "id": "date", "type": "dataset" }
            },
            "from": "2024-07-12 10:00",
            "to": "2024-08-12 20:59"
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, AbsoluteDateFilter)
    assert result.dataset.id == "date"
    assert result.from_date == "2024-07-12 10:00"
    assert result.to_date == "2024-08-12 20:59"


def test_absolute_granularity_date_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "absoluteGranularityDateFilter": {
            "dataset": {
              "identifier": { "id": "date", "type": "dataset" }
            },
            "granularity": "MONTH",
            "from": "2024-01",
            "to": "2024-06",
            "emptyValueHandling": "INCLUDE"
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, AbsoluteGranularityDateFilter)
    assert result.dataset.id == "date"
    assert result.granularity == "MONTH"
    assert result.from_literal == "2024-01"
    assert result.to_literal == "2024-06"
    assert result.empty_value_handling == "INCLUDE"


@pytest.mark.parametrize(
    "bounds,expected_from,expected_to",
    [
        ({"from": "2024-01"}, "2024-01", None),
        ({"to": "2024-06"}, None, "2024-06"),
        ({"from": "2024-01", "to": None}, "2024-01", None),
    ],
)
def test_absolute_granularity_date_filter_conversion_open_ended(bounds, expected_from, expected_to):
    filter_dict = {
        "absoluteGranularityDateFilter": {
            "dataset": {"identifier": {"id": "date", "type": "dataset"}},
            "granularity": "MONTH",
            **bounds,
        }
    }

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, AbsoluteGranularityDateFilter)
    assert result.from_literal == expected_from
    assert result.to_literal == expected_to


def test_absolute_granularity_date_filter_round_trips_through_api_model():
    filter_dict = {
        "absoluteGranularityDateFilter": {
            "dataset": {"identifier": {"id": "date", "type": "dataset"}},
            "granularity": "WEEK",
            "from": "2026-05",
        }
    }

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, AbsoluteGranularityDateFilter)
    assert result.as_api_model().to_dict(camel_case=True) == filter_dict


def test_comparison_measure_value_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "comparisonMeasureValueFilter": {
            "measure": { "localIdentifier": "measureLocalId" },
            "operator": "GREATER_THAN",
            "value": 100,
            "treatNullValuesAs": 0
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, MetricValueFilter)
    assert result.metric == "measureLocalId"
    assert result.operator == "GREATER_THAN"
    assert result.values == (100,)
    assert result.treat_nulls_as == 0


def test_range_measure_value_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "rangeMeasureValueFilter": {
            "measure": { "localIdentifier": "measureLocalId" },
            "operator": "BETWEEN",
            "from": 100,
            "to": 200,
            "treatNullValuesAs": 42
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, MetricValueFilter)
    assert result.metric == "measureLocalId"
    assert result.operator == "BETWEEN"
    assert result.values == (100, 200)
    assert result.treat_nulls_as == 42


def test_compound_measure_value_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "compoundMeasureValueFilter": {
            "measure": { "localIdentifier": "measureLocalId" },
            "conditions": [
              { "comparison": { "operator": "GREATER_THAN", "value": 100 } },
              { "range": { "operator": "BETWEEN", "from": 10, "to": 20 } }
            ],
            "treatNullValuesAs": 0,
            "applyOnResult": true
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, CompoundMetricValueFilter)
    assert result.metric == "measureLocalId"
    assert result.treat_nulls_as == 0
    assert len(result.conditions) == 2
    assert isinstance(result.conditions[0], MetricValueComparisonCondition)
    assert result.conditions[0].operator == "GREATER_THAN"
    assert result.conditions[0].value == 100
    assert isinstance(result.conditions[1], MetricValueRangeCondition)
    assert result.conditions[1].operator == "BETWEEN"
    assert result.conditions[1].from_value == 10
    assert result.conditions[1].to_value == 20


def test_comparison_measure_value_filter_with_dimensionality_conversion():
    filter_dict = json.loads(
        """
        {
          "comparisonMeasureValueFilter": {
            "measure": { "localIdentifier": "measureLocalId" },
            "operator": "GREATER_THAN",
            "value": 100,
            "dimensionality": [
                { "localIdentifier": "attributeLocalId" },
                { "identifier": { "id": "label.id", "type": "label" } }
            ]
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, MetricValueFilter)
    assert result.dimensionality is not None
    assert result.dimensionality[0] == "attributeLocalId"
    assert result.dimensionality[1] == ObjId(type="label", id="label.id")


def test_range_measure_value_filter_with_dimensionality_conversion():
    filter_dict = json.loads(
        """
        {
          "rangeMeasureValueFilter": {
            "measure": { "localIdentifier": "measureLocalId" },
            "operator": "BETWEEN",
            "from": 100,
            "to": 200,
            "dimensionality": [
                { "localIdentifier": "attributeLocalId" }
            ]
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, MetricValueFilter)
    assert result.dimensionality == ["attributeLocalId"]


def test_compound_measure_value_filter_with_dimensionality_conversion():
    filter_dict = json.loads(
        """
        {
          "compoundMeasureValueFilter": {
            "measure": { "localIdentifier": "measureLocalId" },
            "conditions": [
              { "comparison": { "operator": "GREATER_THAN", "value": 100 } }
            ],
            "dimensionality": [
                { "localIdentifier": "attributeLocalId" }
            ]
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, CompoundMetricValueFilter)
    assert result.dimensionality == ["attributeLocalId"]


def test_ranking_filter_conversion():
    filter_dict = json.loads(
        """
        {
          "rankingFilter": {
            "measures": [{
                "localIdentifier": "measure1.localId"
            }],
            "operator": "TOP",
            "value": 5
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, RankingFilter)
    assert result.metrics[0] == "measure1.localId"
    assert result.operator == "TOP"
    assert result.value == 5


def test_ranking_filter_with_dimensionality_conversion():
    filter_dict = json.loads(
        """
        {
          "rankingFilter": {
            "measures": [{
                "localIdentifier": "measure1.localId"
            }],
           "dimensionality": [{
                "localIdentifier": "attribute1.localId"
            }],
            "operator": "TOP",
            "value": 5
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)

    assert isinstance(result, RankingFilter)
    assert result.metrics[0] == "measure1.localId"
    assert result.dimensionality[0] == "attribute1.localId"
    assert result.operator == "TOP"
    assert result.value == 5


def test_inline_filter():
    filter_dict = json.loads(
        """
        {
            "inline": {
                "filter": "{label/process_date.month} = \\"2025-02\\""
            }
        }
        """
    )

    result = ComputeToSdkConverter.convert_filter(filter_dict)
    assert isinstance(result, InlineFilter)
    assert result.maql == '{label/process_date.month} = "2025-02"'


def test_simple_metric_conversion():
    metric_dict = json.loads(
        """
        {
          "localIdentifier": "m_fact1_max",
          "definition": {
            "measure": {
              "item": {
                "identifier": { "id": "fact1", "type": "fact" }
              },
              "filters": [
                {
                  "positiveAttributeFilter": {
                    "label": {
                      "identifier": { "id": "attribute1", "type": "label" }
                    },
                    "in": {
                      "values": [ "value2", "value1" ]
                    }
                  }
                }
              ],
              "aggregation": "MAX"
            }
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_metric(metric_dict)

    assert isinstance(result, SimpleMetric)
    assert result.local_id == "m_fact1_max"
    assert result.item.id == "fact1"
    assert result.aggregation == "MAX"
    assert isinstance(result.filters[0], PositiveAttributeFilter)


def test_arithmetic_metric_conversion():
    metric_dict = json.loads(
        """
        {
          "localIdentifier": "m_arithmetic",
          "definition": {
            "arithmeticMeasure": {
              "measureIdentifiers": [
                { "localIdentifier": "m_fact1_max" },
                { "localIdentifier": "m_fact2_runsum" }
              ],
              "operator": "MULTIPLICATION"
            }
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_metric(metric_dict)

    assert isinstance(result, ArithmeticMetric)
    assert result.local_id == "m_arithmetic"
    assert result.operator == "MULTIPLICATION"
    assert result.operand_local_ids == ["m_fact1_max", "m_fact2_runsum"]


def test_over_period_metric_conversion():
    metric_dict = json.loads(
        """
        {
          "localIdentifier": "m_over_period",
          "definition": {
            "overPeriodMeasure": {
              "measureIdentifier": {
                "localIdentifier": "m_price_sum"
              },
              "dateAttributes": [
                {
                  "attribute": {
                    "identifier": { "id": "date.year", "type": "attribute" }
                  },
                  "periodsAgo": 1
                }
              ]
            }
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_metric(metric_dict)

    assert isinstance(result, PopDateMetric)
    assert result.local_id == "m_over_period"
    assert result.metric_local_id == "m_price_sum"
    assert result.date_attributes[0].attribute.id == "date.year"


def test_previous_period_metric_conversion():
    metric_dict = json.loads(
        """
        {
          "localIdentifier": "m_previous_period",
          "definition": {
            "previousPeriodMeasure": {
              "measureIdentifier": {
                "localIdentifier": "m_price_sum"
              },
              "dateDatasets": [
                {
                  "dataset": {
                    "identifier": { "id": "date", "type": "dataset" }
                  },
                  "periodsAgo": 1
                }
              ]
            }
          }
        }
        """
    )

    result = ComputeToSdkConverter.convert_metric(metric_dict)

    assert isinstance(result, PopDatesetMetric)
    assert result.local_id == "m_previous_period"
    assert result.metric_local_id == "m_price_sum"
    assert result.date_datasets[0].dataset.id == "date"
