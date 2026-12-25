# (C) 2026 GoodData Corporation
"""Evaluator for semantic_search: retrieval checks on the results of the catalog search endpoint.

The item's `semantic_search_input` holds the request a catalog sends, its `question` the text
typed into the search. Objects are named as ``"<type>/<id>"``, the `type` and `id` of a search
result and the spelling `search_tool` items use, because one id can belong to objects of two
types (a metric and an attribute both named `product_rating`). `expected_output` is:

    {
      "expected_objects":  ["metric/net_sales", ["metric/total_sales", "metric/order_amount"]],
      "top_k":             5,
      "forbidden_objects": ["visualization/hidden_viz"],
      "allowed_types":     ["visualization"],
      "max_results":       0
    }

Every key is optional, but at least one of the four checks must be asked for. Each entry of
`expected_objects` is one object or a list of objects any of which will do, and every entry must have
an object within the first `top_k` results (default: the request's `limit`); a group is ranked by
its best member, and no object may appear in two entries, where one result would satisfy both. The rank inside the
top-k is reported, never graded: it moves whenever the embeddings or the reranker change.
`forbidden_objects` must appear nowhere in the results, every result must have one of the
`allowed_types` (compared verbatim with the result `type`), and there must be no more than
`max_results` results. Every item without `expected_objects` also needs at least one result
(`has_results`), except one with `max_results: 0`: forbidden objects, allowed types and an upper
bound all hold for an empty list, which would grade nothing. `top_k` goes with `expected_objects`
only, `max_results` must be below the request's `limit`, and every object type and allowed type
must be one of the requested `object_types`, which are the only types the search returns: an
object of another type is never returned, so forbidding it checks nothing. No object may be both
expected and forbidden, every `expected_objects` entry needs an object of an `allowed_types` type,
and there may be no more entries than `top_k` or `max_results`: each entry needs a result of its
own. An object is written with no spaces and exactly one slash.

Every item also fails when a result is hidden (`hidden_absent`): the catalog never shows hidden
objects, so every query also tests that rule. An item whose request includes hidden objects
(`include_hidden`), written to prove that a hidden object is indexed at all, skips that check.

A response that carries an `error` (the metadata index is still syncing) never passes: its empty
result list says nothing about the search.
"""

from typing import Any

from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.models import ChatResult, DatasetItem

_KEYS = frozenset({"expected_objects", "top_k", "forbidden_objects", "allowed_types", "max_results"})
_CHECK_KEYS = ("expected_objects", "forbidden_objects", "allowed_types", "max_results")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_ref(value: Any, key: str, requested: frozenset[str]) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{key}: each object must be a 'type/id' string, got {type(value).__name__}")
    kind, _, object_id = value.partition("/")
    if any(c.isspace() for c in value):
        raise ValueError(f"{key}: {value!r} is not a 'type/id' string: objects are written with no spaces")
    if not kind or not object_id or "/" in object_id:
        raise ValueError(f"{key}: {value!r} is not a 'type/id' string: one type, one slash, one id")
    if kind != kind.lower():
        raise ValueError(f"{key}: {value!r} has an uppercase type; search results carry lowercase types")
    if kind not in requested:
        raise ValueError(
            f"{key}: {value!r} has type {kind!r}, not among the requested object_types {sorted(requested)}: "
            "the search never returns it"
        )
    return value


def _validate_ref_list(value: Any, key: str, requested: frozenset[str]) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{key} must be a non-empty list")
    return [_validate_ref(ref, key, requested) for ref in value]


def _results(chat_result: ChatResult) -> list[Any]:
    results = (chat_result.raw_response or {}).get("results")
    return results if isinstance(results, list) else []


def _groups(expected: dict[str, Any]) -> list[list[str]]:
    return [list(entry) if isinstance(entry, list) else [entry] for entry in expected.get("expected_objects") or []]


NO_REF = "(result without a type or id)"


def result_ref(result: Any) -> str | None:
    """A search result as ``type/id``, or None when it is not an object with a type and an id."""
    if not isinstance(result, dict):
        return None
    kind, object_id = result.get("type"), result.get("id")
    if not isinstance(kind, str) or not isinstance(object_id, str) or not kind or not object_id:
        return None
    return f"{kind}/{object_id}"


class SemanticSearchEvaluator:
    """Grades the results of one catalog search request against the item's expected objects."""

    test_kind = "semantic_search"

    @staticmethod
    def validate(item: DatasetItem) -> None:
        """Reject an item this evaluator cannot grade, before any request.

        Raises:
            ValueError: no `semantic_search_input`, or an `expected_output` that is not an
                object, has an unknown key, asks for no check, or has a value of the wrong shape.
        """
        if item.semantic_search_input is None:
            raise ValueError(f"semantic_search item '{item.id}' is missing required 'semantic_search_input'.")
        try:
            SemanticSearchEvaluator._validate_expected(item)
        except ValueError as e:
            raise ValueError(f"semantic_search item '{item.id}': {e}") from e

    @staticmethod
    def _validate_expected(item: DatasetItem) -> None:
        assert item.semantic_search_input is not None  # validate() checked it
        expected = item.expected_output
        if not isinstance(expected, dict):
            raise ValueError("expected_output must be a JSON object")
        # `test_kind` routes the item (langfuse_source) and is not a check.
        unknown = sorted(set(expected) - _KEYS - {"test_kind"})
        if unknown:
            raise ValueError(f"unknown expected_output keys: {', '.join(unknown)}")
        if not any(key in expected for key in _CHECK_KEYS):
            raise ValueError(f"expected_output must ask for at least one of {', '.join(_CHECK_KEYS)}")
        requested = frozenset(item.semantic_search_input.object_types)
        expected_refs: set[str] = set()
        if "expected_objects" in expected:
            entries = expected["expected_objects"]
            if not isinstance(entries, list) or not entries:
                raise ValueError("expected_objects must be a non-empty list")
            for entry in entries:
                if isinstance(entry, list):
                    refs = _validate_ref_list(entry, "expected_objects", requested)
                else:
                    refs = [_validate_ref(entry, "expected_objects", requested)]
                twice = sorted({ref for ref in refs if refs.count(ref) > 1})
                if twice:
                    raise ValueError(f"{', '.join(twice)} listed twice in one expected_objects entry")
                repeated = sorted({ref for ref in refs if ref in expected_refs})
                if repeated:
                    raise ValueError(
                        f"{', '.join(repeated)} in more than one expected_objects entry: one result would "
                        "satisfy every entry it is in"
                    )
                expected_refs.update(refs)
        if "top_k" in expected:
            if "expected_objects" not in expected:
                raise ValueError("top_k grades expected_objects only; without expected_objects it would be ignored")
            top_k = expected["top_k"]
            limit = item.semantic_search_input.limit
            if not _is_int(top_k) or not 1 <= top_k <= limit:
                raise ValueError(f"top_k must be an integer from 1 to the request limit {limit}, got {top_k!r}")
        if "forbidden_objects" in expected:
            both = sorted(
                expected_refs & set(_validate_ref_list(expected["forbidden_objects"], "forbidden_objects", requested))
            )
            if both:
                raise ValueError(f"{', '.join(both)} in both expected_objects and forbidden_objects: contradictory")
        if "allowed_types" in expected:
            types = expected["allowed_types"]
            if not isinstance(types, list) or not types or not all(isinstance(t, str) and t.strip() for t in types):
                raise ValueError("allowed_types must be a non-empty list of type names")
            unknown_types = sorted(set(types) - requested)
            if unknown_types:
                raise ValueError(
                    f"allowed_types {unknown_types} not among the requested object_types {sorted(requested)}"
                )
        if "max_results" in expected:
            max_results = expected["max_results"]
            limit = item.semantic_search_input.limit
            if not _is_int(max_results) or not 0 <= max_results < limit:
                raise ValueError(
                    f"max_results must be an integer from 0 to one below the request limit {limit}, "
                    f"got {max_results!r}: a higher value can never fail"
                )
            if max_results == 0 and "expected_objects" in expected:
                raise ValueError("max_results 0 contradicts expected_objects: no object can be found in an empty list")
        if "expected_objects" in expected:
            groups = _groups(expected)
            if "allowed_types" in expected:
                allowed = set(expected["allowed_types"])
                for group in groups:
                    if not any(ref.partition("/")[0] in allowed for ref in group):
                        raise ValueError(
                            f"{' | '.join(group)} has no object of an allowed_types type: finding it fails "
                            "types_allowed, missing it fails expected_found"
                        )
            # Entries share no object and each result is one object: every entry needs a result of its own.
            for key, bound in (
                ("top_k", expected.get("top_k", item.semantic_search_input.limit)),
                ("max_results", expected.get("max_results")),
            ):
                if bound is not None and len(groups) > bound:
                    raise ValueError(
                        f"{len(groups)} expected_objects entries, more than {key} {bound}: each entry needs a "
                        "result of its own"
                    )

    def evaluate(self, item: DatasetItem, chat_result: ChatResult) -> ItemEvaluation:
        """Grade one search response; a malformed item or a search error never passes."""
        try:
            self.validate(item)
        except ValueError as exc:
            return ItemEvaluation(passed=False, rank_key=(-1,), detail={"invalid_item": str(exc)}, error=str(exc))
        expected: dict[str, Any] = item.expected_output
        raw = chat_result.raw_response or {}
        error = raw.get("error")
        if error:
            reason = error.get("reason") if isinstance(error, dict) else None
            reason = reason if isinstance(reason, str) and reason else str(error)
            return ItemEvaluation(
                passed=False,
                rank_key=(-1,),
                detail={"search_error": reason},
                error=f"search returned an error instead of results: {reason}",
            )

        results = _results(chat_result)
        refs = [result_ref(r) for r in results]
        returned = [r for r in refs if r is not None]
        detail: dict[str, Any] = {"result_count": len(results), "returned": returned}
        checks: dict[str, bool] = {}

        search_input = item.semantic_search_input
        assert search_input is not None  # validate() refused an item without it
        if "expected_objects" in expected:
            top_k: int = expected.get("top_k", search_input.limit)
            ranks: dict[str, int | None] = {}
            for group in _groups(expected):
                found = [refs.index(ref) + 1 for ref in group if ref in refs]
                ranks[" | ".join(group)] = min(found) if found else None
            checks["expected_found"] = all(rank is not None and rank <= top_k for rank in ranks.values())
            detail["expected_ranks"] = ranks
            detail["top_k"] = top_k
        if "forbidden_objects" in expected:
            forbidden = [ref for ref in expected["forbidden_objects"] if ref in refs]
            checks["forbidden_absent"] = not forbidden
            if forbidden:
                detail["forbidden_returned"] = forbidden
        if "allowed_types" in expected:
            allowed = set(expected["allowed_types"])
            kinds = [r.get("type") if isinstance(r, dict) else None for r in results]
            unexpected = sorted(
                {k if isinstance(k, str) and k else "(result without a type)" for k in kinds if k not in allowed}
            )
            checks["types_allowed"] = not unexpected
            if unexpected:
                detail["unexpected_types"] = unexpected
        if "max_results" in expected:
            checks["within_max_results"] = len(results) <= expected["max_results"]

        if not search_input.include_hidden:
            hidden = [
                ref or NO_REF
                for ref, r in zip(refs, results, strict=True)
                if isinstance(r, dict) and r.get("isHidden") is True
            ]
            checks["hidden_absent"] = not hidden
            if hidden:
                detail["hidden_returned"] = hidden

        if "expected_objects" not in expected and expected.get("max_results") != 0:
            # Forbidden objects, allowed types and an upper bound hold for any empty list:
            # a search that found nothing checked nothing.
            checks["has_results"] = bool(results)

        detail.update(checks)
        passed = bool(checks) and all(checks.values())
        return ItemEvaluation(passed=passed, rank_key=(sum(checks.values()),), detail=detail)


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    SemanticSearchEvaluator.validate(item)
