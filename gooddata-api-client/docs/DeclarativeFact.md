# DeclarativeFact

A dataset fact.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**id** | **str** | Fact ID. | 
**title** | **str** | Fact title. | 
**description** | **str** | Fact description. | [optional] 
**is_hidden** | **bool** | If true, this fact is hidden from AI search results. | [optional] 
**is_nullable** | **bool** | Flag indicating whether the associated source column allows null values. | [optional] 
**null_value** | **str** | Value used in coalesce during joins instead of null. | [optional] 
**permissions** | [**[DeclarativeFactPermissionsInner], none_type**](DeclarativeFactPermissionsInner.md) | A list of permissions. A PUT without this property keeps the existing permissions. An empty list removes all of them. | [optional] 
**source_column** | **str** | A name of the source column in the table. | [optional] 
**source_column_data_type** | **str** | A type of the source column | [optional] 
**tags** | **[str]** | A list of tags. | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


