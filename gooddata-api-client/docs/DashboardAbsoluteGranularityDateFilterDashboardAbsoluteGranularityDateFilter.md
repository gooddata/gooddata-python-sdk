# DashboardAbsoluteGranularityDateFilterDashboardAbsoluteGranularityDateFilter


## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**granularity** | **str** |  | 
**data_set** | [**IdentifierRef**](IdentifierRef.md) |  | [optional] 
**empty_value_handling** | **str** |  | [optional] 
**_from** | **str** | Start of the range, inclusive: a period literal in the format of &#39;granularity&#39;. GDC.time.week: YYYY-WW, an ISO 8601 week 01-53, e.g. &#39;2026-05&#39;. GDC.time.month: YYYY-MM, e.g. &#39;2026-03&#39;. GDC.time.quarter: YYYY-Q, quarter 1-4, e.g. &#39;2026-1&#39;. GDC.time.year: YYYY, e.g. &#39;2026&#39;. Without &#39;from&#39;, the range has no start. At least one of &#39;from&#39; and &#39;to&#39; is required. | [optional] 
**local_identifier** | **str** |  | [optional] 
**to** | **str** | End of the range, inclusive: a period literal in the format of &#39;from&#39;. It must not be before &#39;from&#39;. Without &#39;to&#39;, the range has no end. | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


