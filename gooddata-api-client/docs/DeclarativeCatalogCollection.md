# DeclarativeCatalogCollection

A catalog collection or a folder of a catalog collection.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**id** | **str** | Catalog collection ID. | 
**title** | **str** | Catalog collection title. | 
**catch_all** | **bool** | Whether the collection shows a catch-all folder with the objects that are placed nowhere in it. Only a top-level collection has it. When it is not set, it is true. | [optional] 
**description** | **str** | Catalog collection description. | [optional] 
**items** | [**[DeclarativeCatalogCollectionItem]**](DeclarativeCatalogCollectionItem.md) | The folders and the objects that the collection or folder holds, in their order. Each folder is in the items of its top-level collection or of one of its folders. | [optional] 
**object_types** | **[str]** | The object types that the collection can hold. Only a top-level collection has it, with at least one type. | [optional] 
**order_mode** | **str** | How the content of the collection or folder is ordered. | [optional] 
**root** | [**DeclarativeCatalogCollectionIdentifier**](DeclarativeCatalogCollectionIdentifier.md) |  | [optional] 
**tags** | **[str]** | A list of tags. | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


