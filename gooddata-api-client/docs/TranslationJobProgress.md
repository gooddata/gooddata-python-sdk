# TranslationJobProgress

Counts of the texts of a job by their state.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**ambiguous** | **int** | Translated texts that the AI review flagged. They need a review. | 
**objects** | [**[TranslationJobObjectProgress]**](TranslationJobObjectProgress.md) | The objects of the job by type. An object is done when none of its texts is pending. | 
**pending** | **int** | Texts that are not translated yet. | 
**skipped** | **int** | Texts left untranslated, each with a reason. | 
**total** | **int** |  | 
**translated** | **int** |  | 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


