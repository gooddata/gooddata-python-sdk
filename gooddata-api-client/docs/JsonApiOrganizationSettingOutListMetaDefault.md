# JsonApiOrganizationSettingOutListMetaDefault

The default of the filtered setting type: the value it takes where the organization sets none. Returned for `metaInclude=default` or `metaInclude=all`. Returned only when the whole filter is exactly `type==X`. X is a type that can be set at organization level. The API omits `default` for any other filter and returns no error.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**content** | **{str: (bool, date, datetime, dict, float, int, list, str, none_type)}** | Free-form JSON content of the setting. | 
**source** | **str** | ENVIRONMENT for a deployment-wide value, DEFAULT for the built-in one. | 
**type** | **str** |  | 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


