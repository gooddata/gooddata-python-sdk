# S3AllOf


## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**auth** | [**S3Auth**](S3Auth.md) |  | [optional] 
**bucket** | **str** | Name of the bucket. | [optional] 
**endpoint** | **str, none_type** | Endpoint of an S3-compatible store. Leave empty for AWS. An empty string in a PATCH removes the stored endpoint. | [optional] 
**prefix** | **str, none_type** | Key prefix under which all files are written. No leading or trailing slash. An empty string in a PATCH removes the stored prefix. | [optional] 
**region** | **str** | Region of the bucket. | [optional] 
**type** | **str** | The destination type. | [optional]  if omitted the server will use the default value of "S3"
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


