# (C) 2022 GoodData Corporation
from __future__ import annotations

import builtins
from collections.abc import Sequence
from pathlib import Path
from shutil import rmtree
from typing import Any, TypeVar, Union

from attrs import define, field
from cattrs import global_converter, structure
from gooddata_api_client.model.absolute_publisher_document_period import AbsolutePublisherDocumentPeriod
from gooddata_api_client.model.declarative_analytical_dashboard import DeclarativeAnalyticalDashboard
from gooddata_api_client.model.declarative_analytical_dashboard_extension import DeclarativeAnalyticalDashboardExtension
from gooddata_api_client.model.declarative_analytics import DeclarativeAnalytics
from gooddata_api_client.model.declarative_analytics_layer import DeclarativeAnalyticsLayer
from gooddata_api_client.model.declarative_attribute_hierarchy import DeclarativeAttributeHierarchy
from gooddata_api_client.model.declarative_computed_attribute import DeclarativeComputedAttribute
from gooddata_api_client.model.declarative_computed_attribute_content import DeclarativeComputedAttributeContent
from gooddata_api_client.model.declarative_computed_attribute_extension import DeclarativeComputedAttributeExtension
from gooddata_api_client.model.declarative_dashboard_plugin import DeclarativeDashboardPlugin
from gooddata_api_client.model.declarative_filter_context import DeclarativeFilterContext
from gooddata_api_client.model.declarative_memory_item import DeclarativeMemoryItem
from gooddata_api_client.model.declarative_metric import DeclarativeMetric
from gooddata_api_client.model.declarative_metric_extension import DeclarativeMetricExtension
from gooddata_api_client.model.declarative_parameter import DeclarativeParameter
from gooddata_api_client.model.declarative_publisher_document import DeclarativePublisherDocument
from gooddata_api_client.model.declarative_publisher_document_page_template import (
    DeclarativePublisherDocumentPageTemplate,
)
from gooddata_api_client.model.declarative_publisher_document_template import DeclarativePublisherDocumentTemplate
from gooddata_api_client.model.declarative_visualization_object import DeclarativeVisualizationObject
from gooddata_api_client.model.declarative_visualization_object_extension import (
    DeclarativeVisualizationObjectExtension,
)
from gooddata_api_client.model.relative_publisher_document_period import RelativePublisherDocumentPeriod

from gooddata_sdk.catalog.base import Base
from gooddata_sdk.catalog.permission.declarative_model.permission import (
    CatalogDeclarativeComputedAttributePermissionsForAssignee,
    CatalogDeclarativeComputedAttributePermissionsForAssigneeRule,
    CatalogDeclarativeDashboardPermissionsForAssignee,
    CatalogDeclarativeDashboardPermissionsForAssigneeRule,
    CatalogDeclarativeMetricPermissionsForAssignee,
    CatalogDeclarativeMetricPermissionsForAssigneeRule,
    CatalogDeclarativeVisualizationObjectPermissionsForAssignee,
    CatalogDeclarativeVisualizationObjectPermissionsForAssigneeRule,
)
from gooddata_sdk.catalog.workspace.declarative_model.workspace.analytics_model.base import (
    CatalogAnalyticsBase,
    CatalogAnalyticsBaseMeta,
    CatalogAnalyticsObjectBase,
)
from gooddata_sdk.catalog.workspace.declarative_model.workspace.analytics_model.export_definition import (
    CatalogDeclarativeExportDefinition,
)
from gooddata_sdk.utils import create_directory, get_sorted_yaml_files

AnalyticsObjects = Union[
    DeclarativeAnalyticalDashboard,
    DeclarativeDashboardPlugin,
    DeclarativeFilterContext,
    DeclarativeMetric,
    DeclarativeVisualizationObject,
]

ExtensionT = TypeVar("ExtensionT", bound=CatalogAnalyticsObjectBase)

LAYOUT_ANALYTICS_MODEL_DIR = "analytics_model"
LAYOUT_ANALYTICAL_DASHBOARDS_DIR = "analytical_dashboards"
LAYOUT_ANALYTICAL_DASHBOARD_EXTENSIONS_DIR = "analytical_dashboard_extensions"
LAYOUT_DASHBOARD_PLUGINS_DIR = "dashboard_plugins"
LAYOUT_FILTER_CONTEXTS_DIR = "filter_contexts"
LAYOUT_METRICS_DIR = "metrics"
LAYOUT_METRIC_EXTENSIONS_DIR = "metric_extensions"
LAYOUT_VISUALIZATION_OBJECTS_DIR = "visualization_objects"
LAYOUT_VISUALIZATION_OBJECT_EXTENSIONS_DIR = "visualization_object_extensions"
ATTRIBUTE_HIERARCHY_OBJECTS_DIR = "attribute_hierarchy_objects"
COMPUTED_ATTRIBUTES_DIR = "computed_attributes"
COMPUTED_ATTRIBUTE_EXTENSIONS_DIR = "computed_attribute_extensions"
EXPORT_DEFINITION_DIR = "export_definitions"
MEMORY_ITEMS_DIR = "memory_items"
PARAMETERS_DIR = "parameters"
LAYOUT_DOCUMENTS_DIR = "documents"
LAYOUT_DOCUMENT_TEMPLATES_DIR = "document_templates"
LAYOUT_PAGE_TEMPLATES_DIR = "page_templates"
EMPTY_FOLDER_KEEP_FILE = ".gitkeep"

CatalogDeclarativeComputedAttributePermission = Union[
    CatalogDeclarativeComputedAttributePermissionsForAssignee,
    CatalogDeclarativeComputedAttributePermissionsForAssigneeRule,
]
CatalogDeclarativeMetricPermission = Union[
    CatalogDeclarativeMetricPermissionsForAssignee, CatalogDeclarativeMetricPermissionsForAssigneeRule
]
CatalogDeclarativeVisualizationObjectPermission = Union[
    CatalogDeclarativeVisualizationObjectPermissionsForAssignee,
    CatalogDeclarativeVisualizationObjectPermissionsForAssigneeRule,
]


@define(kw_only=True)
class CatalogDeclarativeAnalytics(Base):
    analytics: CatalogDeclarativeAnalyticsLayer | None = None

    @staticmethod
    def client_class() -> type[DeclarativeAnalytics]:
        return DeclarativeAnalytics

    def store_to_disk(self, workspace_folder: Path, sort: bool = False) -> None:
        if self.analytics is not None:
            self.analytics.store_to_disk(workspace_folder, sort=sort)

    @classmethod
    def load_from_disk(cls, workspace_folder: Path) -> CatalogDeclarativeAnalytics:
        analytics = CatalogDeclarativeAnalyticsLayer.load_from_disk(workspace_folder)
        return cls(analytics=analytics)


@define(kw_only=True)
class CatalogDeclarativeAnalyticsLayer(Base):
    analytical_dashboards: list[CatalogDeclarativeAnalyticalDashboard] = field(factory=list)
    analytical_dashboard_extensions: list[CatalogDeclarativeAnalyticalDashboardExtension] = field(factory=list)
    attribute_hierarchies: list[CatalogDeclarativeAttributeHierarchy] = field(factory=list)
    # Optional, unlike its siblings: the backend omits `computedAttributes` from the layout
    # entirely when a workspace has none (it returns `[]` for attributeHierarchies and the
    # rest). Defaulting to an empty list would make the SDK emit a key the API never sent.
    computed_attributes: list[CatalogDeclarativeComputedAttribute] | None = None
    computed_attribute_extensions: list[CatalogDeclarativeComputedAttributeExtension] | None = None
    dashboard_plugins: list[CatalogDeclarativeDashboardPlugin] = field(factory=list)
    filter_contexts: list[CatalogDeclarativeFilterContext] = field(factory=list)
    metrics: list[CatalogDeclarativeMetric] = field(factory=list)
    metric_extensions: list[CatalogDeclarativeMetricExtension] | None = None
    visualization_objects: list[CatalogDeclarativeVisualizationObject] = field(factory=list)
    visualization_object_extensions: list[CatalogDeclarativeVisualizationObjectExtension] | None = None
    export_definitions: list[CatalogDeclarativeExportDefinition] = field(factory=list)
    memory_items: list[CatalogDeclarativeMemoryItem] = field(factory=list)
    parameters: list[CatalogDeclarativeParameter] = field(factory=list)
    documents: list[CatalogDeclarativePublisherDocument] = field(factory=list)
    document_templates: list[CatalogDeclarativePublisherDocumentTemplate] = field(factory=list)
    page_templates: list[CatalogDeclarativePublisherDocumentPageTemplate] = field(factory=list)

    @staticmethod
    def client_class() -> type[DeclarativeAnalyticsLayer]:
        return DeclarativeAnalyticsLayer

    @staticmethod
    def get_analytics_model_folder(workspace_folder: Path) -> Path:
        folder = workspace_folder / LAYOUT_ANALYTICS_MODEL_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_analytical_dashboards_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_ANALYTICAL_DASHBOARDS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_analytical_dashboard_extensions_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_ANALYTICAL_DASHBOARD_EXTENSIONS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_dashboard_plugins_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_DASHBOARD_PLUGINS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_filter_contexts_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_FILTER_CONTEXTS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_metrics_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_METRICS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_visualization_objects_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_VISUALIZATION_OBJECTS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_attribute_hierarchy_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / ATTRIBUTE_HIERARCHY_OBJECTS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_computed_attributes_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / COMPUTED_ATTRIBUTES_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_export_definition_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / EXPORT_DEFINITION_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_memory_item_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / MEMORY_ITEMS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_parameters_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / PARAMETERS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_documents_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_DOCUMENTS_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_document_templates_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_DOCUMENT_TEMPLATES_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def get_page_templates_folder(analytics_model_folder: Path) -> Path:
        folder = analytics_model_folder / LAYOUT_PAGE_TEMPLATES_DIR
        create_directory(folder)
        return folder

    @staticmethod
    def _store_extensions(folder: Path, extensions: Sequence[CatalogAnalyticsObjectBase] | None, sort: bool) -> None:
        """
        Writes the extension list as a folder with one file per extension, replacing whatever the folder held.

        None removes the folder. An empty list leaves it holding only a keep file: git does not track an empty
        folder, and the list must not come back from a clone as None.
        """
        if folder.exists():
            rmtree(folder)
        if extensions is None:
            return
        create_directory(folder)
        if not extensions:
            (folder / EMPTY_FOLDER_KEEP_FILE).touch()
        for extension in extensions:
            extension.store_to_disk(folder, sort=sort)

    @staticmethod
    def _load_extensions(folder: Path, extension_class: type[ExtensionT]) -> list[ExtensionT] | None:
        """Loads the extension list stored in the folder: None when the folder is missing, a list otherwise."""
        if not folder.is_dir():
            return None
        return [extension_class.load_from_disk(extension_file) for extension_file in get_sorted_yaml_files(folder)]

    def store_to_disk(self, workspace_folder: Path, sort: bool = False) -> None:
        analytics_model_folder = self.get_analytics_model_folder(workspace_folder)

        analytical_dashboards_folder = self.get_analytical_dashboards_folder(analytics_model_folder)
        analytical_dashboard_extensions_folder = self.get_analytical_dashboard_extensions_folder(analytics_model_folder)
        dashboard_plugins_folder = self.get_dashboard_plugins_folder(analytics_model_folder)
        filter_contexts_folder = self.get_filter_contexts_folder(analytics_model_folder)
        metrics_folder = self.get_metrics_folder(analytics_model_folder)
        visualization_objects_folder = self.get_visualization_objects_folder(analytics_model_folder)
        attribute_hierarchy_folder = self.get_attribute_hierarchy_folder(analytics_model_folder)
        computed_attributes_folder = self.get_computed_attributes_folder(analytics_model_folder)
        export_definition_folder = self.get_export_definition_folder(analytical_dashboards_folder)
        memory_item_folder = self.get_memory_item_folder(analytics_model_folder)
        parameters_folder = self.get_parameters_folder(analytics_model_folder)
        documents_folder = self.get_documents_folder(analytics_model_folder)
        document_templates_folder = self.get_document_templates_folder(analytics_model_folder)
        page_templates_folder = self.get_page_templates_folder(analytics_model_folder)

        for analytical_dashboard in self.analytical_dashboards:
            analytical_dashboard.store_to_disk(analytical_dashboards_folder, sort=sort)

        for analytical_dashboard_extension in self.analytical_dashboard_extensions:
            analytical_dashboard_extension.store_to_disk(analytical_dashboard_extensions_folder, sort=sort)

        for dashboard_plugin in self.dashboard_plugins:
            dashboard_plugin.store_to_disk(dashboard_plugins_folder, sort=sort)

        for filter_context in self.filter_contexts:
            filter_context.store_to_disk(filter_contexts_folder, sort=sort)

        for metric in self.metrics:
            metric.store_to_disk(metrics_folder, sort=sort)

        self._store_extensions(analytics_model_folder / LAYOUT_METRIC_EXTENSIONS_DIR, self.metric_extensions, sort)

        for visualization_object in self.visualization_objects:
            visualization_object.store_to_disk(visualization_objects_folder, sort=sort)

        self._store_extensions(
            analytics_model_folder / LAYOUT_VISUALIZATION_OBJECT_EXTENSIONS_DIR,
            self.visualization_object_extensions,
            sort,
        )

        for attribute_hierarchy in self.attribute_hierarchies:
            attribute_hierarchy.store_to_disk(attribute_hierarchy_folder, sort=sort)

        for computed_attribute in self.computed_attributes or []:
            computed_attribute.store_to_disk(computed_attributes_folder, sort=sort)

        self._store_extensions(
            analytics_model_folder / COMPUTED_ATTRIBUTE_EXTENSIONS_DIR, self.computed_attribute_extensions, sort
        )

        for export_definition in self.export_definitions:
            export_definition.store_to_disk(export_definition_folder, sort=sort)

        for memory_item in self.memory_items:
            memory_item.store_to_disk(memory_item_folder, sort=sort)

        for parameter in self.parameters:
            parameter.store_to_disk(parameters_folder, sort=sort)

        for document in self.documents:
            document.store_to_disk(documents_folder, sort=sort)

        for document_template in self.document_templates:
            document_template.store_to_disk(document_templates_folder, sort=sort)

        for page_template in self.page_templates:
            page_template.store_to_disk(page_templates_folder, sort=sort)

    @classmethod
    def load_from_disk(cls, workspace_folder: Path) -> CatalogDeclarativeAnalyticsLayer:
        analytics_model_folder = cls.get_analytics_model_folder(workspace_folder)
        analytical_dashboards_folder = cls.get_analytical_dashboards_folder(analytics_model_folder)
        analytical_dashboard_extensions_folder = cls.get_analytical_dashboard_extensions_folder(analytics_model_folder)
        dashboard_plugins_folder = cls.get_dashboard_plugins_folder(analytics_model_folder)
        filter_contexts_folder = cls.get_filter_contexts_folder(analytics_model_folder)
        metrics_folder = cls.get_metrics_folder(analytics_model_folder)
        visualization_objects_folder = cls.get_visualization_objects_folder(analytics_model_folder)
        attribute_hierarchy_folder = cls.get_attribute_hierarchy_folder(analytics_model_folder)
        computed_attributes_folder = cls.get_computed_attributes_folder(analytics_model_folder)
        export_definition_folder = cls.get_export_definition_folder(analytical_dashboards_folder)
        memory_item_folder = cls.get_memory_item_folder(analytics_model_folder)
        parameters_folder = cls.get_parameters_folder(analytics_model_folder)
        documents_folder = cls.get_documents_folder(analytics_model_folder)
        document_templates_folder = cls.get_document_templates_folder(analytics_model_folder)
        page_templates_folder = cls.get_page_templates_folder(analytics_model_folder)

        analytical_dashboard_files = get_sorted_yaml_files(analytical_dashboards_folder)
        analytical_dashboard_extension_files = get_sorted_yaml_files(analytical_dashboard_extensions_folder)
        dashboard_plugin_files = get_sorted_yaml_files(dashboard_plugins_folder)
        filter_context_files = get_sorted_yaml_files(filter_contexts_folder)
        metric_files = get_sorted_yaml_files(metrics_folder)
        visualization_object_files = get_sorted_yaml_files(visualization_objects_folder)
        attribute_hierarchy_files = get_sorted_yaml_files(attribute_hierarchy_folder)
        computed_attribute_files = get_sorted_yaml_files(computed_attributes_folder)
        export_definition_files = get_sorted_yaml_files(export_definition_folder)
        memory_item_files = get_sorted_yaml_files(memory_item_folder)
        parameter_files = get_sorted_yaml_files(parameters_folder)
        document_files = get_sorted_yaml_files(documents_folder)
        document_template_files = get_sorted_yaml_files(document_templates_folder)
        page_template_files = get_sorted_yaml_files(page_templates_folder)

        analytical_dashboards = [
            CatalogDeclarativeAnalyticalDashboard.load_from_disk(analytical_dashboard_file)
            for analytical_dashboard_file in analytical_dashboard_files
        ]
        analytical_dashboard_extensions = [
            CatalogDeclarativeAnalyticalDashboardExtension.load_from_disk(analytical_dashboard_extension_file)
            for analytical_dashboard_extension_file in analytical_dashboard_extension_files
        ]
        dashboard_plugins = [
            CatalogDeclarativeDashboardPlugin.load_from_disk(dashboard_plugin_file)
            for dashboard_plugin_file in dashboard_plugin_files
        ]
        filter_contexts = [
            CatalogDeclarativeFilterContext.load_from_disk(filter_context_file)
            for filter_context_file in filter_context_files
        ]
        metrics = [CatalogDeclarativeMetric.load_from_disk(metric_file) for metric_file in metric_files]
        metric_extensions = cls._load_extensions(
            analytics_model_folder / LAYOUT_METRIC_EXTENSIONS_DIR, CatalogDeclarativeMetricExtension
        )
        computed_attribute_extensions = cls._load_extensions(
            analytics_model_folder / COMPUTED_ATTRIBUTE_EXTENSIONS_DIR, CatalogDeclarativeComputedAttributeExtension
        )
        visualization_object_extensions = cls._load_extensions(
            analytics_model_folder / LAYOUT_VISUALIZATION_OBJECT_EXTENSIONS_DIR,
            CatalogDeclarativeVisualizationObjectExtension,
        )
        visualization_objects = [
            CatalogDeclarativeVisualizationObject.load_from_disk(visualization_object_file)
            for visualization_object_file in visualization_object_files
        ]
        attribute_hierarchy_objects = [
            CatalogDeclarativeAttributeHierarchy.load_from_disk(attribute_hierarchy_file)
            for attribute_hierarchy_file in attribute_hierarchy_files
        ]
        computed_attributes = [
            CatalogDeclarativeComputedAttribute.load_from_disk(computed_attribute_file)
            for computed_attribute_file in computed_attribute_files
        ]
        export_definitions = [
            CatalogDeclarativeExportDefinition.load_from_disk(export_definition_file)
            for export_definition_file in export_definition_files
        ]
        memory_items = [
            CatalogDeclarativeMemoryItem.load_from_disk(memory_item_file) for memory_item_file in memory_item_files
        ]
        parameters = [CatalogDeclarativeParameter.load_from_disk(parameter_file) for parameter_file in parameter_files]
        documents = [
            CatalogDeclarativePublisherDocument.load_from_disk(document_file) for document_file in document_files
        ]
        document_templates = [
            CatalogDeclarativePublisherDocumentTemplate.load_from_disk(document_template_file)
            for document_template_file in document_template_files
        ]
        page_templates = [
            CatalogDeclarativePublisherDocumentPageTemplate.load_from_disk(page_template_file)
            for page_template_file in page_template_files
        ]
        return cls(
            analytical_dashboards=analytical_dashboards,
            analytical_dashboard_extensions=analytical_dashboard_extensions,
            attribute_hierarchies=attribute_hierarchy_objects,
            computed_attributes=computed_attributes or None,
            computed_attribute_extensions=computed_attribute_extensions,
            dashboard_plugins=dashboard_plugins,
            filter_contexts=filter_contexts,
            metrics=metrics,
            metric_extensions=metric_extensions,
            visualization_objects=visualization_objects,
            visualization_object_extensions=visualization_object_extensions,
            export_definitions=export_definitions,
            memory_items=memory_items,
            parameters=parameters,
            documents=documents,
            document_templates=document_templates,
            page_templates=page_templates,
        )


@define(kw_only=True)
class CatalogDeclarativeAnalyticalDashboard(CatalogAnalyticsBase):
    permissions: (
        list[
            Union[
                CatalogDeclarativeDashboardPermissionsForAssignee, CatalogDeclarativeDashboardPermissionsForAssigneeRule
            ]
        ]
        | None
    ) = None

    @staticmethod
    def client_class() -> type[DeclarativeAnalyticalDashboard]:
        return DeclarativeAnalyticalDashboard

    @staticmethod
    def structure_permissions(
        v: dict[str, Any], _: Any
    ) -> Union[
        CatalogDeclarativeDashboardPermissionsForAssignee, CatalogDeclarativeDashboardPermissionsForAssigneeRule
    ]:
        if v.get("assignee") is not None:
            return structure(v, CatalogDeclarativeDashboardPermissionsForAssignee)
        else:
            return structure(v, CatalogDeclarativeDashboardPermissionsForAssigneeRule)


global_converter.register_structure_hook(
    Union[CatalogDeclarativeDashboardPermissionsForAssignee, CatalogDeclarativeDashboardPermissionsForAssigneeRule],
    CatalogDeclarativeAnalyticalDashboard.structure_permissions,
)


@define(kw_only=True)
class CatalogDeclarativeDashboardPlugin(CatalogAnalyticsBase):
    @staticmethod
    def client_class() -> type[DeclarativeDashboardPlugin]:
        return DeclarativeDashboardPlugin


@define(kw_only=True)
class CatalogDeclarativeAnalyticalDashboardExtension(CatalogAnalyticsObjectBase):
    permissions: list[
        Union[CatalogDeclarativeDashboardPermissionsForAssignee, CatalogDeclarativeDashboardPermissionsForAssigneeRule]
    ]

    @staticmethod
    def client_class() -> type[DeclarativeAnalyticalDashboardExtension]:
        return DeclarativeAnalyticalDashboardExtension


@define(kw_only=True)
class CatalogDeclarativeFilterContext(CatalogAnalyticsBase):
    @staticmethod
    def client_class() -> type[DeclarativeFilterContext]:
        return DeclarativeFilterContext


@define(kw_only=True)
class CatalogDeclarativeMetric(CatalogAnalyticsBase):
    is_hidden_from_kda: bool | None = None
    # None and an empty list are different requests; the default must stay None.
    permissions: list[CatalogDeclarativeMetricPermission] | None = None

    @staticmethod
    def client_class() -> type[DeclarativeMetric]:
        return DeclarativeMetric

    @staticmethod
    def structure_permissions(v: dict[str, Any], _: Any) -> CatalogDeclarativeMetricPermission:
        if v.get("assignee") is not None:
            return structure(v, CatalogDeclarativeMetricPermissionsForAssignee)
        else:
            return structure(v, CatalogDeclarativeMetricPermissionsForAssigneeRule)


global_converter.register_structure_hook(
    CatalogDeclarativeMetricPermission,
    CatalogDeclarativeMetric.structure_permissions,
)


@define(kw_only=True)
class CatalogDeclarativeMetricExtension(CatalogAnalyticsObjectBase):
    permissions: list[CatalogDeclarativeMetricPermission]

    @staticmethod
    def client_class() -> type[DeclarativeMetricExtension]:
        return DeclarativeMetricExtension


@define(kw_only=True)
class CatalogDeclarativeVisualizationObject(CatalogAnalyticsBase):
    # None and an empty list are different requests; the default must stay None.
    permissions: list[CatalogDeclarativeVisualizationObjectPermission] | None = None

    @staticmethod
    def client_class() -> type[DeclarativeVisualizationObject]:
        return DeclarativeVisualizationObject

    @staticmethod
    def structure_permissions(v: dict[str, Any], _: Any) -> CatalogDeclarativeVisualizationObjectPermission:
        if v.get("assignee") is not None:
            return structure(v, CatalogDeclarativeVisualizationObjectPermissionsForAssignee)
        else:
            return structure(v, CatalogDeclarativeVisualizationObjectPermissionsForAssigneeRule)


global_converter.register_structure_hook(
    CatalogDeclarativeVisualizationObjectPermission,
    CatalogDeclarativeVisualizationObject.structure_permissions,
)


@define(kw_only=True)
class CatalogDeclarativeVisualizationObjectExtension(CatalogAnalyticsObjectBase):
    permissions: list[CatalogDeclarativeVisualizationObjectPermission]

    @staticmethod
    def client_class() -> type[DeclarativeVisualizationObjectExtension]:
        return DeclarativeVisualizationObjectExtension


@define(kw_only=True)
class CatalogDeclarativeAttributeHierarchy(CatalogAnalyticsBase):
    @staticmethod
    def client_class() -> type[DeclarativeAttributeHierarchy]:
        return DeclarativeAttributeHierarchy


@define(kw_only=True)
class CatalogDeclarativeComputedAttributeContent(Base):
    maql: str
    format: str | None = None
    metric_type: str | None = None

    @staticmethod
    def client_class() -> type[DeclarativeComputedAttributeContent]:
        return DeclarativeComputedAttributeContent


@define(kw_only=True)
class CatalogDeclarativeComputedAttribute(CatalogAnalyticsBaseMeta):
    title: str
    content: CatalogDeclarativeComputedAttributeContent
    description: str | None = None
    tags: list[str] | None = None
    data_type: str | None = None
    locale: str | None = None
    value_type: str | None = None
    is_hidden: bool | None = None
    is_nullable: bool | None = None
    null_value: str | None = None
    # None and an empty list are different requests; the default must stay None.
    permissions: list[CatalogDeclarativeComputedAttributePermission] | None = None

    @staticmethod
    def client_class() -> type[DeclarativeComputedAttribute]:
        return DeclarativeComputedAttribute

    @staticmethod
    def structure_permissions(v: dict[str, Any], _: Any) -> CatalogDeclarativeComputedAttributePermission:
        if v.get("assignee") is not None:
            return structure(v, CatalogDeclarativeComputedAttributePermissionsForAssignee)
        else:
            return structure(v, CatalogDeclarativeComputedAttributePermissionsForAssigneeRule)


global_converter.register_structure_hook(
    CatalogDeclarativeComputedAttributePermission,
    CatalogDeclarativeComputedAttribute.structure_permissions,
)


@define(kw_only=True)
class CatalogDeclarativeComputedAttributeExtension(CatalogAnalyticsObjectBase):
    permissions: list[CatalogDeclarativeComputedAttributePermission]

    @staticmethod
    def client_class() -> type[DeclarativeComputedAttributeExtension]:
        return DeclarativeComputedAttributeExtension


@define(kw_only=True)
class CatalogDeclarativeMemoryItem(CatalogAnalyticsBaseMeta):
    instruction: str
    strategy: str
    title: str
    tags: list[str] | None = None
    description: str | None = None
    is_disabled: bool | None = None
    keywords: list[str] | None = None

    @staticmethod
    def client_class() -> type[DeclarativeMemoryItem]:
        return DeclarativeMemoryItem


@define(kw_only=True)
class CatalogDeclarativeParameter(CatalogAnalyticsBase):
    @staticmethod
    def client_class() -> type[DeclarativeParameter]:
        return DeclarativeParameter


@define(kw_only=True)
class CatalogAbsolutePublisherDocumentPeriod(Base):
    """A document period between two calendar dates, both inclusive, given as ISO dates (``2026-01-31``)."""

    type: str = field(default="absolute", init=False)
    from_: str
    to: str
    # Required by the API but single-valued; the generated client defaults it the same way, and the code form omits it.
    granularity: str = "GDC.time.date"

    @staticmethod
    def client_class() -> builtins.type[AbsolutePublisherDocumentPeriod]:
        return AbsolutePublisherDocumentPeriod


@define(kw_only=True)
class CatalogRelativePublisherDocumentPeriod(Base):
    """A document period in units of ``granularity`` relative to the current one (``from_=-1, to=0``)."""

    type: str = field(default="relative", init=False)
    from_: int
    to: int
    granularity: str

    @staticmethod
    def client_class() -> builtins.type[RelativePublisherDocumentPeriod]:
        return RelativePublisherDocumentPeriod


CatalogPublisherDocumentPeriod = Union[CatalogAbsolutePublisherDocumentPeriod, CatalogRelativePublisherDocumentPeriod]


@define(kw_only=True)
class CatalogDeclarativePublisherDocument(CatalogAnalyticsBaseMeta):
    title: str
    content: dict[str, Any]
    period: CatalogPublisherDocumentPeriod
    version: str
    description: str | None = None
    tags: list[str] | None = None

    @staticmethod
    def client_class() -> type[DeclarativePublisherDocument]:
        return DeclarativePublisherDocument

    @staticmethod
    def structure_period(v: dict[str, Any], _: Any) -> CatalogPublisherDocumentPeriod:
        period = dict(v)
        for key in ("_from", "from"):
            if key in period:
                period["from_"] = period.pop(key)
        period_type = period.get("type")
        if period_type == "absolute":
            return structure(period, CatalogAbsolutePublisherDocumentPeriod)
        if period_type == "relative":
            return structure(period, CatalogRelativePublisherDocumentPeriod)
        raise ValueError(f"Unknown publisher document period type {period_type!r}, expected 'absolute' or 'relative'.")


global_converter.register_structure_hook(
    CatalogPublisherDocumentPeriod,
    CatalogDeclarativePublisherDocument.structure_period,
)


@define(kw_only=True)
class CatalogDeclarativePublisherDocumentTemplate(CatalogAnalyticsBaseMeta):
    title: str
    content: dict[str, Any]
    version: str
    description: str | None = None
    tags: list[str] | None = None

    @staticmethod
    def client_class() -> type[DeclarativePublisherDocumentTemplate]:
        return DeclarativePublisherDocumentTemplate


@define(kw_only=True)
class CatalogDeclarativePublisherDocumentPageTemplate(CatalogAnalyticsBaseMeta):
    title: str
    content: dict[str, Any]
    version: str
    description: str | None = None
    tags: list[str] | None = None

    @staticmethod
    def client_class() -> type[DeclarativePublisherDocumentPageTemplate]:
        return DeclarativePublisherDocumentPageTemplate
