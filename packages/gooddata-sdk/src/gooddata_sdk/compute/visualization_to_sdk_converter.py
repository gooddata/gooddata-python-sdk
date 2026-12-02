# (C) 2025 GoodData Corporation
from typing import Any

from gooddata_sdk.compute.model.attribute import Attribute
from gooddata_sdk.compute.model.base import ObjId
from gooddata_sdk.compute.model.filter import (
    AbsoluteDateFilter,
    AbsoluteGranularityDateFilter,
    AllTimeDateFilter,
    BoundedFilter,
    Filter,
    MatchAttributeFilter,
    NegativeAttributeFilter,
    PositiveAttributeFilter,
    RelativeDateFilter,
)
from gooddata_sdk.compute.model.metric import Metric, SimpleMetric

# Granularities of a whole-period absolute filter. The chat sends the bounds of such a filter as period literals
# (e.g. "2026-03"), whereas a relative filter on the same granularity has whole-number shifts.
_PERIOD_GRANULARITIES = ("WEEK", "MONTH", "QUARTER", "YEAR")


class VisualizationToSdkConverter:
    """
    Provides functions to convert visualization objects (dicts) to the SDK Compute model.
    The input should be a visualization object as returned by `ai_chat`.
    """

    @staticmethod
    def convert_attribute(attr_dict: dict[str, Any]) -> Attribute:
        """
        Converts a visualization attribute dict to an SDK Attribute.
        Expects keys:
            - id: str - The identifier of the attribute
            - title: str - The display title/label for the attribute
        Returns:
            Attribute: An SDK Attribute object with local_id and label set
        """
        local_id = attr_dict["id"]
        label = attr_dict["id"]
        return Attribute(local_id=local_id, label=label)

    @staticmethod
    def convert_filter(filter_dict: dict[str, Any]) -> Filter:
        """
        Converts a visualization filter dict to an SDK Filter.
        Expects keys:
            - using: str - The identifier of the attribute/dataset to filter on
            - include: list[str] (optional) - Values to include in positive filter
            - exclude: list[str] (optional) - Values to exclude in negative filter
            - literal: str (optional) - Literal value for match attribute filter
            - matchType: str (optional) - Match type (STARTS_WITH, ENDS_WITH, CONTAINS)
            - negate: bool (optional) - Whether to negate the match
            - caseSensitive: bool (optional) - Whether match is case-sensitive
            - from: str (optional) - Start date/shift for date filters
            - to: str (optional) - End date/shift for date filters
            - granularity: str (optional) - Time granularity for relative and absolute granularity date filters
        Returns:
            Filter: One of:
                - PositiveAttributeFilter: When include values specified
                - NegativeAttributeFilter: When exclude values specified
                - MatchAttributeFilter: When literal and matchType specified
                - AbsoluteGranularityDateFilter: When a week/month/quarter/year granularity has text from/to literals
                - RelativeDateFilter: When granularity and from/to shifts specified
                - AbsoluteDateFilter: When from/to dates specified
                - AllTimeDateFilter: When no date range specified
        """
        using = filter_dict["using"]
        include = filter_dict.get("include")
        exclude = filter_dict.get("exclude")
        _from = filter_dict.get("from")
        _to = filter_dict.get("to")
        granularity = filter_dict.get("granularity")

        literal = filter_dict.get("literal")
        match_type = filter_dict.get("matchType")

        if include is not None:
            return PositiveAttributeFilter(label=ObjId(using, "label"), values=include)
        elif exclude is not None:
            return NegativeAttributeFilter(label=ObjId(using, "label"), values=exclude)
        elif literal is not None and match_type is not None:
            return MatchAttributeFilter(
                label=ObjId(using, "label"),
                match_type=match_type,
                literal=literal,
                negate=filter_dict.get("negate", False),
                case_sensitive=filter_dict.get("caseSensitive", False),
            )
        elif granularity in _PERIOD_GRANULARITIES and (isinstance(_from, str) or isinstance(_to, str)):
            return AbsoluteGranularityDateFilter(
                dataset=ObjId(using, "dataset"),
                granularity=granularity,
                from_literal=_from,
                to_literal=_to,
            )
        elif granularity is not None and _from is not None and _to is not None:
            bounded_filter = None
            if "boundedFilter" in filter_dict:
                bf = filter_dict["boundedFilter"]
                bounded_filter = BoundedFilter(
                    granularity=bf["granularity"],
                    from_shift=bf.get("from"),
                    to_shift=bf.get("to"),
                )
            return RelativeDateFilter(
                dataset=ObjId(using, "dataset"),
                granularity=granularity,
                from_shift=_from,
                to_shift=_to,
                bounded_filter=bounded_filter,
            )
        elif _from is not None and _to is not None:
            return AbsoluteDateFilter(dataset=ObjId(using, "dataset"), from_date=_from, to_date=_to)
        else:
            return AllTimeDateFilter(dataset=ObjId(using, "dataset"))

    @staticmethod
    def convert_metric(metric_dict: dict[str, Any]) -> Metric:
        """
        Converts a visualization metric dict to an SDK Metric.
        Expects keys:
            - id: str - The identifier of the metric/fact/attribute
            - type: str - The type of object ("metric", "fact", or "attribute")
            - aggFunction: str (optional) - Aggregation function for facts/attributes
        Returns:
            Metric: One of:
                - SimpleMetric with no aggregation for metrics
                - SimpleMetric with aggregation for facts
                - SimpleMetric with "count" aggregation for attributes
        """
        local_id = metric_dict["id"]
        item = ObjId(metric_dict["id"], metric_dict["type"])

        if metric_dict["type"] in ["metric", "fact"]:
            aggregation = metric_dict.get("aggFunction")
            return SimpleMetric(local_id=local_id, item=item, aggregation=aggregation)

        elif metric_dict["type"] == "attribute":
            aggregation = "count"
            return SimpleMetric(local_id=local_id, item=item, aggregation=aggregation)

        else:
            raise ValueError(f"Unsupported metric type: {metric_dict['type']}")
