# TranslationJobText

(EXPERIMENTAL) One text of an AI translation job.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**field** | **str** | TITLE, DESCRIPTION, TAG or FREE_FORM. | 
**object_id** | **str** |  | 
**object_type** | **str** | The object type, for example metric or visualizationObject. | 
**source_text** | **str** |  | 
**status** | **str** | TRANSLATED, AMBIGUOUS or SKIPPED. | 
**tag_index** | **int** | The position of a tag in the tags of the object. | 
**text_id** | **int** |  | 
**json_path** | **str** | The JSON path of a free-form text in the object. | [optional] 
**object_title** | **str** | The title of the object. | [optional] 
**reason** | **str** |  | [optional] 
**reason_code** | **str** | Why the text needs a review: an ambiguity category, a skip reason, EDITED, SKIPPED_BY_REVIEWER, SOURCE_CHANGED or TAGS_INCOMPLETE. | [optional] 
**suggestion** | **str** | A better translation that the AI review proposes for an ambiguous text. | [optional] 
**translation** | **str** |  | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


