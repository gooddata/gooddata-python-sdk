# (C) 2026 GoodData Corporation
"""Load a dataset from Langfuse via the REST API.

Uses httpx (already a base dependency) instead of the Langfuse Python SDK so the
integration works on all Python versions, including 3.14, where the Langfuse SDK's
Pydantic-v1 shims break at import time.

Credentials are read from the standard Langfuse environment variables:
  LANGFUSE_PUBLIC_KEY   — your public key (pk-lf-...)
  LANGFUSE_SECRET_KEY   — your secret key (sk-lf-...)
  LANGFUSE_BASE_URL     — base URL, e.g. https://us.cloud.langfuse.com (preferred)
  LANGFUSE_HOST         — base URL, legacy alias for LANGFUSE_BASE_URL
"""

from collections.abc import Collection, Mapping
from typing import Any, TypeGuard, TypeVar, cast

import httpx
from pydantic import ValidationError

from gooddata_eval.core.langfuse._env import make_http_client
from gooddata_eval.core.models import (
    AgenticSummaryInput,
    AgentSwitcherInput,
    CatalogInput,
    DatasetItem,
    MemoryInput,
    SemanticSearchInput,
    SummaryInput,
    TakeawayInput,
)

_PAGE_SIZE = 100

_T = TypeVar("_T")


class DatasetItemNotFoundError(LookupError):
    """Named item ids were asked for and the dataset does not have them.

    Raised rather than silently returning the ids that did exist: asking for twelve items
    and evaluating nine, with nothing said, reads downstream as a pass-rate change.
    """

    def __init__(self, dataset_name: str, missing: Collection[str]) -> None:
        self.dataset_name = dataset_name
        self.missing = sorted(missing)
        super().__init__(f"Langfuse dataset {dataset_name!r} has no item(s) with id: {', '.join(self.missing)}")


def _make_client() -> httpx.Client:
    """Build an httpx client with Langfuse basic-auth headers."""
    return make_http_client(timeout=30)


def _question_from_input(raw_input: Any) -> str:
    if isinstance(raw_input, str):
        return raw_input
    if isinstance(raw_input, dict):
        for key in ("question", "query"):
            if isinstance(raw_input.get(key), str):
                return raw_input[key]
    raise ValueError(f"Unsupported Langfuse item input shape: {raw_input!r}")


def _is_message_list(raw_input: object) -> TypeGuard[list[str]]:
    return isinstance(raw_input, list) and bool(raw_input) and all(isinstance(m, str) for m in raw_input)


def _conversation_fixture(
    item_id: str, dataset_name: str, messages: list[str], expected_output: Any, user_context: dict | None
) -> dict[str, Any]:
    """The fixture of a conversation item whose input lists one message per turn.

    The turns are the expected output itself, one definition per message, or a whole fixture whose
    turns repeat the messages. `id` and `dataset_name` are those of the Langfuse item. A `user_context`
    of the fixture is left out when it is null or repeats the item's own.

    Raises:
        ValueError: The turns are missing, or do not match the messages.
    """
    fixture: dict[str, Any] = {}
    turns = expected_output
    if isinstance(expected_output, dict):
        fixture = expected_output.get("fixture") or expected_output
        turns = fixture.get("turns") if isinstance(fixture, dict) else None
    where = f"Langfuse item {item_id!r}"
    if not isinstance(turns, list) or not all(isinstance(turn, dict) for turn in turns):
        raise ValueError(f"{where}: the input lists messages, so expected_output must hold a list of turns")
    if len(turns) != len(messages):
        raise ValueError(
            f"{where}: the input has {len(messages)} message(s), but expected_output has {len(turns)} turn(s)"
        )
    if not fixture:
        turns = [{"message": message, **turn} for message, turn in zip(messages, turns, strict=True)]
    for number, (message, turn) in enumerate(zip(messages, turns, strict=True), start=1):
        if turn.get("message") != message:
            raise ValueError(
                f"{where}: message {number} of the input is {message!r}, but its turn has {turn.get('message')!r}"
            )
    if fixture.get("user_context") in (None, user_context):
        fixture = {key: value for key, value in fixture.items() if key != "user_context"}
    skills = [turn["expected_skill"] for turn in turns if isinstance(turn.get("expected_skill"), str)]
    return {
        **fixture,
        "id": item_id,
        "dataset_name": dataset_name,
        "expected_skills": fixture.get("expected_skills") or list(dict.fromkeys(skills)),
        "turns": turns,
    }


def _first_of(wanted: type[_T], key: str, *sources: Any) -> _T | None:
    """First source that is a dict carrying a `wanted` value under `key`, in priority order.

    Langfuse items have no dedicated field for any of the things we look up this way, so
    each one is accepted from whichever of the item's objects carries it.
    """
    for source in sources:
        if isinstance(source, dict):
            value = source.get(key)
            if isinstance(value, wanted):
                return value
    return None


def _summary_input_from_raw(raw: dict, expected_output: Any) -> SummaryInput | None:
    """Locate a dashboard_summary item's `summary_input`.

    Raises:
        ValueError: The value found is not a valid `summary_input` object; the message names the item.
    """
    for source in (raw.get("input"), raw.get("metadata"), expected_output):
        if not isinstance(source, dict) or source.get("summary_input") is None:
            continue
        found = source["summary_input"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: summary_input must be a JSON object, got {type(found).__name__}"
            )
        try:
            return SummaryInput.model_validate(found)
        except ValidationError as e:
            raise ValueError(f"Langfuse item {raw.get('id')!r}: invalid summary_input: {e}") from e
    return None


def _agentic_summary_input_from_raw(raw: dict) -> AgenticSummaryInput | None:
    """Locate an agentic_summary item's `agentic_summary_input`, from the item input or its metadata.

    Raises:
        ValueError: The value found is not a valid `agentic_summary_input` object.
    """
    candidate = None
    for source in (raw.get("input"), raw.get("metadata")):
        if not isinstance(source, dict) or source.get("agentic_summary_input") is None:
            continue
        candidate = source["agentic_summary_input"]
        if not isinstance(candidate, dict):
            raise ValueError(
                f"Item {raw.get('id')!r}: agentic_summary_input must be a JSON object, got {type(candidate).__name__}"
            )
        break
    if candidate is None:
        return None
    try:
        return AgenticSummaryInput.model_validate(candidate)
    except ValidationError as exc:
        raise ValueError(f"Item {raw.get('id')!r} has an invalid `agentic_summary_input`: {exc}") from exc


def _catalog_input_from_raw(raw: dict, expected_output: Any) -> CatalogInput | None:
    """Locate a catalog_metadata item's `catalog_input`.

    Raises:
        ValueError: The value found is not a valid `catalog_input` object.
    """
    for source in (raw.get("input"), raw.get("metadata"), expected_output):
        if not isinstance(source, dict) or source.get("catalog_input") is None:
            continue
        found = source["catalog_input"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: catalog_input must be a JSON object, got {type(found).__name__}"
            )
        try:
            return CatalogInput.model_validate(found)
        except ValidationError as e:
            raise ValueError(f"Langfuse item {raw.get('id')!r}: invalid catalog_input: {e}") from e
    return None


def _semantic_search_input_from_raw(raw: dict, expected_output: Any) -> SemanticSearchInput | None:
    """Locate a semantic_search item's `semantic_search_input`, in `input` or else `metadata`.

    Not in `expectedOutput`, which holds only the checks: a block found there raises instead of
    being skipped, since skipping it would run the item as the CLI's --kind.

    Raises:
        ValueError: The block is in `expectedOutput`, or the value found is not a valid
            `semantic_search_input` object.
    """
    if isinstance(expected_output, dict) and "semantic_search_input" in expected_output:
        raise ValueError(
            f"Langfuse item {raw.get('id')!r}: semantic_search_input belongs in the item's input or metadata, "
            "not expectedOutput"
        )
    for source in (raw.get("input"), raw.get("metadata")):
        if not isinstance(source, dict) or source.get("semantic_search_input") is None:
            continue
        found = source["semantic_search_input"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: semantic_search_input must be a JSON object, "
                f"got {type(found).__name__}"
            )
        try:
            return SemanticSearchInput.model_validate(found)
        except ValidationError as e:
            raise ValueError(f"Langfuse item {raw.get('id')!r}: invalid semantic_search_input: {e}") from e
    return None


def _takeaway_input_from_raw(raw: dict, expected_output: Any) -> TakeawayInput | None:
    """Locate a document_takeaway item's `takeaway_input`.

    A value that is not an object raises rather than being skipped: skipping it would
    drop the item back to the CLI's --kind and judge it as something it was not written as.
    """
    for source in (raw.get("input"), raw.get("metadata"), expected_output):
        if not isinstance(source, dict) or source.get("takeaway_input") is None:
            continue
        found = source["takeaway_input"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: takeaway_input must be a JSON object, got {type(found).__name__}"
            )
        try:
            return TakeawayInput.model_validate(found)
        except ValidationError as e:
            raise ValueError(f"Langfuse item {raw.get('id')!r}: invalid takeaway_input: {e}") from e
    return None


def _agent_switcher_input_from_raw(raw: dict, expected_output: Any) -> AgentSwitcherInput | None:
    """Locate an agentic_agent_switcher item's `agent_switcher_input`, the same way as `takeaway_input`.

    Raises:
        ValueError: The value found is not a valid `agent_switcher_input` object.
    """
    for source in (raw.get("input"), raw.get("metadata"), expected_output):
        if not isinstance(source, dict) or source.get("agent_switcher_input") is None:
            continue
        found = source["agent_switcher_input"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: agent_switcher_input must be a JSON object, "
                f"got {type(found).__name__}"
            )
        try:
            return AgentSwitcherInput.model_validate(found)
        except ValidationError as e:
            raise ValueError(f"Langfuse item {raw.get('id')!r}: invalid agent_switcher_input: {e}") from e
    return None


def _memory_input_from_raw(raw: dict, expected_output: Any) -> MemoryInput | None:
    """Locate an agentic_memory item's `memory_input`, the same way as `agent_switcher_input`.

    Raises:
        ValueError: The value found is not a valid `memory_input` object.
    """
    for source in (raw.get("input"), raw.get("metadata"), expected_output):
        if not isinstance(source, dict) or source.get("memory_input") is None:
            continue
        found = source["memory_input"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: memory_input must be a JSON object, got {type(found).__name__}"
            )
        try:
            return MemoryInput.model_validate(found)
        except ValidationError as e:
            raise ValueError(f"Langfuse item {raw.get('id')!r}: invalid memory_input: {e}") from e
    return None


def _user_context_from_raw(raw: dict) -> dict[str, Any] | None:
    """Locate an item's `user_context` -- relayed verbatim as the chat request's `userContext`.

    Like `summary_input`, Langfuse has no dedicated field for it, so accept it from the
    item input object or the item metadata. An item carrying an attachment (a WIDGET or
    VIEW descriptor) is meaningless without it: it degrades into a bare question the
    agent has no way to answer, and then fails for a reason that has nothing to do with
    what the item was written to test. So this has to survive the round trip, and a
    value that is not an object raises rather than being skipped, for the same reason.
    """
    for source in (raw.get("input"), raw.get("metadata")):
        if not isinstance(source, dict) or source.get("user_context") is None:
            continue
        found = source["user_context"]
        if not isinstance(found, dict):
            raise ValueError(
                f"Langfuse item {raw.get('id')!r}: user_context must be a JSON object, got {type(found).__name__}"
            )
        return cast("dict[str, Any]", found)
    return None


def _infer_test_kind(expected_output: object, default: str, metadata: object = None) -> str:
    """Resolve test_kind: an explicit declaration first, then expected_output's structure.

    Precedence: `expectedOutput.test_kind`, then `metadata.test_kind`, then the shape of
    expected_output, then `default` (the CLI's --kind). Both explicit forms beat
    structural inference. Metadata matters because an item judged by a natural-language
    rubric has a plain *string* expectedOutput, which gives the structure checks below
    nothing to read -- metadata is the only place such a dataset can carry its own kind.
    """
    eo: dict[str, Any] | None = cast("dict[str, Any]", expected_output) if isinstance(expected_output, dict) else None
    # An explicit declaration wins over structure, expected_output ahead of metadata.
    # A blank declaration is not a declaration: "" would beat both the structural checks
    # below and the CLI default, and the item would be skipped as an unsupported kind.
    # Checked one source at a time so a blank expectedOutput.test_kind does not hide a real
    # metadata.test_kind behind it.
    for source in (eo, metadata):
        declared = _first_of(str, "test_kind", source)
        if declared and declared.strip():
            return declared.strip()
    if eo is None:
        return default
    # {"visualization": {...}} or {"visualization": [...]} → production agentic vis
    if eo.get("visualization") is not None:
        return "vis_agentic"
    # {"expected_outputs": [...]} → experimental multi-candidate agentic vis
    if isinstance(eo.get("expected_outputs"), list):
        return "agentic_visualization"
    return default


def _item_from_raw(raw: dict, *, dataset_name: str, test_kind: str) -> DatasetItem:
    """Map a Langfuse REST API dataset-item dict to a DatasetItem."""
    # REST API returns camelCase: expectedOutput, not expected_output
    expected_output = raw.get("expectedOutput")
    # `{}` is an expectation, which some kinds grade by their default checks; "" and [] state none.
    if not expected_output and expected_output != {}:
        expected_output = raw.get("expected_output")
    takeaway_input = _takeaway_input_from_raw(raw, expected_output)
    catalog_input = _catalog_input_from_raw(raw, expected_output)
    semantic_search_input = _semantic_search_input_from_raw(raw, expected_output)
    agent_switcher_input = _agent_switcher_input_from_raw(raw, expected_output)
    memory_input = _memory_input_from_raw(raw, expected_output)
    agentic_summary_input = _agentic_summary_input_from_raw(raw)
    # An item carrying `takeaway_input`, `catalog_input`, `semantic_search_input`,
    # `agent_switcher_input`, `memory_input` or `agentic_summary_input` can only be of that kind,
    # so it stands in for the CLI default; an explicit
    # test_kind or a structural match still wins.
    default_kind = test_kind
    if catalog_input is not None:
        default_kind = "catalog_metadata"
    if semantic_search_input is not None:
        default_kind = "semantic_search"
    if takeaway_input is not None:
        default_kind = "document_takeaway"
    if agent_switcher_input is not None:
        default_kind = "agentic_agent_switcher"
    if memory_input is not None:
        default_kind = "agentic_memory"
    if agentic_summary_input is not None:
        default_kind = "agentic_summary"
    resolved_kind = _infer_test_kind(expected_output, default_kind, raw.get("metadata"))
    item_id = str(raw["id"])
    item_dataset = raw.get("datasetName") or dataset_name
    raw_input = raw.get("input")
    if _is_message_list(raw_input):
        if resolved_kind != "agentic_conversation":
            read_as = f", but the item is read as {resolved_kind}" if resolved_kind else ""
            raise ValueError(
                f"Langfuse item {item_id!r}: the input is a list of messages, which only agentic_conversation "
                f"reads{read_as}; make that the item's test_kind, or pass --kind when the item neither states "
                "nor implies a kind"
            )
        expected_output = _conversation_fixture(
            item_id, item_dataset, raw_input, expected_output, _user_context_from_raw(raw)
        )
        raw_input = raw_input[0]
    return DatasetItem(
        id=item_id,
        dataset_name=item_dataset,
        test_kind=resolved_kind,
        question=_question_from_input(raw_input),
        expected_output=expected_output,
        summary_input=_summary_input_from_raw(raw, expected_output),
        takeaway_input=takeaway_input,
        catalog_input=catalog_input,
        semantic_search_input=semantic_search_input,
        agent_switcher_input=agent_switcher_input,
        memory_input=memory_input,
        agentic_summary_input=agentic_summary_input,
        user_context=_user_context_from_raw(raw),
        metadata=metadata if isinstance(metadata := raw.get("metadata"), dict) else {},
    )


def _matches_metadata(raw: dict, metadata_filter: Mapping[str, str]) -> bool:
    """True when the raw item's metadata carries every wanted key with the wanted value.

    Read from the raw item, not a parsed one, so an item the filter drops is never parsed.
    Values are compared as strings because the filter arrives from a CLI `KEY=VALUE` pair,
    where everything is a string, while the item side may hold a number or a bool. A key
    the item does not have never matches -- an item with no `language` is not an item in
    every language.
    """
    metadata = raw.get("metadata")
    if not isinstance(metadata, dict):
        return False
    return all(key in metadata and str(metadata[key]) == value for key, value in metadata_filter.items())


def fetch_raw_items(name: str) -> list[dict]:
    """Every item of a Langfuse dataset as the REST API returns it; reads only.

    Raises:
        RuntimeError: Missing Langfuse credentials or dataset not found.
    """
    items: list[dict] = []
    page = 1
    with _make_client() as client:
        while True:
            resp = client.get(
                "/api/public/dataset-items",
                params={"datasetName": name, "limit": _PAGE_SIZE, "page": page},
            )
            if resp.status_code == 404:
                raise RuntimeError(
                    f"Langfuse dataset '{name}' not found. "
                    "Check the dataset name and that your credentials are correct."
                )
            resp.raise_for_status()
            data = resp.json()
            batch = data.get("data", [])
            items.extend(batch)
            total = (data.get("meta") or {}).get("totalItems", len(items))
            if len(items) >= total or len(batch) < _PAGE_SIZE:
                break
            page += 1
    return items


def load_langfuse_dataset(
    name: str,
    *,
    default_test_kind: str = "visualization",
    item_ids: Collection[str] | None = None,
    metadata_filter: Mapping[str, str] | None = None,
) -> list[DatasetItem]:
    """Pull items from a Langfuse dataset by name via the REST API.

    Both filters are applied client-side, after the fetch: the Langfuse dataset-items
    endpoint can select by dataset but not by item id or item metadata, so narrowing has
    to happen here. The fetch cost is the whole dataset either way; what the filters save
    is the part that actually costs -- evaluating an item against a live agent.

    Args:
        name: The Langfuse dataset name (as shown in the Langfuse UI).
        default_test_kind: Fallback test_kind when the item doesn't specify one.
        item_ids: Keep only these item ids. Every id must exist, or it raises -- see
            `DatasetItemNotFoundError`.
        metadata_filter: Keep only items whose metadata carries all of these key/value
            pairs, compared as strings.

    Given both, an item has to satisfy both.

    Returns:
        Parsed dataset items, in the order Langfuse returned them.

    Raises:
        RuntimeError: Missing Langfuse credentials or dataset not found.
        ValueError: The dataset is empty, or the filters selected nothing from it.
        DatasetItemNotFoundError: `item_ids` named an id the dataset does not have.
    """
    items = fetch_raw_items(name)

    # Ids are checked before the empty-dataset check: asking an empty dataset for an id is
    # still a missing id, and the caller should hear which one.
    if item_ids is not None:
        wanted = set(item_ids)
        if missing := wanted - {str(raw["id"]) for raw in items}:
            raise DatasetItemNotFoundError(name, missing)

    if not items:
        raise ValueError(f"Langfuse dataset '{name}' exists but contains no items.")

    # Select on the raw items and parse only what was selected: an item nobody asked for
    # must not be able to fail the load with a shape error of its own.
    if item_ids is not None:
        items = [raw for raw in items if str(raw["id"]) in wanted]
    if metadata_filter:
        items = [raw for raw in items if _matches_metadata(raw, metadata_filter)]

    parsed = [_item_from_raw(raw, dataset_name=name, test_kind=default_test_kind) for raw in items]

    if not parsed:
        raise ValueError(
            f"Langfuse dataset '{name}' has items, but none matched the requested filter "
            f"(metadata_filter={dict(metadata_filter or {})!r})."
        )

    return parsed
