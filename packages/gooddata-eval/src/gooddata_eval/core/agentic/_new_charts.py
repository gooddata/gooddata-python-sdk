# (C) 2026 GoodData Corporation
"""Checks on the charts the agent created: the attribute filters each one carries.

A dashboard part and a document part both list created charts in ``references.new_visualizations``,
as full AAC bodies under the id their widgets point at. gen-ai lists there every chart created in
the conversation that the draft shows, so a chart an earlier turn created and the draft keeps is
read too. A check reads only the created charts the draft places, so a chart the agent built and
then left out does not count either way.

``new_chart_filters`` is the item key:

- ``must_not_use``: no authored chart may filter on one of these labels. It catches a value put
  on the wrong attribute, for example a brand filtered as a product category, which the user sees
  as an empty chart.
- ``must_use``: every authored chart must filter on at least one of these labels.

A label is written ``label/<id>`` or ``attribute/<id>``. Both name the same filter, as the
visualization tool accepts both, so they are compared by their id alone; a date label is compared
in one spelling of its granularity. Another label of the same attribute has another id and is not
matched, so an item names every label of the attribute it forbids. At least one list must name a
label. A draft that places no created chart fails the check: nothing was checked, and a pass there
would not be evidence.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from pydantic import ValidationError

from gooddata_eval.core.granularity import canonical_date_uri
from gooddata_eval.core.models import AacBucketRef, CreatedVisualization
from gooddata_eval.core.scoring import get_metric_uri_set, resolve_alias_to_uri

NEW_CHART_FILTERS_KEY = "new_chart_filters"
_FILTER_LISTS = ("must_use", "must_not_use")
_FILTER_PREFIXES = ("label/", "attribute/")


def authored_charts(references: object) -> dict[str, dict]:
    """The bodies of the charts a part's ``references.new_visualizations`` lists, by chart id."""
    if not isinstance(references, dict):
        return {}
    bodies = references.get("new_visualizations")
    return {
        body["id"]: body
        for body in (bodies if isinstance(bodies, list) else [])
        if isinstance(body, dict) and isinstance(body.get("id"), str) and body["id"]
    }


def _label_id(uri: str) -> str | None:
    """The id of a ``label/`` or ``attribute/`` uri, a date label in one spelling; None for any other uri."""
    for prefix in _FILTER_PREFIXES:
        if uri.startswith(prefix) and len(uri) > len(prefix):
            return canonical_date_uri(uri).split("/", 1)[1]
    return None


def _entries(filter_by: object) -> Iterable[Any]:
    """The filters of a ``filter_by``: an object of filters by alias, or a list."""
    if isinstance(filter_by, dict):
        return filter_by.values()
    return filter_by if isinstance(filter_by, list) else ()


def _filters(filter_by: object) -> Iterator[dict]:
    """Every filter of a ``filter_by``, with the filters a date filter nests in its ``with`` ("Year is 2023")."""
    for entry in _entries(filter_by):
        if isinstance(entry, dict):
            yield entry
            yield from _filters(entry.get("with"))


def chart_filter_labels(body: dict) -> set[str]:
    """The ids of the labels a chart body's own filters filter on.

    Read from ``query.filter_by`` and from the ``filter_by`` of each of its fields, a filter on one
    measure. A filter may name a label through the alias of one of ``query.fields``. Only a filter that
    names a label or an attribute and keeps some of its values counts
    (``_selects_values``): a date filter names a dataset and a ranking filter a field.
    """
    query = body.get("query")
    if not isinstance(query, dict):
        return set()
    fields = query.get("fields")
    field_filters = (
        [f.get("filter_by") for f in fields.values() if isinstance(f, dict)] if isinstance(fields, dict) else []
    )
    labels: set[str] = set()
    aliases = fields if isinstance(fields, dict) else {}
    for filter_by in (query.get("filter_by"), *field_filters):
        for entry in _filters(filter_by):
            using = entry.get("using")
            if isinstance(using, str) and isinstance(field := aliases.get(using), dict):
                using = field.get("using")
            if isinstance(using, str) and (label := _label_id(using)) is not None and _selects_values(entry):
                labels.add(label)
    return labels


def chart_attribute_selections(body: dict) -> dict[str, list[Any]]:
    """The values each label of a chart body keeps, by label id, from the ``include`` lists of its filters.

    Read from ``query.filter_by``, with a filter on a field alias resolved to the field's label, as
    ``chart_filter_labels`` reads it. A metric field's own ``filter_by`` restricts that metric only, so it
    counts for the chart when every metric field its buckets show carries the same selection (a field only a
    sort or a ranking uses is not shown; a field written as a bare uri carries none). A value listed twice is kept
    once, and a value that is not a string is kept as written (``null`` is the empty value): the chart then
    shows more than any one named value. A filter that excludes values, or keeps every row, selects nothing here: the chart then shows more
    than any one value.
    """
    query = body.get("query")
    if not isinstance(query, dict):
        return {}
    fields = query.get("fields")
    aliases = fields if isinstance(fields, dict) else {}
    selections = _include_selections(query.get("filter_by"), aliases)
    per_metric = [
        _include_selections(field.get("filter_by"), aliases) if isinstance(field := aliases.get(alias), dict) else {}
        for alias in _shown_metric_aliases(body)
    ]
    for label, values in (per_metric[0] if per_metric else {}).items():
        if all(other.get(label) == values for other in per_metric[1:]) and label not in selections:
            selections[label] = values
    return selections


def _include_selections(filter_by: Any, aliases: dict) -> dict[str, list[Any]]:
    selections: dict[str, list[Any]] = {}
    for entry in _filters(filter_by):
        using, state = entry.get("using"), entry.get("state")
        if isinstance(using, str) and isinstance(field := aliases.get(using), dict):
            using = field.get("using")
        label = _label_id(using) if isinstance(using, str) else None
        include = state.get("include") if isinstance(state, dict) else None
        if label is not None and isinstance(include, list) and include:
            kept = selections.setdefault(label, [])
            kept.extend(value for value in include if value not in kept)
    return selections


def _shown_metric_aliases(body: dict) -> list[str]:
    """The aliases of the metric fields a chart body's buckets show; none for a body that is no readable chart."""
    try:
        visualization = CreatedVisualization.model_validate({**body, "type": body.get("type") or ""})
    except ValidationError:
        return []
    fields = visualization.query.fields
    refs = [*visualization.metrics, *visualization.size_by, *visualization.columns]
    shown = [ref.field if isinstance(ref, AacBucketRef) else ref for ref in refs if ref is not None]
    return [alias for alias in dict.fromkeys(shown) if resolve_alias_to_uri(alias, fields).startswith("metric/")]


def chart_metrics(body: dict) -> set[str]:
    """The ``metric/<id>`` references a chart body's buckets show, as the visualization checks read them.

    A field only a sort or a ranking uses is not shown; a body that is no readable chart shows none.
    """
    try:
        visualization = CreatedVisualization.model_validate({**body, "type": body.get("type") or ""})
    except ValidationError:
        return set()
    return {uri for uri in get_metric_uri_set(visualization) if uri.startswith("metric/")}


def _selects_values(entry: dict) -> bool:
    """Whether a filter on a label keeps only some of its values.

    An "All" attribute filter (no ``state``, or one that selects nothing) and a text filter with no
    value keep every row, so they filter on nothing, as the dashboard skill reads them. A ``state``
    that is not an object cannot be read and is not taken to keep every row.
    """
    if entry.get("type") == "text_filter":
        return bool(entry.get("values") or entry.get("value"))
    state = entry.get("state") or {}
    return not isinstance(state, dict) or any(state.values())


def validate_new_chart_filters(spec: object) -> None:
    """Reject a ``new_chart_filters`` value the check could not use.

    Raises:
        ValueError: not an object of ``must_use`` / ``must_not_use`` lists of ``label/`` or
            ``attribute/`` uris without whitespace, or no list names a label.
    """
    if not isinstance(spec, dict):
        raise ValueError(f"{NEW_CHART_FILTERS_KEY} must be an object, got {spec!r}")
    unknown = sorted(set(spec) - set(_FILTER_LISTS))
    if unknown:
        raise ValueError(f"{NEW_CHART_FILTERS_KEY} states only {list(_FILTER_LISTS)}, got {unknown}")
    for key in _FILTER_LISTS:
        uris = spec.get(key, [])
        if not isinstance(uris, list) or not all(_is_item_uri(u) for u in uris):
            raise ValueError(f"{NEW_CHART_FILTERS_KEY}.{key} must list label/<id> or attribute/<id> uris, got {uris!r}")
    if not any(spec.get(key) for key in _FILTER_LISTS):
        raise ValueError(f"{NEW_CHART_FILTERS_KEY} names no label in {list(_FILTER_LISTS)}; it would check nothing")
    overlap = sorted(_ids(spec.get("must_use", [])) & _ids(spec.get("must_not_use", [])))
    if overlap:
        raise ValueError(f"{NEW_CHART_FILTERS_KEY} both requires and forbids {overlap}")


def _is_item_uri(uri: object) -> bool:
    """A ``label/`` or ``attribute/`` uri without whitespace: a padded id would match no chart and pass silently."""
    return isinstance(uri, str) and not any(c.isspace() for c in uri) and _label_id(uri) is not None


def _ids(uris: list[str]) -> set[str]:
    return {label for uri in uris if (label := _label_id(uri)) is not None}


def new_chart_filter_misses(spec: dict, charts: dict[str, dict]) -> list[str]:
    """Why the placed authored ``charts`` do not filter as ``spec`` says, or nothing.

    ``spec`` is a ``new_chart_filters`` value that passed ``validate_new_chart_filters``.
    """
    if not charts:
        return ["the draft places no chart the response created, so its filters cannot be checked"]
    required = _ids(spec.get("must_use", []))
    forbidden = _ids(spec.get("must_not_use", []))
    misses: list[str] = []
    for chart, body in charts.items():
        labels = chart_filter_labels(body)
        if wrong := sorted(labels & forbidden):
            misses.append(f"chart {chart!r} filters on {wrong}, which the item forbids")
        if required and not labels & required:
            misses.append(f"chart {chart!r} filters on {sorted(labels)}, expected one of {sorted(required)}")
    return misses
