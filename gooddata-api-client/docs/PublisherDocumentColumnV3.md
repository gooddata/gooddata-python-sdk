# PublisherDocumentColumnV3

Lays its children out top to bottom.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**children** | [**[PublisherDocumentLayoutNodeV3]**](PublisherDocumentLayoutNodeV3.md) | Child nodes from top to bottom, in reading order; an empty list is a spacer. | 
**type** | **str** |  | defaults to "column"
**id** | **str** |  | [optional] 
**locked** | **bool** | Locks the container in the document editor; never checked on write. | [optional] 
**proportion** | **float** | Share of the parent&#39;s main axis, greater than 0. Default 1. | [optional] 
**style** | [**PublisherDocumentContainerStyle**](PublisherDocumentContainerStyle.md) |  | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


