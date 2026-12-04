# (C) 2026 GoodData Corporation
"""Per-criterion LLM-judge grading shared by the rubric-scored single-shot evaluators."""

from collections.abc import Iterable, Sequence
from typing import Any, cast

from pydantic import ValidationError

from gooddata_eval.core.evaluators._llm_judge import LLMJudge, score_run
from gooddata_eval.core.evaluators.base import ItemEvaluation

# A criterion keyed by the name its verdict is stored under in `detail`.
Criterion = tuple[str, str]


def grade_rubric(
    positive_judge: LLMJudge,
    violation_judge: LLMJudge,
    *,
    question: str,
    actual: str,
    must_include: Sequence[Criterion],
    must_not_include: Sequence[Criterion],
    rubric: Sequence[Criterion],
    detail: dict[str, Any],
    passed: bool = True,
) -> ItemEvaluation:
    """Grade every criterion with one judge request each and decide the item.

    `must_include` and `must_not_include` gate the verdict, `rubric` only informs quality.
    `must_not_include` criteria are put to `violation_judge` as a presence question and
    inverted here. `detail` may already hold verdicts the caller decided without a judge,
    with `passed` carrying their outcome; every bool in it counts towards quality.

    A criterion the judge returns nothing readable for is *ungraded*: recorded without a
    bool, so it neither fails the item nor enters the quality denominator, but it cannot
    carry a pass either. When nothing that decides the item was graded, the run has no
    verdict and comes back with `error` set.
    """
    # One judge request PER CRITERION, so an unreadable response has to be confined to
    # its own criterion: letting it raise would discard every criterion already graded
    # and abandon the ones after it, losing a 7-criterion item to one bad body.
    decided_without_judge = passed
    ungraded = 0
    graded_gating = 0
    graded_rubric = 0

    def _grade(judge: LLMJudge, criterion: str, key: str, *, invert: bool = False) -> bool | None:
        nonlocal ungraded
        verdict = score_run(judge, input=question, expected_output=criterion, actual_output=actual)
        if verdict.error is not None:
            ungraded += 1
            detail[f"{key}_reason"] = f"UNGRADED: {verdict.error}"
            return None
        # invert: the violation judge answers "is the characteristic present?", so the
        # criterion is satisfied exactly when it says no.
        ok = not verdict.passed if invert else verdict.passed
        detail[key] = ok
        detail[f"{key}_reason"] = verdict.reasoning
        return ok

    # `is True`, not `is not False`: a gating criterion the judge could not grade is not
    # a failure, but it cannot carry a pass either.
    for judge, criteria, invert in ((positive_judge, must_include, False), (violation_judge, must_not_include, True)):
        for key, criterion in criteria:
            ok = _grade(judge, criterion, key, invert=invert)
            graded_gating += ok is not None
            passed = passed and ok is True

    for key, criterion in rubric:
        graded_rubric += _grade(positive_judge, criterion, key) is not None

    if ungraded:
        detail["ungraded_criteria"] = ungraded
    bool_checks = [v for v in detail.values() if isinstance(v, bool)]
    quality = sum(1 for v in bool_checks if v) / len(bool_checks) if bool_checks else 0.0

    # Keyed on the criteria that decide the verdict, not on any graded bool: rubric
    # criteria never gate `passed`, so one graded rubric line must not certify a pass
    # whose every mandatory fact went unassessed. A rubric-only item has no gating
    # criteria, so there any graded line is a verdict. A caller-decided failure already
    # is a verdict.
    gating = len(must_include) + len(must_not_include)
    judge_verdict = graded_gating if gating else graded_rubric
    if ungraded and decided_without_judge and not judge_verdict:
        return ItemEvaluation(
            passed=False,
            rank_key=(-1, quality),
            detail=detail,
            error=(
                f"judge returned no readable verdict for any of the {gating or ungraded} criterion(s) "
                "that decide this item."
            ),
        )

    return ItemEvaluation(passed=passed, rank_key=(int(passed), quality), detail=detail)


JUDGED_KEYS = ("must_include", "must_not_include", "rubric")


def needs_judge(*expected: Any) -> bool:
    """Whether any of these expectations has a criterion for the judge; code checks need none."""

    def criteria(e: dict, key: str) -> list:
        raw = e.get(key) or []
        return [c for c in (raw if isinstance(raw, list) else [raw]) if str(c).strip()]

    return any(isinstance(e, dict) and any(criteria(e, k) for k in JUDGED_KEYS) for e in expected)


class _NoJudge:
    """Stands in when no criterion needs a judge, so a base install (no `llm-judge` extra) still grades."""

    model = None

    def score(self, input: str, expected_output: str, actual_output: str) -> tuple[bool, str]:
        raise AssertionError("no criterion asked for a judge")


def rubric_judges(
    positive_steps: list[str], violation_steps: list[str], model: str | None = None, *, needed: bool = True
) -> tuple[LLMJudge, LLMJudge]:
    """The positive and the violation judge with a kind's own steps; stand-ins when `needed` is false."""
    if not needed:
        return cast(LLMJudge, _NoJudge()), cast(LLMJudge, _NoJudge())
    return LLMJudge(positive_steps, model=model), LLMJudge(violation_steps, model=model)


def validation_problems(exc: ValidationError, *, hidden: Iterable[str] = ()) -> str:
    """Pydantic's errors on one line (`format.no_heading: Extra inputs are not permitted; ...`).

    `hidden`: union branch names pydantic puts in the path (`literal[False]`), left out.
    """
    skip = set(hidden)
    return "; ".join(".".join(str(p) for p in e["loc"] if p not in skip) + f": {e['msg']}" for e in exc.errors())
