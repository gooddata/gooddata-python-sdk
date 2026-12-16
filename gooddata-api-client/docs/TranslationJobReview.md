# TranslationJobReview

(EXPERIMENTAL) The texts of a job in PREVIEW with their drafts.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**texts** | [**[TranslationJobText]**](TranslationJobText.md) | All texts of the job: the ambiguous ones first, then the skipped ones, then those that a reviewer or a metadata edit changed, and the clean ones last. The list is limited in length. | 
**total** | **int** | All texts of the job, including those the list leaves out. | 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


