# JsonApiPublisherDocumentTemplateInAttributesContent

Content of the document template, validated on write. Missing page and section ids, and the `localIdentifier` of an attribute or date filter, are generated. An invalid value is a 400 whose `path` names the first invalid key, such as `content.pages[0].layout.type`. Maximum supported length is 250000 characters.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**format_locale** | **str** | Locale for formatting dates in variables, charts and tables. | [optional] 
**locale** | **str** | Locale of the text the product writes, such as &#x60;de-DE&#x60;. | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


