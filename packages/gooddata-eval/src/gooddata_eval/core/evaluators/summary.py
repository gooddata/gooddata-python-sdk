# (C) 2026 GoodData Corporation
"""Evaluator for dashboard_summary: rubric-based LLM-as-judge scoring.

Summaries are free text, so we do not match strings. Instead, `expected_output`
is a rubric of checkable criteria:

    {
      "must_include":     ["...facts a good summary must contain..."],
      "must_not_include": ["...things a good summary must avoid (hallucinations)..."],
      "rubric":           ["...soft quality dimensions..."]
    }

Each criterion is scored independently by the judge (True/False), so the
runner's `quality_score` becomes the fraction of satisfied criteria. The item
*passes* only when every `must_include` is satisfied and no `must_not_include`
is violated; `rubric` items contribute to quality but do not gate pass/fail.

A criterion the judge returns nothing readable for is *ungraded*: it is neither
satisfied nor violated, so it is stored without a bool and stays out of the
quality denominator. An ungraded gating criterion cannot carry a pass, though --
"the judge could not tell" is not evidence the fact is present. When no gating
criterion was graded at all the run has no verdict and is reported as such.

Two keys add checks read from the response, not the text; an item without them
is judged as before:

    "no_data":         true  -> the response must say `noData`; the judge is not asked,
                                so the item states no criteria.
                       false -> a `noData` response fails the run without the judge.
    "visualizations_excluded": [ids] or [] -> exactly the visualizations the response
                       lists as left out, for any reason but the caller's own
                       `exclude_visualizations`. gen-ai answers with an error instead
                       when it leaves out every visualization, so this catches a
                       partial loss the response reports.
    "context_omitted": ["memory", "knowledge"] or [] -> exactly the agent context parts
                       the response says did not load. Needs `summary_input.agent_id`,
                       since a summary without an agent always answers []. A diagnostic:
                       a lookup that failed is the platform's, not the summary's, so it
                       never fails the run.

An item that names `summary_input.agent_id` is also checked for the response naming
that agent (`dashboard_summary_agent_correct`).

`validate` rejects an unknown key, or a dict with no `must_include` and no
`no_data: true`: `rubric` and `must_not_include` alone cannot fail a summary that
says nothing, such as gen-ai's fixed no-data text. The CLI runner and
`evaluate_dashboard_summary` call it before any request, `evaluate` does not.

As a fallback, a non-dict `expected_output` is treated as a single rubric
criterion (same behaviour as `general_question`).
"""

from typing import Any, get_args

from gooddata_eval.core.evaluators._rubric import grade_rubric, rubric_judges
from gooddata_eval.core.evaluators._text_utils import extract_text
from gooddata_eval.core.evaluators.base import ItemEvaluation
from gooddata_eval.core.models import ChatResult, ContextPart, DatasetItem

_POSITIVE_STEPS = [
    "Read the INPUT (the user's request) and the EXPECTED OUTPUT (one criterion the summary must satisfy).",
    "Read the ACTUAL OUTPUT (the generated summary).",
    "Score 1 if the actual output clearly satisfies the criterion (allow paraphrasing and reasonable numeric tolerance).",
    "Score 0 if the criterion is missing, contradicted, or only partially addressed.",
]

# For must_not_include we ask the judge a plain presence question and invert the
# result in code. Scoring "does the summary AVOID X?" via a field labelled
# EXPECTED OUTPUT is unreliable: the model reads the forbidden behaviour as
# desired and flips the verdict. Detecting presence (no negation, no
# contradictory label) is far more robust.
_VIOLATION_STEPS = [
    "Read the CHARACTERISTIC described in EXPECTED OUTPUT.",
    "Read the ACTUAL OUTPUT (the generated summary).",
    "Score 1 if the actual output clearly exhibits the described characteristic.",
    "Score 0 if it does not exhibit it.",
]


_CRITERIA_KEYS = ("must_include", "must_not_include", "rubric")
# The dataset loader reads an item's kind and summary_input from its expected_output too.
_ENVELOPE_KEYS = frozenset({"test_kind", "summary_input"})
_KNOWN_KEYS = frozenset({*_CRITERIA_KEYS, "no_data", "context_omitted", "visualizations_excluded"})
_EXCLUDED_BY_CALLER = "EXCLUDED_BY_CALLER"


class DashboardSummaryEvaluator:
    test_kind = "dashboard_summary"

    def __init__(self, *, judged: bool = True) -> None:
        """`judged=False` builds no LLM judge, for an item that only states `no_data: true`."""
        self._positive_judge, self._violation_judge = rubric_judges(_POSITIVE_STEPS, _VIOLATION_STEPS, needed=judged)

    @staticmethod
    def needs_judge(item: DatasetItem) -> bool:
        """Whether grading the item can ask the judge: every item but one that states `no_data: true`."""
        expected = item.expected_output
        return not (isinstance(expected, dict) and expected.get("no_data") is True)

    @staticmethod
    def validate(item: DatasetItem) -> None:
        """Reject an item whose `expected_output` this evaluator cannot read, before any request.

        A `null` value counts as unset.

        Raises:
            ValueError: an unknown key, a criteria key that is not a JSON array, `no_data` that is
                not a boolean, `no_data: true` beside criteria the judge would never grade,
                `context_omitted` that is not a list of distinct context parts or is stated
                without `summary_input.agent_id`, or no `must_include` and no `no_data: true`.
        """
        if not isinstance(item.expected_output, dict):
            return
        expected = {k: v for k, v in item.expected_output.items() if v is not None}
        prefix = f"dashboard_summary item '{item.id}'"
        unknown = sorted(set(expected) - _KNOWN_KEYS - _ENVELOPE_KEYS)
        if unknown:
            raise ValueError(f"{prefix}: unknown expected_output key(s) {unknown}; known: {sorted(_KNOWN_KEYS)}")
        for key in _CRITERIA_KEYS:
            values = expected.get(key, [])
            if not isinstance(values, list) or any(not isinstance(c, str) or not c.strip() for c in values):
                raise ValueError(f"{prefix}: {key} must be a JSON array of non-blank strings")
        if "no_data" in expected and not isinstance(expected["no_data"], bool):
            raise ValueError(f"{prefix}: no_data must be true or false")
        criteria = [key for key in _CRITERIA_KEYS if expected.get(key)]
        if expected.get("no_data") is True and (criteria or "context_omitted" in expected):
            raise ValueError(
                f"{prefix}: no_data: true skips the judge and the agent context, so "
                f"{[*criteria, *(['context_omitted'] if 'context_omitted' in expected else [])]} would never be checked"
            )
        excluded = expected.get("visualizations_excluded")
        if excluded is not None and (
            not isinstance(excluded, list)
            or any(not isinstance(v, str) or not v for v in excluded)
            or len(set(excluded)) < len(excluded)
        ):
            raise ValueError(f"{prefix}: visualizations_excluded must be a list of distinct visualization ids")
        caller_excluded = set(item.summary_input.exclude_visualizations or []) if item.summary_input else set()
        if excluded is not None and (overlap := sorted(caller_excluded & set(excluded))):
            raise ValueError(
                f"{prefix}: visualizations_excluded {overlap} are excluded by summary_input.exclude_visualizations; "
                "list only the visualizations the summary may lose"
            )
        if "context_omitted" in expected:
            parts = expected["context_omitted"]
            known_parts = get_args(ContextPart)
            if not isinstance(parts, list) or any(p not in known_parts for p in parts) or len(set(parts)) < len(parts):
                raise ValueError(f"{prefix}: context_omitted must be a list of distinct {list(known_parts)}")
            if item.summary_input is None or item.summary_input.agent_id is None:
                raise ValueError(f"{prefix}: context_omitted needs summary_input.agent_id")
        if not expected.get("must_include") and expected.get("no_data") is not True:
            raise ValueError(
                f"{prefix}: states no must_include or no_data: true; rubric and must_not_include alone "
                "pass a summary that says nothing"
            )

    @staticmethod
    def _criteria(expected_output: Any) -> tuple[list[str], list[str], list[str]]:
        if isinstance(expected_output, dict):
            must_include = [str(c) for c in expected_output.get("must_include") or []]
            must_not_include = [str(c) for c in expected_output.get("must_not_include") or []]
            rubric = [str(c) for c in expected_output.get("rubric") or []]
            if must_include or must_not_include or rubric:
                return must_include, must_not_include, rubric
        # Fallback: treat the whole expected_output as a single gating criterion
        # (same pass/fail semantics as general_question).
        return [str(expected_output)], [], []

    @staticmethod
    def _response_checks(item: DatasetItem, expected: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
        """The checks the item states, read from the response body; a missing field fails its check."""
        checks: dict[str, Any] = {}
        if expected.get("no_data") is not None:
            checks["dashboard_summary_no_data_correct"] = raw.get("noData") is expected["no_data"]
        if expected.get("visualizations_excluded") is not None:
            listed = raw.get("visualizationsExcluded")
            well_formed = isinstance(listed, list) and all(
                isinstance(v, dict) and isinstance(v.get("visualizationId"), str) for v in listed
            )
            # The caller's own exclusions are listed too; they are the request, not a loss.
            ids = (
                sorted(v["visualizationId"] for v in listed if v.get("code") != _EXCLUDED_BY_CALLER)
                if well_formed
                else None
            )
            checks["dashboard_summary_visualizations_excluded_correct"] = ids == sorted(
                expected["visualizations_excluded"]
            )
            checks["visualizations_excluded"] = listed
        requested = item.summary_input.agent_id if item.summary_input is not None else None
        if requested is not None:
            checks["dashboard_summary_agent_correct"] = raw.get("agentId") == requested
        if expected.get("context_omitted") is not None:
            omitted = raw.get("contextOmitted")
            checks["diagnostics"] = {
                "dashboard_summary_context_omitted_diagnostic": isinstance(omitted, list)
                and all(isinstance(part, str) for part in omitted)
                and sorted(omitted) == sorted(expected["context_omitted"])
            }
            checks["context_omitted"] = omitted
        if "agentId" in raw:
            checks["agent_id"] = raw["agentId"]
        return checks

    def evaluate(self, item: DatasetItem, chat_result: ChatResult) -> ItemEvaluation:
        actual = extract_text(chat_result)
        expected: dict[str, Any] = item.expected_output if isinstance(item.expected_output, dict) else {}
        raw = chat_result.raw_response or {}
        detail: dict[str, Any] = {"actual_output": actual, **self._response_checks(item, expected, raw)}
        decided = [v for v in detail.values() if isinstance(v, bool)]
        passed = all(decided)
        # A no-data answer is a fixed text: there is nothing for the judge to grade.
        if expected.get("no_data") is not None and (expected["no_data"] or raw.get("noData") is True):
            return ItemEvaluation(passed=passed, rank_key=(int(passed), float(passed)), detail=detail)
        must_include, must_not_include, rubric = self._criteria(item.expected_output)
        return grade_rubric(
            self._positive_judge,
            self._violation_judge,
            question=item.question,
            actual=actual,
            must_include=[(f"include_{i}", c) for i, c in enumerate(must_include)],
            must_not_include=[(f"exclude_{i}", c) for i, c in enumerate(must_not_include)],
            rubric=[(f"rubric_{i}", c) for i, c in enumerate(rubric)],
            detail=detail,
            passed=passed,
        )
