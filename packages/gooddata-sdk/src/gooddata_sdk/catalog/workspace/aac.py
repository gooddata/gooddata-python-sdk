# (C) 2026 GoodData Corporation
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from gooddata_code_convertors import (
    ConversionError,
    declarative_attribute_hierarchy_to_yaml,
    declarative_computed_attribute_to_yaml,
    declarative_dashboard_to_yaml,
    declarative_dataset_to_yaml,
    declarative_date_instance_to_yaml,
    declarative_metric_to_yaml,
    declarative_parameter_to_yaml,
    declarative_plugin_to_yaml,
    declarative_publisher_document_template_to_yaml_v2,
    declarative_publisher_document_to_yaml_v2,
    declarative_publisher_page_template_to_yaml_v2,
    declarative_visualisation_to_yaml,
    yaml_attribute_hierarchy_to_declarative,
    yaml_computed_attribute_to_declarative,
    yaml_dashboard_to_declarative,
    yaml_dataset_to_declarative,
    yaml_date_dataset_to_declarative,
    yaml_metric_to_declarative,
    yaml_parameter_to_declarative,
    yaml_plugin_to_declarative,
    yaml_publisher_document_template_to_declarative_v2,
    yaml_publisher_document_to_declarative_v2,
    yaml_publisher_page_template_to_declarative_v2,
    yaml_visualisation_to_declarative,
)

from gooddata_sdk.catalog.workspace.declarative_model.workspace.workspace import CatalogDeclarativeWorkspaceModel
from gooddata_sdk.utils import read_layout_from_file

# AAC types that map to visualization objects (all go through yaml_visualisation_to_declarative)
_VISUALIZATION_TYPES = frozenset(
    {
        "bar_chart",
        "column_chart",
        "line_chart",
        "area_chart",
        "pie_chart",
        "donut_chart",
        "scatter_chart",
        "bubble_chart",
        "heatmap_chart",
        "treemap_chart",
        "bullet_chart",
        "funnel_chart",
        "pyramid_chart",
        "waterfall_chart",
        "sankey_chart",
        "dependency_wheel_chart",
        "combo_chart",
        "headline_chart",
        "geo_chart",
        "geo_area_chart",
        "repeater_chart",
        "table",
    }
)

# All known AAC type values
_ALL_AAC_TYPES = (
    frozenset(
        {
            "dataset",
            "date",
            "metric",
            "dashboard",
            "plugin",
            "attribute_hierarchy",
            "parameter",
            "computed_attribute",
            "document",
            "document_template",
            "page_template",
        }
    )
    | _VISUALIZATION_TYPES
)

# Types that are "dataset-like" for the entities array
_DATASET_TYPES = frozenset({"dataset", "date"})


# ---------------------------------------------------------------------------
# Entities list builder (needed for cross-reference resolution)
# ---------------------------------------------------------------------------


def _build_entities(aac_objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the entities array expected by convertor functions.

    Some convertor functions (dataset, visualization, dashboard) need access to
    all objects for cross-reference resolution (e.g., dataset references).
    """
    return [
        {
            "id": obj["id"],
            "type": obj["type"],
            "path": f"{obj['id']}.yaml",
            "data": obj,
        }
        for obj in aac_objects
    ]


# ---------------------------------------------------------------------------
# Convertor refusal errors (documents, document templates, page templates)
# ---------------------------------------------------------------------------


def _convert(
    convert: Callable[[dict[str, Any]], dict[str, Any]],
    aac_type: str,
    obj: dict[str, Any],
    direction: Literal["read", "write"],
) -> dict[str, Any]:
    """Run a convertor on one object and name the object when the convertor refuses it.

    Args:
        convert: The gooddata-code-convertors function to apply to obj.
        aac_type: The AAC type of obj, used to name it in the error.
        obj: The AAC dict when reading from code, the declarative dict when writing as code.
        direction: "read" for AAC to declarative on load, "write" for declarative to AAC on store.

    Raises:
        ValueError: The convertor refused obj.
    """
    try:
        return convert(obj)
    except ConversionError as e:
        name = f'{aac_type} "{obj.get("id")}" (version "{obj.get("version")}")'
        action = f"read {name} from code" if direction == "read" else f"write {name} as code"
        raise ValueError(f"Cannot {action}: {e}") from e


# ---------------------------------------------------------------------------
# Individual object conversions: AAC dict → Declarative dict
# ---------------------------------------------------------------------------


def aac_dataset_to_declarative(
    aac: dict[str, Any],
    entities: list[dict[str, Any]] | None = None,
    data_source_id: str | None = None,
) -> dict[str, Any]:
    """Convert an AAC dataset dict to declarative format.

    Args:
        aac: The AAC dataset dict (parsed YAML).
        entities: Optional list of all AAC objects for cross-reference resolution.
        data_source_id: Optional data source ID for table-based datasets.
    """
    ent = entities if entities is not None else _build_entities([aac])
    args: list[Any] = [ent, aac]
    if data_source_id is not None:
        args.append(data_source_id)
    return yaml_dataset_to_declarative(*args)


def aac_date_dataset_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC date dataset dict to declarative format."""
    return yaml_date_dataset_to_declarative(aac)


def aac_metric_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC metric dict to declarative format."""
    return yaml_metric_to_declarative(aac)


def aac_visualization_to_declarative(
    aac: dict[str, Any],
    entities: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert an AAC visualization dict to declarative format.

    Args:
        aac: The AAC visualization dict (parsed YAML).
        entities: Optional list of all AAC objects for cross-reference resolution.
    """
    ent = entities if entities is not None else _build_entities([aac])
    return yaml_visualisation_to_declarative(ent, aac)


def aac_dashboard_to_declarative(
    aac: dict[str, Any],
    entities: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert an AAC dashboard dict to declarative format.

    Args:
        aac: The AAC dashboard dict (parsed YAML).
        entities: Optional list of all AAC objects for cross-reference resolution.
    """
    ent = entities if entities is not None else _build_entities([aac])
    return yaml_dashboard_to_declarative(ent, aac)


def aac_parameter_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC parameter dict to declarative format."""
    return yaml_parameter_to_declarative(aac)


def aac_plugin_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC plugin dict to declarative format."""
    return yaml_plugin_to_declarative(aac)


def aac_attribute_hierarchy_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC attribute hierarchy dict to declarative format."""
    return yaml_attribute_hierarchy_to_declarative(aac)


def aac_computed_attribute_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC computed attribute dict to declarative format."""
    return yaml_computed_attribute_to_declarative(aac)


def aac_document_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC document dict to declarative format, at version "3".

    Raises:
        ValueError: The convertor refused the document, for example because its AAC version is not "2".
    """
    return _convert(yaml_publisher_document_to_declarative_v2, "document", aac, "read")


def aac_document_template_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC document template dict to declarative format, at version "3".

    Raises:
        ValueError: The convertor refused the document template, for example because its AAC version is not "2".
    """
    return _convert(yaml_publisher_document_template_to_declarative_v2, "document_template", aac, "read")


def aac_page_template_to_declarative(aac: dict[str, Any]) -> dict[str, Any]:
    """Convert an AAC page template dict to declarative format, at version "3".

    Raises:
        ValueError: The convertor refused the page template, for example because its AAC version is not "2".
    """
    return _convert(yaml_publisher_page_template_to_declarative_v2, "page_template", aac, "read")


# ---------------------------------------------------------------------------
# Individual object conversions: Declarative dict → AAC dict
# Returns {"json": dict, "content": str}
# ---------------------------------------------------------------------------


def declarative_dataset_to_aac(
    declarative: dict[str, Any],
    profile: dict[str, Any] | None = None,
    tables_map: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Convert a declarative dataset dict to AAC format.

    Args:
        declarative: The declarative dataset dict.
        profile: Optional profile dict with host, token, workspace_id, data_source.
        tables_map: Optional mapping of data source ID to list of table definitions.
    """
    p = profile if profile is not None else {}
    t = tables_map if tables_map is not None else {}
    return declarative_dataset_to_yaml(declarative, p, t)


def declarative_date_instance_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative date instance dict to AAC format."""
    return declarative_date_instance_to_yaml(declarative)


def declarative_metric_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative metric dict to AAC format."""
    return declarative_metric_to_yaml(declarative)


def declarative_visualization_to_aac(
    declarative: dict[str, Any],
    entities: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert a declarative visualization dict to AAC format.

    Args:
        declarative: The declarative visualization dict.
        entities: Optional entities list for cross-reference resolution.
    """
    ent = entities if entities is not None else []
    return declarative_visualisation_to_yaml(ent, declarative)


def declarative_dashboard_to_aac(
    declarative: dict[str, Any],
    entities: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert a declarative dashboard dict to AAC format.

    Args:
        declarative: The declarative dashboard dict.
        entities: Optional entities list for cross-reference resolution.
    """
    ent = entities if entities is not None else []
    return declarative_dashboard_to_yaml(ent, declarative)


def declarative_parameter_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative parameter dict to AAC format."""
    return declarative_parameter_to_yaml(declarative)


def declarative_plugin_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative plugin dict to AAC format."""
    return declarative_plugin_to_yaml(declarative)


def declarative_attribute_hierarchy_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative attribute hierarchy dict to AAC format."""
    return declarative_attribute_hierarchy_to_yaml(declarative)


def declarative_computed_attribute_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative computed attribute dict to AAC format."""
    return declarative_computed_attribute_to_yaml(declarative)


def declarative_document_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative document dict to AAC format.

    The AAC form carries no author fields (createdBy, createdAt, modifiedBy, modifiedAt).

    A version "2" document and its version "3" equivalent write the same AAC, at AAC version "2".

    Raises:
        ValueError: The convertor refused the document, for example because its version is neither "2" nor "3".
    """
    return _convert(declarative_publisher_document_to_yaml_v2, "document", declarative, "write")


def declarative_document_template_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative document template dict to AAC format.

    A version "2" document template and its version "3" equivalent write the same AAC, at AAC version "2".

    Raises:
        ValueError: The convertor refused the document template, for example because its version is neither "2" nor "3".
    """
    return _convert(declarative_publisher_document_template_to_yaml_v2, "document_template", declarative, "write")


def declarative_page_template_to_aac(declarative: dict[str, Any]) -> dict[str, Any]:
    """Convert a declarative page template dict to AAC format.

    A version "2" page template and its version "3" equivalent write the same AAC, at AAC version "2".

    Raises:
        ValueError: The convertor refused the page template, for example because its version is neither "2" nor "3".
    """
    return _convert(declarative_publisher_page_template_to_yaml_v2, "page_template", declarative, "write")


# ---------------------------------------------------------------------------
# Format detection
# ---------------------------------------------------------------------------


def detect_yaml_format(path: Path) -> Literal["aac", "declarative"]:
    """Detect whether a directory contains AAC or declarative YAMLs.

    AAC files have a top-level 'type' field (dataset, metric, line_chart, etc.)
    and live as flat files or in typed subdirectories (datasets/, metrics/, etc.).

    Declarative files follow a nested folder structure with
    workspaces/<id>/ldm/ and workspaces/<id>/analytics_model/.
    """
    # Check for declarative structure markers
    if (path / "workspaces").is_dir() or (path / "ldm").is_dir() or (path / "analytics_model").is_dir():
        return "declarative"

    # Check for AAC markers: typed subdirectories
    aac_subdirs = {
        "datasets",
        "metrics",
        "visualisations",
        "dashboards",
        "plugins",
        "attributeHierarchies",
        "parameters",
        "computedAttributes",
        "documents",
        "documentTemplates",
        "pageTemplates",
    }
    for subdir in aac_subdirs:
        if (path / subdir).is_dir():
            return "aac"

    # Check YAML files for top-level 'type' field
    for yaml_file in path.glob("*.yaml"):
        content = read_layout_from_file(yaml_file)
        if isinstance(content, dict) and content.get("type") in _ALL_AAC_TYPES:
            return "aac"
        break  # Only check the first file

    return "declarative"


# ---------------------------------------------------------------------------
# Workspace-level: load AAC from disk → CatalogDeclarativeWorkspaceModel
# ---------------------------------------------------------------------------


def _collect_aac_yaml_files(source_dir: Path) -> list[Path]:
    """Collect all AAC YAML files from source_dir (flat and typed subdirs)."""
    files: list[Path] = []

    # Flat YAML files in source_dir root
    files.extend(sorted(source_dir.glob("*.yaml")))
    files.extend(sorted(source_dir.glob("*.yml")))

    # Typed subdirectories used by gd CLI
    for subdir in sorted(source_dir.iterdir()):
        if subdir.is_dir() and subdir.name not in {
            "data_sources",
            "users",
            "user_groups",
            "workspaces_data_filters",
            "workspaces",
        }:
            files.extend(sorted(subdir.rglob("*.yaml")))
            files.extend(sorted(subdir.rglob("*.yml")))

    return files


def load_aac_workspace_from_disk(
    source_dir: Path,
    data_source_id: str | None = None,
) -> CatalogDeclarativeWorkspaceModel:
    """Load AAC YAML files from source_dir and return a declarative workspace model.

    Reads all .yaml/.yml files, detects object type from the 'type' field,
    converts each to declarative format, and assembles into a
    CatalogDeclarativeWorkspaceModel.

    Args:
        source_dir: Path to directory containing AAC YAML files.
        data_source_id: Optional data source ID for table-based datasets.
    """
    # First pass: read all AAC objects and build entities list
    aac_objects: list[dict[str, Any]] = []
    for yaml_file in _collect_aac_yaml_files(source_dir):
        content = read_layout_from_file(yaml_file)
        if isinstance(content, dict) and "type" in content:
            aac_objects.append(content)

    entities = _build_entities(aac_objects)

    # Second pass: convert each object
    datasets: list[dict[str, Any]] = []
    date_instances: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    visualization_objects: list[dict[str, Any]] = []
    analytical_dashboards: list[dict[str, Any]] = []
    dashboard_plugins: list[dict[str, Any]] = []
    attribute_hierarchies: list[dict[str, Any]] = []
    parameters: list[dict[str, Any]] = []
    computed_attributes: list[dict[str, Any]] = []
    documents: list[dict[str, Any]] = []
    document_templates: list[dict[str, Any]] = []
    page_templates: list[dict[str, Any]] = []

    for aac in aac_objects:
        aac_type = aac.get("type")

        match aac_type:
            case "dataset":
                datasets.append(aac_dataset_to_declarative(aac, entities, data_source_id))
            case "date":
                date_instances.append(aac_date_dataset_to_declarative(aac))
            case "metric":
                metrics.append(aac_metric_to_declarative(aac))
            case "dashboard":
                result = aac_dashboard_to_declarative(aac, entities)
                # Dashboard convertor may return dashboard + filterContext
                if isinstance(result, dict) and "dashboard" in result:
                    analytical_dashboards.append(result["dashboard"])
                else:
                    analytical_dashboards.append(result)
            case "plugin":
                dashboard_plugins.append(aac_plugin_to_declarative(aac))
            case "attribute_hierarchy":
                attribute_hierarchies.append(aac_attribute_hierarchy_to_declarative(aac))
            case "parameter":
                parameters.append(aac_parameter_to_declarative(aac))
            case "computed_attribute":
                computed_attributes.append(aac_computed_attribute_to_declarative(aac))
            case "document":
                documents.append(aac_document_to_declarative(aac))
            case "document_template":
                document_templates.append(aac_document_template_to_declarative(aac))
            case "page_template":
                page_templates.append(aac_page_template_to_declarative(aac))
            case vis_type if vis_type in _VISUALIZATION_TYPES:
                visualization_objects.append(aac_visualization_to_declarative(aac, entities))

    workspace_model_dict: dict[str, Any] = {}

    ldm: dict[str, Any] = {}
    if datasets:
        ldm["datasets"] = datasets
    if date_instances:
        ldm["dateInstances"] = date_instances
    if ldm:
        workspace_model_dict["ldm"] = ldm

    analytics: dict[str, Any] = {}
    if metrics:
        analytics["metrics"] = metrics
    if visualization_objects:
        analytics["visualizationObjects"] = visualization_objects
    if analytical_dashboards:
        analytics["analyticalDashboards"] = analytical_dashboards
    if dashboard_plugins:
        analytics["dashboardPlugins"] = dashboard_plugins
    if attribute_hierarchies:
        analytics["attributeHierarchyObjects"] = attribute_hierarchies
    if parameters:
        analytics["parameters"] = parameters
    if computed_attributes:
        analytics["computedAttributes"] = computed_attributes
    if documents:
        analytics["documents"] = documents
    if document_templates:
        analytics["documentTemplates"] = document_templates
    if page_templates:
        analytics["pageTemplates"] = page_templates
    if analytics:
        workspace_model_dict["analytics"] = analytics

    return CatalogDeclarativeWorkspaceModel.from_dict(workspace_model_dict)


# ---------------------------------------------------------------------------
# Workspace-level: CatalogDeclarativeWorkspaceModel → AAC files on disk
# ---------------------------------------------------------------------------


def _write_aac_file(source_dir: Path, subdir: str, obj_id: str, content: str) -> None:
    """Write a single AAC YAML file to disk."""
    target_dir = source_dir / subdir
    target_dir.mkdir(parents=True, exist_ok=True)
    target_file = target_dir / f"{obj_id}.yaml"
    target_file.write_text(content, encoding="utf-8")


def store_aac_workspace_to_disk(model: CatalogDeclarativeWorkspaceModel, source_dir: Path) -> None:
    """Convert a declarative workspace model to AAC YAML files and write to disk.

    Creates typed subdirectories (datasets/, metrics/, visualisations/, dashboards/,
    plugins/, attributeHierarchies/, parameters/, computedAttributes/, documents/, documentTemplates/, pageTemplates/)
    under source_dir.

    Raises:
        ValueError: The convertor refused a document, document template or page template.
            Nothing is written in that case.
    """
    model_dict = model.to_dict(camel_case=True)

    ldm = model_dict.get("ldm", {})
    analytics = model_dict.get("analytics", {})

    documents = [(d["id"], declarative_document_to_aac(d)) for d in analytics.get("documents", [])]
    document_templates = [
        (t["id"], declarative_document_template_to_aac(t)) for t in analytics.get("documentTemplates", [])
    ]
    page_templates = [(p["id"], declarative_page_template_to_aac(p)) for p in analytics.get("pageTemplates", [])]

    source_dir.mkdir(parents=True, exist_ok=True)

    for dataset in ldm.get("datasets", []):
        result = declarative_dataset_to_aac(dataset)
        _write_aac_file(source_dir, "datasets", dataset["id"], result["content"])

    for date_instance in ldm.get("dateInstances", []):
        result = declarative_date_instance_to_aac(date_instance)
        _write_aac_file(source_dir, "datasets", date_instance["id"], result["content"])

    for metric in analytics.get("metrics", []):
        result = declarative_metric_to_aac(metric)
        _write_aac_file(source_dir, "metrics", metric["id"], result["content"])

    for vis in analytics.get("visualizationObjects", []):
        result = declarative_visualization_to_aac(vis)
        _write_aac_file(source_dir, "visualisations", vis["id"], result["content"])

    for dashboard in analytics.get("analyticalDashboards", []):
        result = declarative_dashboard_to_aac(dashboard)
        _write_aac_file(source_dir, "dashboards", dashboard["id"], result["content"])

    for plugin in analytics.get("dashboardPlugins", []):
        result = declarative_plugin_to_aac(plugin)
        _write_aac_file(source_dir, "plugins", plugin["id"], result["content"])

    for hierarchy in analytics.get("attributeHierarchyObjects", []):
        result = declarative_attribute_hierarchy_to_aac(hierarchy)
        _write_aac_file(source_dir, "attributeHierarchies", hierarchy["id"], result["content"])

    for parameter in analytics.get("parameters", []):
        result = declarative_parameter_to_aac(parameter)
        _write_aac_file(source_dir, "parameters", parameter["id"], result["content"])

    # The layout omits computedAttributes when a workspace has none, so the key may be missing.
    for computed_attribute in analytics.get("computedAttributes") or []:
        result = declarative_computed_attribute_to_aac(computed_attribute)
        _write_aac_file(source_dir, "computedAttributes", computed_attribute["id"], result["content"])

    for document_id, result in documents:
        _write_aac_file(source_dir, "documents", document_id, result["content"])

    for template_id, result in document_templates:
        _write_aac_file(source_dir, "documentTemplates", template_id, result["content"])

    for page_template_id, result in page_templates:
        _write_aac_file(source_dir, "pageTemplates", page_template_id, result["content"])
