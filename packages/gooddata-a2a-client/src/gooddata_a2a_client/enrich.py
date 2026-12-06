# (C) 2026 GoodData Corporation
"""Make GoodData's raw answer readable: object references as titles, chart rows in one shape."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import quote

import httpx

from gooddata_a2a_client._http import headers as request_headers
from gooddata_a2a_client._redact import get_logger
from gooddata_a2a_client.answer import Answer, ClarifyingQuestion, Suggestion
from gooddata_a2a_client.identity import Credential

_logger = get_logger(__name__)

# The agent writes workspace objects as MAQL references, `{metric/net_sales}`, which GoodData's
# own chat shows as the object's title.
REFERENCE = re.compile(r"\{(metric|attribute|label|fact|dataset|dashboard|visualization)/([^{}\s]+)\}")
_COLLECTIONS = {
    "metric": "metrics",
    "attribute": "attributes",
    "label": "labels",
    "fact": "facts",
    "dataset": "datasets",
    "dashboard": "analyticalDashboards",
    "visualization": "visualizationObjects",
}
_SUFFIX = re.compile(r"\s*\(\d+\)$")
_TITLE_TIMEOUT_S = 10.0
_MAX_CACHED = 10_000

Reference = tuple[str, str]


def references(text: str) -> list[Reference]:
    """Return the `(kind, id)` object references in `text`, each once, in order of appearance."""
    return list(dict.fromkeys(REFERENCE.findall(text)))


def replace_references(text: str, titles: Mapping[Reference, str]) -> str:
    """Replace each reference in `text` with its title; a reference without one shows its bare id."""
    return REFERENCE.sub(lambda match: titles.get((match[1], match[2])) or match[2], text)


class TitleResolver:
    """Look up the titles of objects the agent refers to, with the end user's own credential.

    The lookup runs as the user, so it sees only what the user may see. Titles are cached per
    workspace: the agent named the object in an answer to someone who could see it, and a title
    is the same for everyone who can. A failed lookup is not cached, so the next answer tries again.
    """

    def __init__(
        self,
        http: httpx.AsyncClient,
        host: str,
        *,
        ttl_s: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the resolver.

        Args:
            http: The client's shared HTTP pool.
            host: The normalized GoodData host.
            ttl_s: How long a title is reused.
            clock: Monotonic clock in seconds; injectable for tests.
        """
        self._http = http
        self._host = host
        self._ttl_s = ttl_s
        self._clock = clock
        self._cache: dict[tuple[str, str, str], tuple[str, float]] = {}

    async def titles(
        self, refs: Iterable[Reference], *, workspace: str, credential: Credential
    ) -> dict[Reference, str]:
        """Return the titles found for `refs`; a reference that could not be resolved is left out.

        Args:
            refs: The `(kind, id)` references to look up.
            workspace: The workspace the answer came from.
            credential: The end user's credential.

        Returns:
            Reference to title, for every reference that resolved.
        """
        now = self._clock()
        found: dict[Reference, str] = {}
        missing: list[Reference] = []
        for ref in dict.fromkeys(refs):
            cached = self._cache.get((workspace, *ref))
            if cached is not None and cached[1] > now:
                found[ref] = cached[0]
            else:
                missing.append(ref)
        looked_up = await asyncio.gather(*(self._lookup(ref, workspace, credential) for ref in missing))
        for ref, title in zip(missing, looked_up, strict=True):
            if title:
                found[ref] = title
                self._store((workspace, *ref), title, now)
        return found

    def _store(self, key: tuple[str, str, str], title: str, now: float) -> None:
        self._cache.pop(key, None)
        if len(self._cache) >= _MAX_CACHED:
            # Expired titles go first; if the cache is still full, the oldest ones.
            self._cache = {k: v for k, v in self._cache.items() if v[1] > now}
            while len(self._cache) >= _MAX_CACHED:
                del self._cache[next(iter(self._cache))]
        self._cache[key] = (title, now + self._ttl_s)

    async def resolve(self, text: str, *, workspace: str, credential: Credential) -> str:
        """Return `text` with its object references replaced by titles."""
        titles = await self.titles(references(text), workspace=workspace, credential=credential)
        return replace_references(text, titles)

    async def apply(self, answer: Answer, *, workspace: str, credential: Credential) -> Answer:
        """Return `answer` with references replaced in its text, questions and suggestions.

        `raw_text` keeps the text as the agent wrote it.
        """
        texts = [answer.text]
        for question in answer.questions:
            texts += [question.text, *question.options]
        texts += [s.text for s in answer.suggestions]
        refs = [ref for text in texts for ref in references(text)]
        if not refs:
            return answer
        titles = await self.titles(refs, workspace=workspace, credential=credential)

        def sub(text: str) -> str:
            return replace_references(text, titles)

        return answer.model_copy(
            update={
                "text": sub(answer.text),
                "questions": tuple(
                    ClarifyingQuestion(
                        text=sub(q.text), control_type=q.control_type, options=tuple(sub(o) for o in q.options)
                    )
                    for q in answer.questions
                ),
                "suggestions": tuple(
                    Suggestion(text=sub(s.text), query=s.query, kind=s.kind) for s in answer.suggestions
                ),
            }
        )

    async def _lookup(self, ref: Reference, workspace: str, credential: Credential) -> str | None:
        kind, object_id = ref
        url = (
            f"{self._host}/api/v1/entities/workspaces/{quote(workspace, safe='')}/"
            f"{_COLLECTIONS[kind]}/{quote(object_id, safe='')}"
        )
        try:
            response = await self._http.get(
                url,
                headers=request_headers(credential.authorization(), accept="application/vnd.gooddata.api+json"),
                timeout=_TITLE_TIMEOUT_S,
            )
            response.raise_for_status()
            title = response.json()["data"]["attributes"].get("title")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            _logger.warning("Could not resolve %s/%s to a title: %s", kind, object_id, type(error).__name__)
            return None
        return title if isinstance(title, str) and title else None


def drop_repeated_metrics(rows: Sequence[Any], metrics: Sequence[str]) -> list[str]:
    """Return the metric names without the columns that repeat an earlier one.

    The agent sometimes puts the same measure in one chart twice, once to plot and once for the
    ranking filter, and the server names the second one "Revenue (2)". A column is dropped only
    when both hold: its name matches an earlier one apart from a numeric suffix, and every row has
    the same value in both. Two different measures are never merged.

    Args:
        rows: The `rows` of a `visualization-data` artifact: one dict per row, by column name.
        metrics: The metric column names, in order.

    Returns:
        The metric names to keep, in order.
    """
    kept: list[str] = []
    for name in metrics:
        base = _SUFFIX.sub("", name)
        twin = next((k for k in kept if _SUFFIX.sub("", k) == base), None)
        if twin is not None and all(row.get(name) == row.get(twin) for row in rows if isinstance(row, dict)):
            continue
        kept.append(name)
    return kept


def normalize_rows(data: Mapping[str, Any]) -> dict[str, Any]:
    """Turn a `visualization-data` artifact into columns and row tuples a caller can draw.

    Args:
        data: The artifact's data part: `columns`, `rows`, `formattedRows`, `rowCount`, `truncated`.

    Returns:
        A dict with `columns` (repeated metrics dropped), `row_labels` (attribute values per
        row), `rows` (raw metric values), `formatted_rows` (GoodData's formatted values, the raw
        value where none was sent), `row_count` and `truncated`.
    """
    columns = [c for c in data.get("columns") or [] if isinstance(c, dict) and isinstance(c.get("name"), str)]
    attributes = [c["name"] for c in columns if c.get("type") == "attribute"]
    rows = data.get("rows") or []
    metrics = drop_repeated_metrics(rows, [c["name"] for c in columns if c.get("type") != "attribute"])
    # Keep the columns in step with the values, so a caller counting series in either agrees.
    columns = [c for c in columns if c.get("type") == "attribute" or c["name"] in metrics]
    formatted = data.get("formattedRows") or []
    labels, values, shown = [], [], []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        fmt = formatted[index] if index < len(formatted) and isinstance(formatted[index], dict) else {}
        labels.append(tuple(row.get(name) for name in attributes))
        values.append(tuple(row.get(name) for name in metrics))
        shown.append(tuple(fmt.get(name, row.get(name)) for name in metrics))
    row_count = data.get("rowCount")
    return {
        "columns": columns,
        "row_labels": labels,
        "rows": values,
        "formatted_rows": shown,
        "row_count": row_count if isinstance(row_count, int) else len(values),
        "truncated": bool(data.get("truncated")),
    }
