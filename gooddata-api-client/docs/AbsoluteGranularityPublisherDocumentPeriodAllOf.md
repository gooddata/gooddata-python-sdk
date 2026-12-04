# AbsoluteGranularityPublisherDocumentPeriodAllOf


## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**_from** | **str** | First period, inclusive, in the format of &#x60;granularity&#x60;: an ISO 8601 week YYYY-WW (&#x60;2026-05&#x60;), a month YYYY-MM (&#x60;2026-03&#x60;), a quarter YYYY-Q (&#x60;2026-1&#x60;) or a year YYYY (&#x60;2026&#x60;). | [optional] 
**granularity** | **str** | Date granularity of the period. | [optional] 
**to** | **str** | Last period, inclusive, in the format of &#x60;from&#x60;; not before &#x60;from&#x60;. | [optional] 
**type** | **str** | Type of the period. | [optional]  if omitted the server will use the default value of "absoluteGranularity"
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


