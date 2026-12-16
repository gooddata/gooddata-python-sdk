# gooddata_api_client.LocalizationApi

All URIs are relative to *http://localhost*

Method | HTTP request | Description
------------- | ------------- | -------------
[**cancel_translation_job**](LocalizationApi.md#cancel_translation_job) | **POST** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId}/cancel | (EXPERIMENTAL) Cancel an AI translation job.
[**create_translation_jobs**](LocalizationApi.md#create_translation_jobs) | **POST** /api/v1/actions/workspaces/{workspaceId}/translations/jobs | (EXPERIMENTAL) Translate the workspace metadata with AI.
[**get_translation_job**](LocalizationApi.md#get_translation_job) | **GET** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId} | (EXPERIMENTAL) Get an AI translation job.
[**get_translation_job_csv**](LocalizationApi.md#get_translation_job_csv) | **GET** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId}/csv | (EXPERIMENTAL) Download the texts of an AI translation job as CSV.
[**get_translation_job_review**](LocalizationApi.md#get_translation_job_review) | **GET** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId}/texts | (EXPERIMENTAL) List the texts of an AI translation job for its review.
[**get_translation_job_xliff**](LocalizationApi.md#get_translation_job_xliff) | **GET** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId}/xliff | (EXPERIMENTAL) Download the drafts of an AI translation job as XLIFF.
[**list_translation_jobs**](LocalizationApi.md#list_translation_jobs) | **GET** /api/v1/actions/workspaces/{workspaceId}/translations/jobs | (EXPERIMENTAL) List the AI translation jobs of the workspace.
[**organization_localization_issue_workspaces**](LocalizationApi.md#organization_localization_issue_workspaces) | **GET** /api/v1/actions/organization/localization/issues/workspaces | (BETA) Workspaces with a localization issue.
[**organization_localization_issues**](LocalizationApi.md#organization_localization_issues) | **GET** /api/v1/actions/organization/localization/issues | (BETA) Localization issues of the organization.
[**organization_localization_statistics**](LocalizationApi.md#organization_localization_statistics) | **GET** /api/v1/actions/organization/localization/statistics | Languages with translations in the organization.
[**organization_localization_statistics_incomplete_workspaces**](LocalizationApi.md#organization_localization_statistics_incomplete_workspaces) | **GET** /api/v1/actions/organization/localization/statistics/incompleteWorkspaces | (BETA) Workspaces not fully translated in a metadata language.
[**organization_localization_usage**](LocalizationApi.md#organization_localization_usage) | **GET** /api/v1/actions/organization/localization/usage | Languages used in the organization.
[**organization_localization_usage_users**](LocalizationApi.md#organization_localization_usage_users) | **GET** /api/v1/actions/organization/localization/usage/users | Users who set a language themselves.
[**organization_localization_usage_workspaces**](LocalizationApi.md#organization_localization_usage_workspaces) | **GET** /api/v1/actions/organization/localization/usage/workspaces | Workspaces that use a language.
[**save_translation_job**](LocalizationApi.md#save_translation_job) | **POST** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId}/save | (EXPERIMENTAL) Save the drafts of an AI translation job.
[**update_translation_job_text**](LocalizationApi.md#update_translation_job_text) | **PUT** /api/v1/actions/workspaces/{workspaceId}/translations/jobs/{jobId}/texts/{textId} | (EXPERIMENTAL) Set the translation of one text of an AI translation job.
[**workspace_localization_issues**](LocalizationApi.md#workspace_localization_issues) | **GET** /api/v1/actions/workspaces/{workspaceId}/localization/issues | (BETA) Localization issues of the workspace.
[**workspace_localization_statistics**](LocalizationApi.md#workspace_localization_statistics) | **GET** /api/v1/actions/workspaces/{workspaceId}/localization/statistics | Languages with translations in the workspace.
[**workspace_localization_statistics_incomplete_child_workspaces**](LocalizationApi.md#workspace_localization_statistics_incomplete_child_workspaces) | **GET** /api/v1/actions/workspaces/{workspaceId}/localization/statistics/incompleteChildWorkspaces | (BETA) Workspaces below not fully translated in a metadata language.
[**workspace_localization_usage**](LocalizationApi.md#workspace_localization_usage) | **GET** /api/v1/actions/workspaces/{workspaceId}/localization/usage | Languages used in the workspace.
[**workspace_localization_usage_child_workspaces**](LocalizationApi.md#workspace_localization_usage_child_workspaces) | **GET** /api/v1/actions/workspaces/{workspaceId}/localization/usage/childWorkspaces | (BETA) Workspaces below the workspace that use a language.
[**workspace_localization_usage_users**](LocalizationApi.md#workspace_localization_usage_users) | **GET** /api/v1/actions/workspaces/{workspaceId}/localization/usage/users | Workspace members who get a language.


# **cancel_translation_job**
> TranslationJob cancel_translation_job(workspace_id, job_id)

(EXPERIMENTAL) Cancel an AI translation job.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. Ends a queued, running or previewed job. Its drafts are not saved.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job import TranslationJob
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Cancel an AI translation job.
        api_response = api_instance.cancel_translation_job(workspace_id, job_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->cancel_translation_job: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |

### Return type

[**TranslationJob**](TranslationJob.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **create_translation_jobs**
> [TranslationJob] create_translation_jobs(workspace_id, translation_job_request)

(EXPERIMENTAL) Translate the workspace metadata with AI.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. Queues one job per language. A job translates the texts that the workspace owns and then waits in PREVIEW until an admin saves it. A language that already has an active job answers 409.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job_request import TranslationJobRequest
from gooddata_api_client.model.translation_job import TranslationJob
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    translation_job_request = TranslationJobRequest(
        languages=["de-DE","fr-FR"],
        metadata_locale="de-DE",
        overwrite=False,
        ui_locale="en-US",
    ) # TranslationJobRequest | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Translate the workspace metadata with AI.
        api_response = api_instance.create_translation_jobs(workspace_id, translation_job_request)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->create_translation_jobs: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **translation_job_request** | [**TranslationJobRequest**](TranslationJobRequest.md)|  |

### Return type

[**[TranslationJob]**](TranslationJob.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**202** | Accepted |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **get_translation_job**
> TranslationJob get_translation_job(workspace_id, job_id)

(EXPERIMENTAL) Get an AI translation job.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. Returns the status and the progress of the job.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job import TranslationJob
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Get an AI translation job.
        api_response = api_instance.get_translation_job(workspace_id, job_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->get_translation_job: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |

### Return type

[**TranslationJob**](TranslationJob.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **get_translation_job_csv**
> str get_translation_job_csv(workspace_id, job_id)

(EXPERIMENTAL) Download the texts of an AI translation job as CSV.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. For a job in PREVIEW. One row per text: the object, the field, the source, the draft, its status and the review notes. UTF-8 with a byte-order mark; a cell that a spreadsheet would run as a formula starts with an apostrophe.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Download the texts of an AI translation job as CSV.
        api_response = api_instance.get_translation_job_csv(workspace_id, job_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->get_translation_job_csv: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |

### Return type

**str**

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: text/csv


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | CSV file with the texts of the job. |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **get_translation_job_review**
> TranslationJobReview get_translation_job_review(workspace_id, job_id)

(EXPERIMENTAL) List the texts of an AI translation job for its review.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. For a job in PREVIEW, where every job ends: its texts with their drafts. The ambiguous and the skipped texts come first, then the changed ones, then the clean ones.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job_review import TranslationJobReview
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) List the texts of an AI translation job for its review.
        api_response = api_instance.get_translation_job_review(workspace_id, job_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->get_translation_job_review: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |

### Return type

[**TranslationJobReview**](TranslationJobReview.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **get_translation_job_xliff**
> Xliff get_translation_job_xliff(workspace_id, job_id)

(EXPERIMENTAL) Download the drafts of an AI translation job as XLIFF.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. For a job in PREVIEW. Returns the translations of the language with the drafts of the job in place, in the format that the translations upload accepts.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.xliff import Xliff
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Download the drafts of an AI translation job as XLIFF.
        api_response = api_instance.get_translation_job_xliff(workspace_id, job_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->get_translation_job_xliff: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |

### Return type

[**Xliff**](Xliff.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/xml


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | XLIFF file with the translations and the drafts. |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **list_translation_jobs**
> [TranslationJob] list_translation_jobs(workspace_id)

(EXPERIMENTAL) List the AI translation jobs of the workspace.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. Returns the newest jobs first.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job import TranslationJob
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) List the AI translation jobs of the workspace.
        api_response = api_instance.list_translation_jobs(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->list_translation_jobs: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |

### Return type

[**[TranslationJob]**](TranslationJob.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_issue_workspaces**
> LocalizationIssueWorkspaces organization_localization_issue_workspaces(type, locale)

(BETA) Workspaces with a localization issue.

(BETA) Lists the workspaces behind one entry of the organization localization issues, sorted by name.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_issue_workspaces import LocalizationIssueWorkspaces
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    type = "METADATA_MISSING_TRANSLATION" # str | The type of the issue.
    locale = "de-DE" # str | The language of the issue.
    name = "berg" # str | Filter by workspace name. Note that the filter is case insensitive. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    try:
        # (BETA) Workspaces with a localization issue.
        api_response = api_instance.organization_localization_issue_workspaces(type, locale)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_issue_workspaces: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # (BETA) Workspaces with a localization issue.
        api_response = api_instance.organization_localization_issue_workspaces(type, locale, name=name, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_issue_workspaces: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **type** | **str**| The type of the issue. |
 **locale** | **str**| The language of the issue. |
 **name** | **str**| Filter by workspace name. Note that the filter is case insensitive. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationIssueWorkspaces**](LocalizationIssueWorkspaces.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_issues**
> LocalizationIssues organization_localization_issues()

(BETA) Localization issues of the organization.

(BETA) Counts the workspaces with each localization issue. The rules are the same as in the workspace localization issues.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_issues import LocalizationIssues
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)

    # example, this endpoint has no required or optional parameters
    try:
        # (BETA) Localization issues of the organization.
        api_response = api_instance.organization_localization_issues()
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_issues: %s\n" % e)
```


### Parameters
This endpoint does not need any parameter.

### Return type

[**LocalizationIssues**](LocalizationIssues.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_statistics**
> LocalizationStatistics organization_localization_statistics()

Languages with translations in the organization.

Lists the languages that have at least one translation, separately for each kind of translation. With includeCoverage=true, it also counts the workspaces that use each metadata language and those not fully translated.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_statistics import LocalizationStatistics
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    include_coverage = True # bool | (BETA) Adds the number of workspaces that use each metadata language. Also adds how many of them are not fully translated. The count reads every workspace of the organization. In a large organization it takes more than a minute, and the request waits for it. Only a few counts run at once, and more requests get 429. Request it when the user asks for the coverage, not on every page load. (optional)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Languages with translations in the organization.
        api_response = api_instance.organization_localization_statistics(include_coverage=include_coverage)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_statistics: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **include_coverage** | **bool**| (BETA) Adds the number of workspaces that use each metadata language. Also adds how many of them are not fully translated. The count reads every workspace of the organization. In a large organization it takes more than a minute, and the request waits for it. Only a few counts run at once, and more requests get 429. Request it when the user asks for the coverage, not on every page load. | [optional]

### Return type

[**LocalizationStatistics**](LocalizationStatistics.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |
**429** | Too many translation coverage counts are running in the organization or on the server. Try again later. |  -  |
**503** | The translation coverage count or one of its statements took too long. |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_statistics_incomplete_workspaces**
> LocalizationIssueWorkspaces organization_localization_statistics_incomplete_workspaces(locale)

(BETA) Workspaces not fully translated in a metadata language.

(BETA) Lists the workspaces behind the `incomplete` count of one language in the organization statistics, sorted by name. Each request counts again, as heavy as includeCoverage=true.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_issue_workspaces import LocalizationIssueWorkspaces
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    locale = "de-DE" # str | The metadata language to list the not fully translated workspaces for.
    name = "berg" # str | Filter by workspace name. Note that the filter is case insensitive. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    try:
        # (BETA) Workspaces not fully translated in a metadata language.
        api_response = api_instance.organization_localization_statistics_incomplete_workspaces(locale)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_statistics_incomplete_workspaces: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # (BETA) Workspaces not fully translated in a metadata language.
        api_response = api_instance.organization_localization_statistics_incomplete_workspaces(locale, name=name, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_statistics_incomplete_workspaces: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **locale** | **str**| The metadata language to list the not fully translated workspaces for. |
 **name** | **str**| Filter by workspace name. Note that the filter is case insensitive. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationIssueWorkspaces**](LocalizationIssueWorkspaces.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |
**429** | Too many translation coverage counts are running in the organization or on the server. Try again later. |  -  |
**503** | The translation coverage count or one of its statements took too long. |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_usage**
> LocalizationUsage organization_localization_usage()

Languages used in the organization.

Counts workspaces and users per language of the display, metadata and data language settings. Users count under the value they get in the organization. That value depends on the workspace, so only the settings that users set themselves count. `defaults` holds the value a workspace gets when it and its parents set nothing.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_usage import LocalizationUsage
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)

    # example, this endpoint has no required or optional parameters
    try:
        # Languages used in the organization.
        api_response = api_instance.organization_localization_usage()
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_usage: %s\n" % e)
```


### Parameters
This endpoint does not need any parameter.

### Return type

[**LocalizationUsage**](LocalizationUsage.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_usage_users**
> LocalizationUsageUsers organization_localization_usage_users()

Users who set a language themselves.

Lists the users behind the counts of the organization localization usage, sorted by name. Users without a name come last. Users count under the value they get in the organization. That value depends on the workspace, so only the settings that users set themselves match. Only the source USER returns users. Without the setting filter, a user matches when any of the display, metadata and data language settings matches. An empty `value=` means no filter. The list leaves out the users that the usage counts without a language.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_usage_users import LocalizationUsageUsers
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    value = "de-DE" # str | Language tag that the user sets. (optional)
    name = "ito" # str | Filter by user name, email or login (user ID). Note that the filter is case insensitive. (optional)
    setting = "LOCALE" # str | One of LOCALE, METADATA_LOCALE and DATA_LOCALE. (optional)
    source = "USER" # str | Where the value comes from. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Users who set a language themselves.
        api_response = api_instance.organization_localization_usage_users(value=value, name=name, setting=setting, source=source, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_usage_users: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **value** | **str**| Language tag that the user sets. | [optional]
 **name** | **str**| Filter by user name, email or login (user ID). Note that the filter is case insensitive. | [optional]
 **setting** | **str**| One of LOCALE, METADATA_LOCALE and DATA_LOCALE. | [optional]
 **source** | **str**| Where the value comes from. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationUsageUsers**](LocalizationUsageUsers.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **organization_localization_usage_workspaces**
> LocalizationUsageWorkspaces organization_localization_usage_workspaces()

Workspaces that use a language.

Lists the workspaces behind the counts of the organization localization usage, sorted by name. Without the setting filter, a workspace matches when any of the display, metadata and data language settings matches, and its source is the strongest one. Without the value filter, a setting without a language matches too. An empty `value=` means no filter. The `value` parameter cannot filter for a missing language.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_usage_workspaces import LocalizationUsageWorkspaces
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    value = "de-DE" # str | Language tag that the workspace gets. (optional)
    name = "berg" # str | Filter by workspace name. Note that the filter is case insensitive. (optional)
    setting = "LOCALE" # str | One of LOCALE, METADATA_LOCALE and DATA_LOCALE. (optional)
    source = "PARENT" # str | Where the value comes from. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Workspaces that use a language.
        api_response = api_instance.organization_localization_usage_workspaces(value=value, name=name, setting=setting, source=source, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->organization_localization_usage_workspaces: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **value** | **str**| Language tag that the workspace gets. | [optional]
 **name** | **str**| Filter by workspace name. Note that the filter is case insensitive. | [optional]
 **setting** | **str**| One of LOCALE, METADATA_LOCALE and DATA_LOCALE. | [optional]
 **source** | **str**| Where the value comes from. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationUsageWorkspaces**](LocalizationUsageWorkspaces.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **save_translation_job**
> TranslationJob save_translation_job(workspace_id, job_id)

(EXPERIMENTAL) Save the drafts of an AI translation job.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. For a job in PREVIEW. Writes the translated and the ambiguous texts into the translations of the language and completes the job. A text whose source changed is skipped. When the job was started with this language as metadataLocale, the workspace's metadata language switches to it.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job import TranslationJob
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Save the drafts of an AI translation job.
        api_response = api_instance.save_translation_job(workspace_id, job_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->save_translation_job: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |

### Return type

[**TranslationJob**](TranslationJob.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **update_translation_job_text**
> TranslationJobText update_translation_job_text(workspace_id, job_id, text_id, translation_job_text_update)

(EXPERIMENTAL) Set the translation of one text of an AI translation job.

(EXPERIMENTAL) Available behind the enableAiMetadataTranslation feature flag. For a job in PREVIEW. A null translation skips the text: the save keeps its stored translation, if it has one. Save writes the change.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.translation_job_text import TranslationJobText
from gooddata_api_client.model.translation_job_text_update import TranslationJobTextUpdate
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    job_id = "jobId_example" # str | 
    text_id = 1 # int | 
    translation_job_text_update = TranslationJobTextUpdate(
        translation="translation_example",
    ) # TranslationJobTextUpdate | 

    # example passing only required values which don't have defaults set
    try:
        # (EXPERIMENTAL) Set the translation of one text of an AI translation job.
        api_response = api_instance.update_translation_job_text(workspace_id, job_id, text_id, translation_job_text_update)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->update_translation_job_text: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **job_id** | **str**|  |
 **text_id** | **int**|  |
 **translation_job_text_update** | [**TranslationJobTextUpdate**](TranslationJobTextUpdate.md)|  |

### Return type

[**TranslationJobText**](TranslationJobText.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **workspace_localization_issues**
> LocalizationIssues workspace_localization_issues(workspace_id)

(BETA) Localization issues of the workspace.

(BETA) Checks the display and metadata language of the workspace against the metadata translations of the workspace and its parents. It also reports translations the workspace owns that nobody uses. It checks this only when the workspace has no workspaces below it or the user can see all of them.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_issues import LocalizationIssues
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # (BETA) Localization issues of the workspace.
        api_response = api_instance.workspace_localization_issues(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_issues: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |

### Return type

[**LocalizationIssues**](LocalizationIssues.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **workspace_localization_statistics**
> LocalizationStatistics workspace_localization_statistics(workspace_id)

Languages with translations in the workspace.

Lists the languages that have at least one translation in the workspace or its parent workspaces. Each kind of translation has its own list. With includeCoverage=true, it also counts the translated metadata texts of the workspace and each parent. It also counts the workspaces below that use each metadata language.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_statistics import LocalizationStatistics
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    include_coverage = True # bool | (BETA) Adds translation counts for the workspace and each parent, root first. Also counts, per metadata language, the workspaces below that use it and how many of them are not fully translated. The count reads every workspace below. Below a large parent it takes more than a minute, and the request waits for it. When too many counts run or a statement takes too long, the response leaves out the counts of the workspaces below. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Languages with translations in the workspace.
        api_response = api_instance.workspace_localization_statistics(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_statistics: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Languages with translations in the workspace.
        api_response = api_instance.workspace_localization_statistics(workspace_id, include_coverage=include_coverage)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_statistics: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **include_coverage** | **bool**| (BETA) Adds translation counts for the workspace and each parent, root first. Also counts, per metadata language, the workspaces below that use it and how many of them are not fully translated. The count reads every workspace below. Below a large parent it takes more than a minute, and the request waits for it. When too many counts run or a statement takes too long, the response leaves out the counts of the workspaces below. | [optional]

### Return type

[**LocalizationStatistics**](LocalizationStatistics.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **workspace_localization_statistics_incomplete_child_workspaces**
> LocalizationIssueWorkspaces workspace_localization_statistics_incomplete_child_workspaces(workspace_id, locale)

(BETA) Workspaces below not fully translated in a metadata language.

(BETA) Lists the workspaces behind the `incomplete` count of one language in the workspace statistics, sorted by name. Each request counts again, as heavy as includeCoverage=true.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_issue_workspaces import LocalizationIssueWorkspaces
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    locale = "de-DE" # str | The metadata language to list the not fully translated workspaces for.
    name = "berg" # str | Filter by workspace name. Note that the filter is case insensitive. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    try:
        # (BETA) Workspaces below not fully translated in a metadata language.
        api_response = api_instance.workspace_localization_statistics_incomplete_child_workspaces(workspace_id, locale)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_statistics_incomplete_child_workspaces: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # (BETA) Workspaces below not fully translated in a metadata language.
        api_response = api_instance.workspace_localization_statistics_incomplete_child_workspaces(workspace_id, locale, name=name, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_statistics_incomplete_child_workspaces: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **locale** | **str**| The metadata language to list the not fully translated workspaces for. |
 **name** | **str**| Filter by workspace name. Note that the filter is case insensitive. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationIssueWorkspaces**](LocalizationIssueWorkspaces.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |
**429** | Too many translation coverage counts are running in the organization or on the server. Try again later. |  -  |
**503** | The translation coverage count or one of its statements took too long. |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **workspace_localization_usage**
> WorkspaceLocalizationUsage workspace_localization_usage(workspace_id)

Languages used in the workspace.

Returns the value the workspace gets for each of the display, metadata and data language settings. It also counts the workspace members per language. Members count under the value they get in the workspace: their own setting, otherwise the value of the workspace. `childWorkspaces` counts the workspaces below it that the user can see, the same way.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.workspace_localization_usage import WorkspaceLocalizationUsage
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # Languages used in the workspace.
        api_response = api_instance.workspace_localization_usage(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_usage: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |

### Return type

[**WorkspaceLocalizationUsage**](WorkspaceLocalizationUsage.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **workspace_localization_usage_child_workspaces**
> LocalizationUsageWorkspaces workspace_localization_usage_child_workspaces(workspace_id)

(BETA) Workspaces below the workspace that use a language.

(BETA) Lists the workspaces behind the `childWorkspaces` counts of the workspace localization usage. The list has the workspaces below the workspace that the user can see, sorted by name. Without the setting filter, a workspace matches when one of its three language settings matches. Its source is then the strongest one. Without the value filter, a setting without a language matches too. An empty `value=` means no filter. The `value` parameter cannot filter for a missing language.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_usage_workspaces import LocalizationUsageWorkspaces
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    value = "de-DE" # str | Language tag that the workspace gets. (optional)
    name = "berg" # str | Filter by workspace name. Note that the filter is case insensitive. (optional)
    setting = "LOCALE" # str | One of LOCALE, METADATA_LOCALE and DATA_LOCALE. (optional)
    source = "PARENT" # str | Where the value comes from. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    try:
        # (BETA) Workspaces below the workspace that use a language.
        api_response = api_instance.workspace_localization_usage_child_workspaces(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_usage_child_workspaces: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # (BETA) Workspaces below the workspace that use a language.
        api_response = api_instance.workspace_localization_usage_child_workspaces(workspace_id, value=value, name=name, setting=setting, source=source, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_usage_child_workspaces: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **value** | **str**| Language tag that the workspace gets. | [optional]
 **name** | **str**| Filter by workspace name. Note that the filter is case insensitive. | [optional]
 **setting** | **str**| One of LOCALE, METADATA_LOCALE and DATA_LOCALE. | [optional]
 **source** | **str**| Where the value comes from. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationUsageWorkspaces**](LocalizationUsageWorkspaces.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **workspace_localization_usage_users**
> LocalizationUsageUsers workspace_localization_usage_users(workspace_id)

Workspace members who get a language.

Lists the workspace members behind the counts of the workspace localization usage, sorted by name. Users without a name come last. Members count under the value they get in the workspace: their own setting, otherwise the value of the workspace. So every source can match. Without the setting filter, a member matches when any of the display, metadata and data language settings matches. Its source is then the strongest one. An empty `value=` means no filter. The list leaves out the members that the usage counts without a language.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import localization_api
from gooddata_api_client.model.localization_usage_users import LocalizationUsageUsers
from pprint import pprint
# Defining the host is optional and defaults to http://localhost
# See configuration.py for a list of all supported configuration parameters.
configuration = gooddata_api_client.Configuration(
    host = "http://localhost"
)

# The client must configure the authentication and authorization parameters
# in accordance with the API server security policy.
# Examples for each auth method are provided below, use the example that
# satisfies your auth use case.

# Configure Bearer authorization: bearerAuth
configuration = gooddata_api_client.Configuration(
    access_token = 'YOUR_BEARER_TOKEN'
)

# Enter a context with an instance of the API client
with gooddata_api_client.ApiClient(configuration) as api_client:
    # Create an instance of the API class
    api_instance = localization_api.LocalizationApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    value = "de-DE" # str | Language tag that the user gets. (optional)
    name = "ito" # str | Filter by user name, email or login (user ID). Note that the filter is case insensitive. (optional)
    setting = "LOCALE" # str | One of LOCALE, METADATA_LOCALE and DATA_LOCALE. (optional)
    source = "WORKSPACE" # str | Where the value comes from. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned. (optional) if omitted the server will use the default value of 20

    # example passing only required values which don't have defaults set
    try:
        # Workspace members who get a language.
        api_response = api_instance.workspace_localization_usage_users(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_usage_users: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Workspace members who get a language.
        api_response = api_instance.workspace_localization_usage_users(workspace_id, value=value, name=name, setting=setting, source=source, page=page, size=size)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling LocalizationApi->workspace_localization_usage_users: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **value** | **str**| Language tag that the user gets. | [optional]
 **name** | **str**| Filter by user name, email or login (user ID). Note that the filter is case insensitive. | [optional]
 **setting** | **str**| One of LOCALE, METADATA_LOCALE and DATA_LOCALE. | [optional]
 **source** | **str**| Where the value comes from. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned. | [optional] if omitted the server will use the default value of 20

### Return type

[**LocalizationUsageUsers**](LocalizationUsageUsers.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | OK |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

