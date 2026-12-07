# BedrockProviderAuth

Authentication configuration.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**access_key_id** | **str, none_type** | AWS Access Key ID. | [optional] 
**secret_access_key** | **str, none_type** | AWS Secret Access Key. | [optional] 
**session_token** | **str, none_type** | AWS Session Token (for temporary credentials). A new access key ID or region sent without a session token may drop the stored session token. | [optional] 
**type** | **str** | Authentication type. | [optional]  if omitted the server will use the default value of "ACCESS_KEY"
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


