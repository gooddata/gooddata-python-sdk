# (C) 2026 GoodData Corporation
"""Load a dataset from a flat folder of one-JSON-per-question files."""

from pathlib import Path

import meteorjson

from gooddata_eval.core.models import DatasetItem


def dataset_files(folder: Path) -> list[Path]:
    """The `*.json` files of `folder`, sorted by name.

    Raises:
        FileNotFoundError: The folder does not exist.
        ValueError: The folder contains no `.json` files.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise FileNotFoundError(f"Dataset folder not found: {folder}")

    json_files = sorted(folder.glob("*.json"))
    if not json_files:
        raise ValueError(f"Dataset folder contains no .json files: {folder}")
    return json_files


def load_dataset_file(path: Path) -> DatasetItem:
    """Read one dataset file.

    Raises:
        ValueError: The file is not valid JSON, or not a dataset item.
    """
    try:
        raw = meteorjson.loads(path.read_bytes())
    except meteorjson.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in dataset file {path}: {e}") from e
    return DatasetItem.model_validate(raw)


def load_local_dataset(folder: Path) -> list[DatasetItem]:
    """Read every `*.json` file in `folder` into a DatasetItem.

    Args:
        folder: Directory containing one JSON file per question.

    Returns:
        Parsed dataset items, sorted by file name for stable ordering.

    Raises:
        FileNotFoundError: The folder does not exist.
        ValueError: The folder contains no `.json` files, or a file is invalid.
    """
    return [load_dataset_file(path) for path in dataset_files(folder)]
