# TranslationJob

(EXPERIMENTAL) An AI translation of the workspace metadata into one language.

## Properties
Name | Type | Description | Notes
------------ | ------------- | ------------- | -------------
**created_at** | **datetime** |  | 
**job_id** | **str** |  | 
**language** | **str** |  | 
**overwrite** | **bool** |  | 
**progress** | [**TranslationJobProgress**](TranslationJobProgress.md) |  | 
**status** | **str** | QUEUED, RUNNING, PREVIEW, COMPLETED, CANCELLED or FAILED. | 
**switch_metadata_locale** | **bool** | Saving this translation switches the workspace&#39;s metadata language to it. | 
**failure_reason** | **str** | Why the job failed. Set only for a FAILED job. | [optional] 
**finished_at** | **datetime** |  | [optional] 
**started_at** | **datetime** |  | [optional] 
**any string name** | **bool, date, datetime, dict, float, int, list, str, none_type** | any string name can be used but the value must be the correct type | [optional]

[[Back to Model list]](../README.md#documentation-for-models) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to README]](../README.md)


