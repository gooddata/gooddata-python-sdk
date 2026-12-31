# (C) 2026 GoodData Corporation
"""Does the real agentic_general_question judge tell required facts from examples?

tests/test_agentic_general_question.py pins the wiring, not the verdict. This pins the verdict,
against tests/fixtures/general_question_calibration.json: each case is one question, one expected
output and one answer, which the judge must pass ("pass") or fail ("fail") on every run.

Run it after changing a judge prompt in core/agentic/general_question.py:

    OPENAI_API_KEY=... make calibrate-general-question

A script, not a test: CI has no OPENAI_API_KEY. Exits 1 on any mismatch.
"""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

from gooddata_eval.core.agentic.general_question import (
    GeneralQuestionJudges,
    general_question_judges,
    grade_general_question,
)
from gooddata_eval.core.config import judge_model
from gooddata_eval.core.evaluators._llm_judge import JudgeVerdict
from openai import OpenAIError

# The judge is not deterministic: a borderline answer passes some runs and fails others.
RUNS = 20
WORKERS = 24
FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "general_question_calibration.json"


class Case(TypedDict):
    label: str
    question: str
    expected_output: str
    text: str
    want: Literal["pass", "fail"]


def _case(record: Any) -> Case:
    if not isinstance(record, dict):
        raise ValueError(f"a calibration case must be an object, got {record!r}")
    for key in Case.__annotations__:
        if not isinstance(record.get(key), str):
            raise ValueError(f"{record.get('label')!r}: {key} must be a string, got {record.get(key)!r}")
    if record["want"] not in ("pass", "fail"):
        raise ValueError(f"{record['label']!r}: want must be 'pass' or 'fail', got {record['want']!r}")
    return cast(Case, record)


def _load_cases() -> list[Case]:
    """The calibration cases. Raises ValueError when there is none or one is malformed."""
    records: Any = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if not isinstance(records, list) or not records:
        raise ValueError(f"{FIXTURE} must hold a list of calibration cases")
    return [_case(record) for record in records]


def _grade_once(judges: GeneralQuestionJudges, case: Case) -> JudgeVerdict:
    """One run. A failed request leaves it ungraded, so that it does not discard the verdicts of the other cases."""
    try:
        return grade_general_question(
            judges, input=case["question"], expected_output=case["expected_output"], actual_output=case["text"]
        )
    except OpenAIError as exc:
        return JudgeVerdict(passed=False, reasoning="", error=str(exc))


def _grade(case: Case) -> list[JudgeVerdict]:
    """Every run of one case, on its own judges as in an eval run: a judge is not safe to share between threads."""
    judges = general_question_judges()
    return [_grade_once(judges, case) for _ in range(RUNS)]


def main() -> int:
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY required")
    cases = _load_cases()
    print(f"judge model: {judge_model()}, runs: {RUNS}")
    mismatches = 0
    with ThreadPoolExecutor(WORKERS) as pool:
        graded = list(pool.map(_grade, cases))
    for case, verdicts in zip(cases, graded, strict=True):
        errors = [v.error for v in verdicts if v.error is not None]
        passed = sum(v.passed for v in verdicts)
        want = RUNS if case["want"] == "pass" else 0
        # An ungraded run proves nothing, on either side.
        ok = passed == want and not errors
        mismatches += not ok
        print(
            f"{case['label'][:52]:52} want {case['want']:4}  passed {passed}/{RUNS}"
            f"{f'  ungraded {len(errors)}' if errors else ''}  {'OK' if ok else 'MISMATCH'}"
        )
        if errors:
            print(f"    first error: {errors[0]}")
    print(f"\n{'all calibration answers on the right side' if not mismatches else f'{mismatches} mismatch(es)'}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
