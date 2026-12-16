# gooddata_api_client.CatalogCollectionsApi

All URIs are relative to *http://localhost*

Method | HTTP request | Description
------------- | ------------- | -------------
[**create_entity_catalog_collections**](CatalogCollectionsApi.md#create_entity_catalog_collections) | **POST** /api/v1/entities/workspaces/{workspaceId}/catalogCollections | Post Catalog Collections
[**delete_entity_catalog_collections**](CatalogCollectionsApi.md#delete_entity_catalog_collections) | **DELETE** /api/v1/entities/workspaces/{workspaceId}/catalogCollections/{objectId} | Delete a Catalog Collection
[**get_all_entities_catalog_collections**](CatalogCollectionsApi.md#get_all_entities_catalog_collections) | **GET** /api/v1/entities/workspaces/{workspaceId}/catalogCollections | Get all Catalog Collections
[**get_catalog_collection_defaults**](CatalogCollectionsApi.md#get_catalog_collection_defaults) | **GET** /api/v1/actions/workspaces/{workspaceId}/catalogCollections/defaults | Get the default catalog collections
[**get_entity_catalog_collections**](CatalogCollectionsApi.md#get_entity_catalog_collections) | **GET** /api/v1/entities/workspaces/{workspaceId}/catalogCollections/{objectId} | Get a Catalog Collection
[**patch_entity_catalog_collections**](CatalogCollectionsApi.md#patch_entity_catalog_collections) | **PATCH** /api/v1/entities/workspaces/{workspaceId}/catalogCollections/{objectId} | Patch a Catalog Collection
[**resolve_catalog_collection**](CatalogCollectionsApi.md#resolve_catalog_collection) | **GET** /api/v1/actions/workspaces/{workspaceId}/catalogCollections/resolve | Resolve the catalog collection to open
[**search_entities_catalog_collections**](CatalogCollectionsApi.md#search_entities_catalog_collections) | **POST** /api/v1/entities/workspaces/{workspaceId}/catalogCollections/search | The search endpoint
[**set_catalog_collection_default**](CatalogCollectionsApi.md#set_catalog_collection_default) | **POST** /api/v1/actions/workspaces/{workspaceId}/catalogCollections/setDefault | Set or remove the default catalog collection of a surface
[**update_entity_catalog_collections**](CatalogCollectionsApi.md#update_entity_catalog_collections) | **PUT** /api/v1/entities/workspaces/{workspaceId}/catalogCollections/{objectId} | Put a Catalog Collection


# **create_entity_catalog_collections**
> JsonApiCatalogCollectionOutDocument create_entity_catalog_collections(workspace_id, json_api_catalog_collection_post_optional_id_document)

Post Catalog Collections

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.json_api_catalog_collection_out_document import JsonApiCatalogCollectionOutDocument
from gooddata_api_client.model.json_api_catalog_collection_post_optional_id_document import JsonApiCatalogCollectionPostOptionalIdDocument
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    json_api_catalog_collection_post_optional_id_document = JsonApiCatalogCollectionPostOptionalIdDocument(
        data=JsonApiCatalogCollectionPostOptionalId(
            attributes=JsonApiCatalogCollectionInAttributes(
                are_relations_valid=True,
                catch_all=True,
                description="description_example",
                object_types=[
                    "attribute",
                ],
                order_mode="ASCENDING",
                tags=[
                    "tags_example",
                ],
                title="title_example",
            ),
            id="id1",
            relationships=JsonApiCatalogCollectionInRelationships(
                root=JsonApiCatalogCollectionInRelationshipsRoot(
                    data=JsonApiCatalogCollectionToOneLinkage(None),
                ),
            ),
            type="catalogCollection",
        ),
    ) # JsonApiCatalogCollectionPostOptionalIdDocument | 
    include = ["root"] # [str] | Array of included collections or individual relationships. Includes are separated by commas (e.g. include=entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \"ALL\" is present, all possible includes are used (include=ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. (optional)
    meta_include = ["origin","all"] # [str] | Include Meta objects. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Post Catalog Collections
        api_response = api_instance.create_entity_catalog_collections(workspace_id, json_api_catalog_collection_post_optional_id_document)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->create_entity_catalog_collections: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Post Catalog Collections
        api_response = api_instance.create_entity_catalog_collections(workspace_id, json_api_catalog_collection_post_optional_id_document, include=include, meta_include=meta_include)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->create_entity_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **json_api_catalog_collection_post_optional_id_document** | [**JsonApiCatalogCollectionPostOptionalIdDocument**](JsonApiCatalogCollectionPostOptionalIdDocument.md)|  |
 **include** | **[str]**| Array of included collections or individual relationships. Includes are separated by commas (e.g. include&#x3D;entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \&quot;ALL\&quot; is present, all possible includes are used (include&#x3D;ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. | [optional]
 **meta_include** | **[str]**| Include Meta objects. | [optional]

### Return type

[**JsonApiCatalogCollectionOutDocument**](JsonApiCatalogCollectionOutDocument.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json, application/vnd.gooddata.api+json
 - **Accept**: application/json, application/vnd.gooddata.api+json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**201** | Request successfully processed |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **delete_entity_catalog_collections**
> delete_entity_catalog_collections(workspace_id, object_id)

Delete a Catalog Collection

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    object_id = "objectId_example" # str | 

    # example passing only required values which don't have defaults set
    try:
        # Delete a Catalog Collection
        api_instance.delete_entity_catalog_collections(workspace_id, object_id)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->delete_entity_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **object_id** | **str**|  |

### Return type

void (empty response body)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: Not defined


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**204** | Successfully deleted |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **get_all_entities_catalog_collections**
> JsonApiCatalogCollectionOutList get_all_entities_catalog_collections(workspace_id)

Get all Catalog Collections

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.json_api_catalog_collection_out_list import JsonApiCatalogCollectionOutList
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    origin = "ALL" # str |  (optional) if omitted the server will use the default value of "ALL"
    filter = "title==someString;description==someString;root.id==321" # str | Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title=='Some Title';description=='desc'). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty=='Value 123'). (optional)
    include = ["root"] # [str] | Array of included collections or individual relationships. Includes are separated by commas (e.g. include=entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \"ALL\" is present, all possible includes are used (include=ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. (optional)
    page = 0 # int | Zero-based page index (0..N) (optional) if omitted the server will use the default value of 0
    size = 20 # int | The size of the page to be returned (optional) if omitted the server will use the default value of 20
    sort = [
        "sort_example",
    ] # [str] | Sorting criteria in the format: property,(asc|desc). Default sort order is ascending. Multiple sort criteria are supported. (optional)
    x_gdc_validate_relations = False # bool |  (optional) if omitted the server will use the default value of False
    meta_include = ["origin","page","all"] # [str] | Include Meta objects. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Get all Catalog Collections
        api_response = api_instance.get_all_entities_catalog_collections(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->get_all_entities_catalog_collections: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Get all Catalog Collections
        api_response = api_instance.get_all_entities_catalog_collections(workspace_id, origin=origin, filter=filter, include=include, page=page, size=size, sort=sort, x_gdc_validate_relations=x_gdc_validate_relations, meta_include=meta_include)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->get_all_entities_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **origin** | **str**|  | [optional] if omitted the server will use the default value of "ALL"
 **filter** | **str**| Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title&#x3D;&#x3D;&#39;Some Title&#39;;description&#x3D;&#x3D;&#39;desc&#39;). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty&#x3D;&#x3D;&#39;Value 123&#39;). | [optional]
 **include** | **[str]**| Array of included collections or individual relationships. Includes are separated by commas (e.g. include&#x3D;entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \&quot;ALL\&quot; is present, all possible includes are used (include&#x3D;ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. | [optional]
 **page** | **int**| Zero-based page index (0..N) | [optional] if omitted the server will use the default value of 0
 **size** | **int**| The size of the page to be returned | [optional] if omitted the server will use the default value of 20
 **sort** | **[str]**| Sorting criteria in the format: property,(asc|desc). Default sort order is ascending. Multiple sort criteria are supported. | [optional]
 **x_gdc_validate_relations** | **bool**|  | [optional] if omitted the server will use the default value of False
 **meta_include** | **[str]**| Include Meta objects. | [optional]

### Return type

[**JsonApiCatalogCollectionOutList**](JsonApiCatalogCollectionOutList.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json, application/vnd.gooddata.api+json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | Request successfully processed |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **get_catalog_collection_defaults**
> CatalogCollectionDefaults get_catalog_collection_defaults(workspace_id)

Get the default catalog collections

Returns the stored default catalog collections of the workspace and of its parents. The defaults are ordered by surface. The first default of a surface is the one of the nearest workspace. The list is the stored configuration. The resolve operation can open a different collection. It ignores a default that is not available for the requested object types.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.catalog_collection_defaults import CatalogCollectionDefaults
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    origin = "ALL" # str |  (optional) if omitted the server will use the default value of "ALL"

    # example passing only required values which don't have defaults set
    try:
        # Get the default catalog collections
        api_response = api_instance.get_catalog_collection_defaults(workspace_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->get_catalog_collection_defaults: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Get the default catalog collections
        api_response = api_instance.get_catalog_collection_defaults(workspace_id, origin=origin)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->get_catalog_collection_defaults: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **origin** | **str**|  | [optional] if omitted the server will use the default value of "ALL"

### Return type

[**CatalogCollectionDefaults**](CatalogCollectionDefaults.md)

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

# **get_entity_catalog_collections**
> JsonApiCatalogCollectionOutDocument get_entity_catalog_collections(workspace_id, object_id)

Get a Catalog Collection

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.json_api_catalog_collection_out_document import JsonApiCatalogCollectionOutDocument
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    object_id = "objectId_example" # str | 
    filter = "title==someString;description==someString;root.id==321" # str | Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title=='Some Title';description=='desc'). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty=='Value 123'). (optional)
    include = ["root"] # [str] | Array of included collections or individual relationships. Includes are separated by commas (e.g. include=entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \"ALL\" is present, all possible includes are used (include=ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. (optional)
    x_gdc_validate_relations = False # bool |  (optional) if omitted the server will use the default value of False
    meta_include = ["origin","all"] # [str] | Include Meta objects. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Get a Catalog Collection
        api_response = api_instance.get_entity_catalog_collections(workspace_id, object_id)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->get_entity_catalog_collections: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Get a Catalog Collection
        api_response = api_instance.get_entity_catalog_collections(workspace_id, object_id, filter=filter, include=include, x_gdc_validate_relations=x_gdc_validate_relations, meta_include=meta_include)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->get_entity_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **object_id** | **str**|  |
 **filter** | **str**| Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title&#x3D;&#x3D;&#39;Some Title&#39;;description&#x3D;&#x3D;&#39;desc&#39;). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty&#x3D;&#x3D;&#39;Value 123&#39;). | [optional]
 **include** | **[str]**| Array of included collections or individual relationships. Includes are separated by commas (e.g. include&#x3D;entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \&quot;ALL\&quot; is present, all possible includes are used (include&#x3D;ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. | [optional]
 **x_gdc_validate_relations** | **bool**|  | [optional] if omitted the server will use the default value of False
 **meta_include** | **[str]**| Include Meta objects. | [optional]

### Return type

[**JsonApiCatalogCollectionOutDocument**](JsonApiCatalogCollectionOutDocument.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: Not defined
 - **Accept**: application/json, application/vnd.gooddata.api+json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | Request successfully processed |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **patch_entity_catalog_collections**
> JsonApiCatalogCollectionOutDocument patch_entity_catalog_collections(workspace_id, object_id, json_api_catalog_collection_patch_document)

Patch a Catalog Collection

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.json_api_catalog_collection_out_document import JsonApiCatalogCollectionOutDocument
from gooddata_api_client.model.json_api_catalog_collection_patch_document import JsonApiCatalogCollectionPatchDocument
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    object_id = "objectId_example" # str | 
    json_api_catalog_collection_patch_document = JsonApiCatalogCollectionPatchDocument(
        data=JsonApiCatalogCollectionPatch(
            attributes=JsonApiCatalogCollectionPatchAttributes(
                are_relations_valid=True,
                catch_all=True,
                description="description_example",
                object_types=[
                    "attribute",
                ],
                order_mode="ASCENDING",
                tags=[
                    "tags_example",
                ],
                title="title_example",
            ),
            id="id1",
            relationships=JsonApiCatalogCollectionInRelationships(
                root=JsonApiCatalogCollectionInRelationshipsRoot(
                    data=JsonApiCatalogCollectionToOneLinkage(None),
                ),
            ),
            type="catalogCollection",
        ),
    ) # JsonApiCatalogCollectionPatchDocument | 
    filter = "title==someString;description==someString;root.id==321" # str | Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title=='Some Title';description=='desc'). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty=='Value 123'). (optional)
    include = ["root"] # [str] | Array of included collections or individual relationships. Includes are separated by commas (e.g. include=entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \"ALL\" is present, all possible includes are used (include=ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Patch a Catalog Collection
        api_response = api_instance.patch_entity_catalog_collections(workspace_id, object_id, json_api_catalog_collection_patch_document)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->patch_entity_catalog_collections: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Patch a Catalog Collection
        api_response = api_instance.patch_entity_catalog_collections(workspace_id, object_id, json_api_catalog_collection_patch_document, filter=filter, include=include)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->patch_entity_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **object_id** | **str**|  |
 **json_api_catalog_collection_patch_document** | [**JsonApiCatalogCollectionPatchDocument**](JsonApiCatalogCollectionPatchDocument.md)|  |
 **filter** | **str**| Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title&#x3D;&#x3D;&#39;Some Title&#39;;description&#x3D;&#x3D;&#39;desc&#39;). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty&#x3D;&#x3D;&#39;Value 123&#39;). | [optional]
 **include** | **[str]**| Array of included collections or individual relationships. Includes are separated by commas (e.g. include&#x3D;entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \&quot;ALL\&quot; is present, all possible includes are used (include&#x3D;ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. | [optional]

### Return type

[**JsonApiCatalogCollectionOutDocument**](JsonApiCatalogCollectionOutDocument.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json, application/vnd.gooddata.api+json
 - **Accept**: application/json, application/vnd.gooddata.api+json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | Request successfully processed |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **resolve_catalog_collection**
> CatalogCollectionResolution resolve_catalog_collection(workspace_id, object_types)

Resolve the catalog collection to open

Returns the catalog collection that opens for the requested object types. The collection is a tree of folders and of references to the objects that the user can see. Also returns the collections that the user can switch to. The collection that opens is the first available one in this order. First, the collection named in `collection`. Second, the default of `surface` in the workspace. Third, the default of `surface` in the nearest parent workspace that has one. Last, the first collection by title. A `collection` or a default that is not available for the requested object types is ignored without an error.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.catalog_collection_resolution import CatalogCollectionResolution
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    object_types = [
        "attribute",
    ] # [str] | The object types that the surface shows.
    surface = "surface_example" # str | The key of the surface. It selects the default collection. (optional)
    collection = "collection_example" # str | The ID of the collection that the user or the host picked. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Resolve the catalog collection to open
        api_response = api_instance.resolve_catalog_collection(workspace_id, object_types)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->resolve_catalog_collection: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Resolve the catalog collection to open
        api_response = api_instance.resolve_catalog_collection(workspace_id, object_types, surface=surface, collection=collection)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->resolve_catalog_collection: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **object_types** | **[str]**| The object types that the surface shows. |
 **surface** | **str**| The key of the surface. It selects the default collection. | [optional]
 **collection** | **str**| The ID of the collection that the user or the host picked. | [optional]

### Return type

[**CatalogCollectionResolution**](CatalogCollectionResolution.md)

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

# **search_entities_catalog_collections**
> JsonApiCatalogCollectionOutList search_entities_catalog_collections(workspace_id, entity_search_body)

The search endpoint

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.json_api_catalog_collection_out_list import JsonApiCatalogCollectionOutList
from gooddata_api_client.model.entity_search_body import EntitySearchBody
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    entity_search_body = EntitySearchBody(
        filter="filter_example",
        include=[
            "include_example",
        ],
        meta_include=[
            "meta_include_example",
        ],
        page=EntitySearchPage(
            index=0,
            size=100,
        ),
        sort=[
            EntitySearchSort(
                direction="ASC",
                _property="_property_example",
            ),
        ],
    ) # EntitySearchBody | Search request body with filter, pagination, and sorting options
    origin = "ALL" # str |  (optional) if omitted the server will use the default value of "ALL"
    x_gdc_validate_relations = False # bool |  (optional) if omitted the server will use the default value of False

    # example passing only required values which don't have defaults set
    try:
        # The search endpoint
        api_response = api_instance.search_entities_catalog_collections(workspace_id, entity_search_body)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->search_entities_catalog_collections: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # The search endpoint
        api_response = api_instance.search_entities_catalog_collections(workspace_id, entity_search_body, origin=origin, x_gdc_validate_relations=x_gdc_validate_relations)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->search_entities_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **entity_search_body** | [**EntitySearchBody**](EntitySearchBody.md)| Search request body with filter, pagination, and sorting options |
 **origin** | **str**|  | [optional] if omitted the server will use the default value of "ALL"
 **x_gdc_validate_relations** | **bool**|  | [optional] if omitted the server will use the default value of False

### Return type

[**JsonApiCatalogCollectionOutList**](JsonApiCatalogCollectionOutList.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json
 - **Accept**: application/json, application/vnd.gooddata.api+json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | Request successfully processed |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **set_catalog_collection_default**
> set_catalog_collection_default(workspace_id, set_catalog_collection_default_request)

Set or remove the default catalog collection of a surface

Sets the catalog collection that the surface opens for the users of the workspace and of its child workspaces. It replaces the default that the workspace had for the surface. A null `collection` removes the default that the workspace sets; an inherited default stays.

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.set_catalog_collection_default_request import SetCatalogCollectionDefaultRequest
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    set_catalog_collection_default_request = SetCatalogCollectionDefaultRequest(
        collection=DeclarativeCatalogCollectionIdentifier(
            id="sales",
            type="catalogCollection",
        ),
        surface="dashboardNavigation",
    ) # SetCatalogCollectionDefaultRequest | 

    # example passing only required values which don't have defaults set
    try:
        # Set or remove the default catalog collection of a surface
        api_instance.set_catalog_collection_default(workspace_id, set_catalog_collection_default_request)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->set_catalog_collection_default: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **set_catalog_collection_default_request** | [**SetCatalogCollectionDefaultRequest**](SetCatalogCollectionDefaultRequest.md)|  |

### Return type

void (empty response body)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json
 - **Accept**: Not defined


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**204** | No Content |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

# **update_entity_catalog_collections**
> JsonApiCatalogCollectionOutDocument update_entity_catalog_collections(workspace_id, object_id, json_api_catalog_collection_in_document)

Put a Catalog Collection

### Example

* Bearer Authentication (bearerAuth):

```python
import time
import gooddata_api_client
from gooddata_api_client.api import catalog_collections_api
from gooddata_api_client.model.json_api_catalog_collection_out_document import JsonApiCatalogCollectionOutDocument
from gooddata_api_client.model.json_api_catalog_collection_in_document import JsonApiCatalogCollectionInDocument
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
    api_instance = catalog_collections_api.CatalogCollectionsApi(api_client)
    workspace_id = "workspaceId_example" # str | 
    object_id = "objectId_example" # str | 
    json_api_catalog_collection_in_document = JsonApiCatalogCollectionInDocument(
        data=JsonApiCatalogCollectionIn(
            attributes=JsonApiCatalogCollectionInAttributes(
                are_relations_valid=True,
                catch_all=True,
                description="description_example",
                object_types=[
                    "attribute",
                ],
                order_mode="ASCENDING",
                tags=[
                    "tags_example",
                ],
                title="title_example",
            ),
            id="id1",
            relationships=JsonApiCatalogCollectionInRelationships(
                root=JsonApiCatalogCollectionInRelationshipsRoot(
                    data=JsonApiCatalogCollectionToOneLinkage(None),
                ),
            ),
            type="catalogCollection",
        ),
    ) # JsonApiCatalogCollectionInDocument | 
    filter = "title==someString;description==someString;root.id==321" # str | Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title=='Some Title';description=='desc'). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty=='Value 123'). (optional)
    include = ["root"] # [str] | Array of included collections or individual relationships. Includes are separated by commas (e.g. include=entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \"ALL\" is present, all possible includes are used (include=ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. (optional)

    # example passing only required values which don't have defaults set
    try:
        # Put a Catalog Collection
        api_response = api_instance.update_entity_catalog_collections(workspace_id, object_id, json_api_catalog_collection_in_document)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->update_entity_catalog_collections: %s\n" % e)

    # example passing only required values which don't have defaults set
    # and optional values
    try:
        # Put a Catalog Collection
        api_response = api_instance.update_entity_catalog_collections(workspace_id, object_id, json_api_catalog_collection_in_document, filter=filter, include=include)
        pprint(api_response)
    except gooddata_api_client.ApiException as e:
        print("Exception when calling CatalogCollectionsApi->update_entity_catalog_collections: %s\n" % e)
```


### Parameters

Name | Type | Description  | Notes
------------- | ------------- | ------------- | -------------
 **workspace_id** | **str**|  |
 **object_id** | **str**|  |
 **json_api_catalog_collection_in_document** | [**JsonApiCatalogCollectionInDocument**](JsonApiCatalogCollectionInDocument.md)|  |
 **filter** | **str**| Filtering parameter in RSQL. See https://github.com/jirutka/rsql-parser. You can specify any object parameter and parameter of related entity (for example title&#x3D;&#x3D;&#39;Some Title&#39;;description&#x3D;&#x3D;&#39;desc&#39;). Additionally, if the entity relationship represents a polymorphic entity type, it can be casted to its subtypes (for example relatedEntity::subtype.subtypeProperty&#x3D;&#x3D;&#39;Value 123&#39;). | [optional]
 **include** | **[str]**| Array of included collections or individual relationships. Includes are separated by commas (e.g. include&#x3D;entity1s,entity2s). Collection include represents the inclusion of every relationship between this entity and the given collection. Relationship include represents the inclusion of the particular relationships only. If single parameter \&quot;ALL\&quot; is present, all possible includes are used (include&#x3D;ALL).  __WARNING:__ Individual include types (collection, relationship or ALL) cannot be combined together. | [optional]

### Return type

[**JsonApiCatalogCollectionOutDocument**](JsonApiCatalogCollectionOutDocument.md)

### Authorization

[bearerAuth](../README.md#bearerAuth)

### HTTP request headers

 - **Content-Type**: application/json, application/vnd.gooddata.api+json
 - **Accept**: application/json, application/vnd.gooddata.api+json


### HTTP response details

| Status code | Description | Response headers |
|-------------|-------------|------------------|
**200** | Request successfully processed |  -  |

[[Back to top]](#) [[Back to API list]](../README.md#documentation-for-api-endpoints) [[Back to Model list]](../README.md#documentation-for-models) [[Back to README]](../README.md)

