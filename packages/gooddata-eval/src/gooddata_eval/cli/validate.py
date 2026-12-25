# (C) 2026 GoodData Corporation
"""`gd-eval validate`: check every item of a dataset without running it."""

import json
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from gooddata_eval.core.dataset.langfuse_source import _item_from_raw, fetch_raw_items
from gooddata_eval.core.dataset.local import dataset_files, load_dataset_file
from gooddata_eval.core.models import DatasetItem
from gooddata_eval.core.validation import known_kinds, validate_item

_EXIT_OK = 0
_EXIT_INVALID = 1


@dataclass
class ItemCheck:
    """What the check says about one item; `reason` is None for a valid one."""

    id: str | None  # None when the file could not be read as an item
    file: str | None  # None for a Langfuse item
    test_kind: str | None
    valid: bool
    reason: str | None

    def line(self) -> str:
        # One line per item, so an id or a file name is not printed with its line breaks.
        item_id, file = (" ".join((text or "").split()) for text in (self.id, self.file))
        name = item_id or file or "(no id)"
        if self.valid:
            return f"OK       {name} ({self.test_kind})"
        where = f" ({file})" if item_id and file else ""
        return f"INVALID  {name}{where}: {self.reason}"


def _check(load: Callable[[], DatasetItem], *, item_id: str | None = None, file: str | None = None) -> ItemCheck:
    """Load and validate one item, so that a broken one does not stop the ones after it."""
    test_kind = None
    try:
        item = load()
        item_id, test_kind = item.id, item.test_kind or None
        validate_item(item)
    except (ValueError, OSError) as exc:
        # One line per item: a pydantic error spans several.
        return ItemCheck(item_id, file, test_kind, valid=False, reason=" ".join(str(exc).split()))
    return ItemCheck(item_id, file, test_kind, valid=True, reason=None)


def _check_folder(folder: Path) -> Iterator[ItemCheck]:
    for path in dataset_files(folder):
        yield _check(lambda path=path: load_dataset_file(path), file=path.name)


def _check_langfuse(name: str, kind: str | None) -> Iterator[ItemCheck]:
    raw_items = fetch_raw_items(name)
    if not raw_items:
        raise ValueError(f"Langfuse dataset '{name}' exists but contains no items.")

    def load(raw: dict) -> DatasetItem:
        # A blank kind is resolved like any other default, so an item that implies its kind keeps it.
        item = _item_from_raw(raw, dataset_name=name, test_kind=kind or "")
        if not item.test_kind.strip():
            raise ValueError("the item neither states nor implies a test_kind; pass --kind")
        return item

    for raw in raw_items:
        yield _check(lambda raw=raw: load(raw), item_id=str(raw["id"]))


def run_validate(folder: str | None, langfuse_dataset: str | None, *, kind: str | None, as_json: bool) -> int:
    """Check every item, print the results and return the exit code.

    Raises:
        FileNotFoundError: The folder does not exist.
        ValueError: The dataset holds no items, `kind` is unknown, or it is given for a folder.
        RuntimeError: Missing Langfuse credentials, or the dataset is not found.
    """
    if folder is not None:
        if kind is not None:
            # Refused rather than ignored: a dataset file always states its own test_kind.
            raise ValueError("--kind applies only to --langfuse-dataset")
        checks = list(_check_folder(Path(folder)))
    else:
        assert langfuse_dataset is not None  # argparse requires one of the two
        if kind is not None and kind not in known_kinds():
            raise ValueError(f"unknown --kind {kind!r}; known: {sorted(known_kinds())}")
        checks = list(_check_langfuse(langfuse_dataset, kind))
    invalid = sum(not check.valid for check in checks)
    if as_json:
        print(json.dumps({"items": [asdict(check) for check in checks]}, indent=2, ensure_ascii=False))
    else:
        for check in checks:
            print(check.line())
        print(f"{len(checks)} item(s), {invalid} invalid")
    return _EXIT_INVALID if invalid else _EXIT_OK
