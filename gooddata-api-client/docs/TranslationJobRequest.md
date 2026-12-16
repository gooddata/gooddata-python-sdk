# TranslationJobRequest

(EXPERIMENTAL) A request to translate the workspace metadata with AI.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**languages** | **[str]** | Languages to translate into, as language tags with a region or a script. One job per language. | 
**metadata_locale** | **str, none_type** | One of the languages. When its translation is saved, the workspace switches its metadata language to it. Leave it out to keep the current metadata language. | [optional] 
**overwrite** | **bool** | Translate also the texts that already have a translation. | [optional]  if omitted the server will use the default value of False
**ui_locale** | **str** | Language of the review notes, as a language tag. The default is en-US. | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


