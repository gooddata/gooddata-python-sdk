# NotificationChannelDestination


## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**has_secret_key** | **bool, none_type** | Flag indicating if webhook has a hmac secret key. | [optional] [readonly] 
**has_token** | **bool, none_type** | Flag indicating if webhook has a token. | [optional] [readonly] 
**secret_key** | **str, none_type** | Hmac secret key for the webhook signature. | [optional] 
**token** | **str, none_type** | Bearer token for the webhook. | [optional] 
**url** | **str** | The webhook URL. | [optional] 
**from_email** | **str** | E-mail address to send notifications from. Currently this does not have any effect. E-mail &#39;no-reply@gooddata.com&#39; is used instead. | [optional]  if omitted the server will use the default value of no-reply@gooddata.com
**from_email_name** | **str** | An optional e-mail name to send notifications from. Currently this does not have any effect. E-mail from name &#39;GoodData&#39; is used instead. | [optional]  if omitted the server will use the default value of "GoodData"
**host** | **str** | The SMTP server address. | [optional] 
**password** | **str** | The SMTP server password. | [optional] 
**port** | **int** | The SMTP server port. | [optional] 
**username** | **str** | The SMTP server username. | [optional] 
**auth** | [**S3Auth**](S3Auth.md) |  | [optional] 
**bucket** | **str** | Name of the bucket. | [optional] 
**endpoint** | **str, none_type** | Endpoint of an S3-compatible store. Leave empty for AWS. An empty string in a PATCH removes the stored endpoint. | [optional] 
**prefix** | **str, none_type** | Key prefix under which all files are written. No leading or trailing slash. An empty string in a PATCH removes the stored prefix. | [optional] 
**region** | **str** | Region of the bucket. | [optional] 
**type** | **str** | The destination type. | [optional]  if omitted the server will use the default value of "S3"
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


