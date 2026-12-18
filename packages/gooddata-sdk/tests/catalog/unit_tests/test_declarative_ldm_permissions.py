# (C) 2026 GoodData Corporation
"""Unit test: fact, attribute and label permissions survive the declarative round trip."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from gooddata_sdk.catalog.identifier import CatalogAssigneeIdentifier
from gooddata_sdk.catalog.permission.declarative_model.permission import (
    CatalogDeclarativeAttributePermissionsForAssignee,
    CatalogDeclarativeAttributePermissionsForAssigneeRule,
    CatalogDeclarativeFactPermissionsForAssignee,
    CatalogDeclarativeFactPermissionsForAssigneeRule,
    CatalogDeclarativeLabelPermissionsForAssignee,
    CatalogDeclarativeLabelPermissionsForAssigneeRule,
)
from gooddata_sdk.catalog.rule import CatalogAssigneeRule
from gooddata_sdk.catalog.workspace.declarative_model.workspace.logical_model.ldm import (
    EMPTY_FOLDER_KEEP_FILE,
    LAYOUT_LDM_DIR,
    CatalogDeclarativeLdm,
    CatalogDeclarativeModel,
)
from gooddata_sdk.catalog.workspace.declarative_model.workspace.logical_model.object_extensions.object_extension import (  # noqa: E501
    LAYOUT_ATTRIBUTE_EXTENSIONS_DIR,
    LAYOUT_FACT_EXTENSIONS_DIR,
    LAYOUT_LABEL_EXTENSIONS_DIR,
)

_FOR_USER: dict[str, Any] = {"name": "VIEW", "assignee": {"id": "demo2", "type": "user"}}
_FOR_GROUP: dict[str, Any] = {"name": "EDIT", "assignee": {"id": "demoGroup", "type": "userGroup"}}
_FOR_RULE: dict[str, Any] = {"name": "SHARE", "assigneeRule": {"type": "allWorkspaceUsers"}}
_PERMISSIONS: list[dict[str, Any]] = [_FOR_USER, _FOR_GROUP, _FOR_RULE]

_OBJECTS = pytest.mark.parametrize(
    ("kind", "assignee_class", "rule_class"),
    [
        ("fact", CatalogDeclarativeFactPermissionsForAssignee, CatalogDeclarativeFactPermissionsForAssigneeRule),
        (
            "attribute",
            CatalogDeclarativeAttributePermissionsForAssignee,
            CatalogDeclarativeAttributePermissionsForAssigneeRule,
        ),
        ("label", CatalogDeclarativeLabelPermissionsForAssignee, CatalogDeclarativeLabelPermissionsForAssigneeRule),
    ],
    ids=["fact", "attribute", "label"],
)
_EXTENSIONS = pytest.mark.parametrize(
    ("ldm_key", "folder"),
    [
        ("factExtensions", LAYOUT_FACT_EXTENSIONS_DIR),
        ("attributeExtensions", LAYOUT_ATTRIBUTE_EXTENSIONS_DIR),
        ("labelExtensions", LAYOUT_LABEL_EXTENSIONS_DIR),
    ],
    ids=["fact", "attribute", "label"],
)


def _ldm(kind: str, extra: dict[str, Any]) -> dict[str, Any]:
    """A model of one dataset in which only the fact, the attribute or the label carries `extra`."""

    def with_extra(target: str, obj: dict[str, Any]) -> dict[str, Any]:
        return {**obj, **extra} if target == kind else obj

    label = with_extra("label", {"id": "customer_name.email", "title": "Email", "sourceColumn": "email"})
    attribute = with_extra(
        "attribute", {"id": "customer_name", "title": "Customer", "sourceColumn": "name", "labels": [label]}
    )
    fact = with_extra("fact", {"id": "price", "title": "Price", "sourceColumn": "price"})
    dataset = {
        "id": "orders",
        "title": "Orders",
        "grain": [],
        "references": [],
        "attributes": [attribute],
        "facts": [fact],
    }
    return {"datasets": [dataset]}


def _object(ldm: Any, kind: str) -> Any:
    dataset = ldm["datasets"][0] if isinstance(ldm, dict) else ldm.datasets[0]
    if isinstance(ldm, dict):
        attribute = dataset["attributes"][0]
        return {"fact": dataset["facts"][0], "attribute": attribute, "label": attribute["labels"][0]}[kind]
    attribute = dataset.attributes[0]
    return {"fact": dataset.facts[0], "attribute": attribute, "label": attribute.labels[0]}[kind]


def _extensions(ldm: CatalogDeclarativeLdm, ldm_key: str) -> list[Any] | None:
    return {
        "factExtensions": ldm.fact_extensions,
        "attributeExtensions": ldm.attribute_extensions,
        "labelExtensions": ldm.label_extensions,
    }[ldm_key]


@_OBJECTS
def test_permissions_survive_round_trip(tmp_path: Path, kind: str, assignee_class: type, rule_class: type) -> None:
    ldm = CatalogDeclarativeLdm.from_dict(_ldm(kind, {"permissions": _PERMISSIONS}))

    permissions = _object(ldm, kind).permissions
    assert [type(permission) for permission in permissions] == [assignee_class, assignee_class, rule_class]

    ldm.store_to_disk(tmp_path)
    reloaded = CatalogDeclarativeLdm.load_from_disk(tmp_path)

    assert reloaded == ldm
    assert _object(reloaded.to_api().to_dict(camel_case=True), kind)["permissions"] == _PERMISSIONS


@_OBJECTS
@pytest.mark.parametrize(
    ("extra", "expected"),
    [({}, None), ({"permissions": None}, None), ({"permissions": []}, [])],
    ids=["absent", "null", "empty"],
)
def test_absent_permissions_stay_absent_and_empty_stay_empty(
    tmp_path: Path,
    kind: str,
    assignee_class: type,
    rule_class: type,
    extra: dict[str, Any],
    expected: list[Any] | None,
) -> None:
    ldm = CatalogDeclarativeLdm.from_dict(_ldm(kind, extra))

    ldm.store_to_disk(tmp_path)
    reloaded = CatalogDeclarativeLdm.load_from_disk(tmp_path)

    assert _object(reloaded, kind).permissions == expected
    sent = _object(reloaded.to_api().to_dict(camel_case=True), kind)
    assert sent.get("permissions", None) == expected
    assert ("permissions" in sent) == (expected is not None)


@_OBJECTS
def test_permissions_reach_the_model_payload(kind: str, assignee_class: type, rule_class: type) -> None:
    model = CatalogDeclarativeModel.from_dict({"ldm": _ldm(kind, {"permissions": _PERMISSIONS})})

    sent = model.to_api().to_dict(camel_case=True)["ldm"]
    assert _object(sent, kind)["permissions"] == _PERMISSIONS


@_OBJECTS
def test_unknown_permission_name_is_rejected(kind: str, assignee_class: type, rule_class: type) -> None:
    with pytest.raises(ValueError, match="Allowed values for attribute name"):
        assignee_class(name="MANAGE", assignee=CatalogAssigneeIdentifier(id="demo2", type="user"))
    with pytest.raises(ValueError, match="Allowed values for attribute name"):
        rule_class(name="MANAGE", assignee_rule=CatalogAssigneeRule(type="allWorkspaceUsers"))


@_EXTENSIONS
def test_extensions_survive_round_trip(tmp_path: Path, ldm_key: str, folder: str) -> None:
    declared = [{"id": "open", "permissions": []}, {"id": "restricted", "permissions": _PERMISSIONS}]
    ldm = CatalogDeclarativeLdm.from_dict({ldm_key: declared})

    ldm.store_to_disk(tmp_path)
    reloaded = CatalogDeclarativeLdm.load_from_disk(tmp_path)

    assert reloaded == ldm
    assert reloaded.to_api().to_dict(camel_case=True)[ldm_key] == declared


@_EXTENSIONS
@pytest.mark.parametrize("declared", [None, []], ids=["absent", "empty"])
def test_absent_extensions_stay_absent_and_empty_stay_empty(
    tmp_path: Path, ldm_key: str, folder: str, declared: list[Any] | None
) -> None:
    ldm = CatalogDeclarativeLdm.from_dict({} if declared is None else {ldm_key: declared})
    assert ldm.to_api().to_dict(camel_case=True).get(ldm_key) == declared

    ldm.store_to_disk(tmp_path)
    reloaded = CatalogDeclarativeLdm.load_from_disk(tmp_path)

    assert _extensions(reloaded, ldm_key) == declared
    assert reloaded.to_api().to_dict(camel_case=True).get(ldm_key) == declared


@_EXTENSIONS
def test_empty_extension_list_is_stored_as_a_folder_git_keeps(tmp_path: Path, ldm_key: str, folder: str) -> None:
    CatalogDeclarativeLdm.from_dict({ldm_key: []}).store_to_disk(tmp_path)

    extensions_folder = tmp_path / LAYOUT_LDM_DIR / folder
    assert [path.name for path in extensions_folder.iterdir()] == [EMPTY_FOLDER_KEEP_FILE]


@_EXTENSIONS
def test_absent_extension_list_has_no_folder(tmp_path: Path, ldm_key: str, folder: str) -> None:
    CatalogDeclarativeLdm.from_dict({}).store_to_disk(tmp_path)

    assert not (tmp_path / LAYOUT_LDM_DIR / folder).exists()


@_EXTENSIONS
@pytest.mark.parametrize(
    "declared",
    [None, [], [{"id": "kept", "permissions": [_FOR_RULE]}]],
    ids=["absent", "empty", "other-extension"],
)
def test_store_drops_extension_files_of_an_earlier_store(
    tmp_path: Path, ldm_key: str, folder: str, declared: list[dict[str, Any]] | None
) -> None:
    stale = [{"id": "stale", "permissions": _PERMISSIONS}]
    CatalogDeclarativeLdm.from_dict({ldm_key: stale}).store_to_disk(tmp_path)

    CatalogDeclarativeLdm.from_dict({} if declared is None else {ldm_key: declared}).store_to_disk(tmp_path)

    reloaded = CatalogDeclarativeLdm.load_from_disk(tmp_path)
    assert reloaded.to_api().to_dict(camel_case=True).get(ldm_key) == declared


@_EXTENSIONS
@pytest.mark.parametrize("content", ["", "- id: listed\n"], ids=["empty", "sequence"])
def test_extension_file_without_a_mapping_is_rejected(tmp_path: Path, ldm_key: str, folder: str, content: str) -> None:
    extensions_folder = tmp_path / LAYOUT_LDM_DIR / folder
    extensions_folder.mkdir(parents=True)
    (extensions_folder / "broken.yaml").write_text(content)

    with pytest.raises(ValueError, match="does not hold a mapping"):
        CatalogDeclarativeLdm.load_from_disk(tmp_path)
