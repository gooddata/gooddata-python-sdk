# (C) 2026 GoodData Corporation
from __future__ import annotations

from pathlib import Path
from typing import TypeVar

from attrs import define
from gooddata_api_client.model.declarative_attribute_extension import DeclarativeAttributeExtension
from gooddata_api_client.model.declarative_fact_extension import DeclarativeFactExtension
from gooddata_api_client.model.declarative_label_extension import DeclarativeLabelExtension

from gooddata_sdk.catalog.base import Base
from gooddata_sdk.catalog.workspace.declarative_model.workspace.logical_model.dataset.dataset import (
    CatalogDeclarativeAttributePermission,
    CatalogDeclarativeFactPermission,
    CatalogDeclarativeLabelPermission,
)
from gooddata_sdk.utils import read_layout_from_file, write_layout_to_file

LAYOUT_FACT_EXTENSIONS_DIR = "fact_extensions"
LAYOUT_ATTRIBUTE_EXTENSIONS_DIR = "attribute_extensions"
LAYOUT_LABEL_EXTENSIONS_DIR = "label_extensions"

T = TypeVar("T", bound="CatalogDeclarativeLdmObjectExtension")


@define(kw_only=True)
class CatalogDeclarativeLdmObjectExtension(Base):
    """The permissions a workspace sets on a fact, attribute or label it inherits from a parent workspace."""

    id: str

    def store_to_disk(self, extensions_folder: Path, sort: bool = False) -> None:
        """Writes the extension to `<id>.yaml` in the folder.

        Args:
            extensions_folder: An existing folder that holds the extensions of one object type.
            sort: Whether to sort the keys of the written file.
        """
        extension_file = extensions_folder / f"{self.id}.yaml"
        write_layout_to_file(extension_file, self.to_api().to_dict(camel_case=True), sort=sort)

    @classmethod
    def load_from_disk(cls: type[T], extension_file: Path) -> T:
        """Loads the extension from a file that `store_to_disk` wrote.

        Args:
            extension_file: A YAML file holding a mapping with `id` and `permissions`.

        Returns:
            The extension.

        Raises:
            ValueError: The file does not hold a mapping.
        """
        layout = read_layout_from_file(extension_file)
        if not isinstance(layout, dict):
            raise ValueError(f"File [{extension_file}] does not hold a mapping.")
        return cls.from_dict(layout, camel_case=True)


@define(kw_only=True)
class CatalogDeclarativeFactExtension(CatalogDeclarativeLdmObjectExtension):
    """The permissions a workspace sets on a fact it inherits from a parent workspace."""

    permissions: list[CatalogDeclarativeFactPermission]

    @staticmethod
    def client_class() -> type[DeclarativeFactExtension]:
        return DeclarativeFactExtension


@define(kw_only=True)
class CatalogDeclarativeAttributeExtension(CatalogDeclarativeLdmObjectExtension):
    """The permissions a workspace sets on an attribute it inherits from a parent workspace."""

    permissions: list[CatalogDeclarativeAttributePermission]

    @staticmethod
    def client_class() -> type[DeclarativeAttributeExtension]:
        return DeclarativeAttributeExtension


@define(kw_only=True)
class CatalogDeclarativeLabelExtension(CatalogDeclarativeLdmObjectExtension):
    """The permissions a workspace sets on a label it inherits from a parent workspace."""

    permissions: list[CatalogDeclarativeLabelPermission]

    @staticmethod
    def client_class() -> type[DeclarativeLabelExtension]:
        return DeclarativeLabelExtension
