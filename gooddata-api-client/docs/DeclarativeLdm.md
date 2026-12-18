# DeclarativeLdm

A logical data model (LDM) representation.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**attribute_extensions** | [**[DeclarativeAttributeExtension]**](DeclarativeAttributeExtension.md) | The permissions assigned to attributes defined in a parent workspace. | [optional] 
**calendars** | [**{str: (DeclarativeCalendar,)}**](DeclarativeCalendar.md) | Custom fiscal calendars keyed by calendar ID. Can be defined only in the root workspace. | [optional] 
**dataset_extensions** | [**[DeclarativeDatasetExtension]**](DeclarativeDatasetExtension.md) | An array containing extensions for datasets defined in parent workspaces. | [optional] 
**datasets** | [**[DeclarativeDataset]**](DeclarativeDataset.md) | An array containing datasets. | [optional] 
**date_instances** | [**[DeclarativeDateDataset]**](DeclarativeDateDataset.md) | An array containing date-related datasets. | [optional] 
**fact_extensions** | [**[DeclarativeFactExtension]**](DeclarativeFactExtension.md) | The permissions assigned to facts defined in a parent workspace. | [optional] 
**label_extensions** | [**[DeclarativeLabelExtension]**](DeclarativeLabelExtension.md) | The permissions assigned to labels defined in a parent workspace. | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


