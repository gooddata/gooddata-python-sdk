# (C) 2026 GoodData Corporation
from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from gooddata_sdk.catalog.workspace.aac import load_aac_workspace_from_disk, store_aac_workspace_to_disk
from gooddata_sdk.catalog.workspace.declarative_model.workspace.workspace import CatalogDeclarativeWorkspaceModel
from gooddata_sdk.utils import read_layout_from_file

_FIXTURES_DIR = Path(__file__).parent / "aac_tests"

_AUTHOR = {
    "createdBy": {"id": "admin", "type": "user"},
    "createdAt": "2026-11-02 10:00",
    "modifiedBy": {"id": "admin", "type": "user"},
    "modifiedAt": "2026-11-02 11:00",
}
_TEXT = {"type": "text", "id": "t1", "markdown": "Hello"}
_PAGES = [{"id": "p1", "kind": "content", "layout": {"type": "row", "children": [_TEXT]}}]
_DOCUMENT = {
    "id": "doc_1",
    "title": "Doc 1",
    "description": "Monthly",
    "tags": ["finance"],
    "version": "2",
    "period": {"type": "relative", "granularity": "GDC.time.month", "from": -1, "to": 0},
    "content": {"locale": "en-US", "pages": _PAGES, "futureField": {"nested": [1, {"deep": True}]}},
    **_AUTHOR,
}
_DOCUMENT_TEMPLATE = {
    "id": "tpl_1",
    "title": "Tpl 1",
    "description": "Base",
    "tags": ["finance"],
    "version": "2",
    "content": {"locale": "en-US", "pages": _PAGES},
}
_PAGE_TEMPLATE = {
    "id": "pt_1",
    "title": "Page 1",
    "description": "Cover",
    "tags": ["finance"],
    "version": "2",
    "content": {"layout": _TEXT},
}
_METRIC = {"id": "m1", "title": "Metric 1", "content": {"format": "#,##0", "maql": "SELECT 1"}}
_LAYOUT_KEYS = ("documents", "documentTemplates", "pageTemplates")


def _document_with_refs(version: str, display_form: dict[str, Any], visualization: dict[str, Any]) -> dict[str, Any]:
    widget = {"type": "visualization", "id": "w1", "visualization": visualization}
    attribute_filter = {
        "displayForm": display_form,
        "negativeSelection": True,
        "selectionMode": "multi",
        "attributeElements": {"uris": []},
        "localIdentifier": "document_filter_brand_name",
        "title": "Brand",
    }
    return {
        **_DOCUMENT,
        "version": version,
        "content": {
            "locale": "en-US",
            "filters": [{"attributeFilter": attribute_filter}],
            "pages": [{"id": "p1", "kind": "content", "layout": {"type": "row", "children": [widget]}}],
        },
    }


_DOCUMENT_REFS_V2 = _document_with_refs(
    "2",
    {"identifier": "brand.name", "type": "displayForm"},
    {"identifier": "revenue_by_month", "type": "insight"},
)
_DOCUMENT_REFS_V3 = _document_with_refs(
    "3",
    {"identifier": {"id": "brand.name", "type": "label"}},
    {"identifier": {"id": "revenue_by_month", "type": "visualizationObject"}},
)


def _publisher_objects_with_refs(document: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    template = {**_DOCUMENT_TEMPLATE, "version": document["version"], "content": document["content"]}
    widget = document["content"]["pages"][0]["layout"]["children"][0]
    page_template = {
        **_PAGE_TEMPLATE,
        "version": document["version"],
        "content": {"layout": widget, "notes": "2026-01-01 10:00", "pageSize": "widescreen"},
    }
    return {"documents": [document], "documentTemplates": [template], "pageTemplates": [page_template]}


def _without_author(obj: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in obj.items() if key not in _AUTHOR}


def _model(analytics: dict[str, Any]) -> CatalogDeclarativeWorkspaceModel:
    return CatalogDeclarativeWorkspaceModel.from_dict({"analytics": analytics})


def _publisher_model() -> CatalogDeclarativeWorkspaceModel:
    return _model(
        {"documents": [_DOCUMENT], "documentTemplates": [_DOCUMENT_TEMPLATE], "pageTemplates": [_PAGE_TEMPLATE]}
    )


def _reloaded_analytics(tmp_path: Path) -> dict[str, Any]:
    return load_aac_workspace_from_disk(tmp_path).to_dict(camel_case=True).get("analytics", {})


def test_store_writes_one_file_per_object(tmp_path: Path) -> None:
    store_aac_workspace_to_disk(_publisher_model(), tmp_path)
    common_keys = {"type", "id", "version", "title", "description", "tags", "content"}

    for path, aac_type, keys in (
        (tmp_path / "documents" / "doc_1.yaml", "document", common_keys | {"period"}),
        (tmp_path / "documentTemplates" / "tpl_1.yaml", "document_template", common_keys),
        (tmp_path / "pageTemplates" / "pt_1.yaml", "page_template", common_keys),
    ):
        assert path.is_file()
        aac = read_layout_from_file(path)
        assert aac["type"] == aac_type
        assert aac["version"] == "2"
        assert set(aac) == keys


def test_objects_round_trip_through_aac(tmp_path: Path) -> None:
    store_aac_workspace_to_disk(_publisher_model(), tmp_path)

    analytics = _reloaded_analytics(tmp_path)

    assert {key: analytics.get(key) for key in _LAYOUT_KEYS} == {
        "documents": [{**_without_author(_DOCUMENT), "version": "3"}],
        "documentTemplates": [{**_DOCUMENT_TEMPLATE, "version": "3"}],
        "pageTemplates": [{**_PAGE_TEMPLATE, "version": "3"}],
    }


@pytest.mark.parametrize("document", [_DOCUMENT_REFS_V2, _DOCUMENT_REFS_V3], ids=["version_2", "version_3"])
def test_document_with_refs_survives_the_declarative_model(document: dict[str, Any]) -> None:
    objects = _publisher_objects_with_refs(document)

    analytics = _model(objects).to_api().to_dict(camel_case=True)["analytics"]

    for key in _LAYOUT_KEYS:
        assert analytics[key][0]["content"] == objects[key][0]["content"]


def test_version_3_document_converts_to_yaml_and_back(tmp_path: Path) -> None:
    version_2, version_3 = tmp_path / "version_2", tmp_path / "version_3"
    store_aac_workspace_to_disk(_model(_publisher_objects_with_refs(_DOCUMENT_REFS_V2)), version_2)
    store_aac_workspace_to_disk(_model(_publisher_objects_with_refs(_DOCUMENT_REFS_V3)), version_3)

    files = sorted(path.relative_to(version_3) for path in version_3.rglob("*.yaml"))
    assert len(files) == len(_LAYOUT_KEYS)
    assert files == sorted(path.relative_to(version_2) for path in version_2.rglob("*.yaml"))
    for file in files:
        assert (version_2 / file).read_bytes() == (version_3 / file).read_bytes()
    expected = {**_publisher_objects_with_refs(_DOCUMENT_REFS_V3), "documents": [_without_author(_DOCUMENT_REFS_V3)]}
    analytics = _reloaded_analytics(version_2)
    assert {key: analytics.get(key) for key in _LAYOUT_KEYS} == expected


def test_absolute_period_round_trips(tmp_path: Path) -> None:
    document = {**_DOCUMENT, "period": {"type": "absolute", "from": "2026-01-01", "to": "2026-01-31"}}
    store_aac_workspace_to_disk(_model({"documents": [document]}), tmp_path)

    period = _reloaded_analytics(tmp_path)["documents"][0]["period"]

    assert {key: period[key] for key in ("type", "from", "to")} == {
        "type": "absolute",
        "from": date(2026, 1, 1),
        "to": date(2026, 1, 31),
    }


def test_load_fixture_folders_beside_visualisations(tmp_path: Path) -> None:
    for subdir in ("datasets", "metrics", "visualisations", "documents", "documentTemplates", "pageTemplates"):
        shutil.copytree(_FIXTURES_DIR / subdir, tmp_path / subdir)

    model_dict = load_aac_workspace_from_disk(tmp_path).to_dict(camel_case=True)
    ldm = model_dict.get("ldm", {})
    analytics = model_dict.get("analytics", {})

    assert [obj["id"] for obj in analytics.get("documents", [])] == ["doc_1"]
    assert [obj["id"] for obj in analytics.get("documentTemplates", [])] == ["tpl_1"]
    assert [obj["id"] for obj in analytics.get("pageTemplates", [])] == ["pt_1"]
    assert len(ldm.get("datasets", [])) == 2
    assert len(analytics.get("metrics", [])) == 1
    assert len(analytics.get("visualizationObjects", [])) == 2


def test_workspace_without_documents_stores_as_today(tmp_path: Path) -> None:
    store_aac_workspace_to_disk(_model({"metrics": [_METRIC]}), tmp_path)

    for subdir in _LAYOUT_KEYS:
        assert not (tmp_path / subdir).exists()
    assert (tmp_path / "metrics" / "m1.yaml").is_file()

    analytics = _reloaded_analytics(tmp_path)
    for key in _LAYOUT_KEYS:
        assert not analytics.get(key)
    assert [metric["id"] for metric in analytics["metrics"]] == ["m1"]


@pytest.mark.parametrize(
    ("layout_key", "obj", "aac_type"),
    [
        ("documents", _DOCUMENT, "document"),
        ("documentTemplates", _DOCUMENT_TEMPLATE, "document_template"),
        ("pageTemplates", _PAGE_TEMPLATE, "page_template"),
    ],
)
def test_store_refuses_object_of_unknown_version(
    tmp_path: Path, layout_key: str, obj: dict[str, Any], aac_type: str
) -> None:
    model = _model({"metrics": [_METRIC], layout_key: [{**obj, "version": "1"}]})
    obj_id = obj["id"]

    with pytest.raises(ValueError, match=rf'{aac_type} "{obj_id}" \(version "1"\)'):
        store_aac_workspace_to_disk(model, tmp_path)

    assert list(tmp_path.rglob("*.yaml")) == []


@pytest.mark.parametrize("version", ["2", "3"])
def test_store_names_refused_template(tmp_path: Path, version: str) -> None:
    template = {**_DOCUMENT_TEMPLATE, "version": version, "content": {"locale": "en-US"}}
    model = _model({"documentTemplates": [template]})

    with pytest.raises(ValueError, match=rf'document_template "tpl_1" \(version "{version}"\)'):
        store_aac_workspace_to_disk(model, tmp_path)


@pytest.mark.parametrize("version", ["1", "3"])
def test_load_refuses_non_v2_file(tmp_path: Path, version: str) -> None:
    fixture = (_FIXTURES_DIR / "documents" / "doc_1.yaml").read_text(encoding="utf-8")
    (tmp_path / "documents").mkdir()
    (tmp_path / "documents" / "doc_1.yaml").write_text(
        fixture.replace('version: "2"', f'version: "{version}"'), encoding="utf-8"
    )

    with pytest.raises(ValueError, match=rf'document "doc_1" \(version "{version}"\)'):
        load_aac_workspace_from_disk(tmp_path)
