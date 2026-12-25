# (C) 2026 GoodData Corporation
"""Check a dataset item without running it: no request, no host, no token, no LLM judge.

Every test kind declares its check the same way: the module that evaluates the kind has a
`validate_item(item)` that raises `ValueError`. It calls the checks a run makes before its first
request. Where a run accepts an expectation it cannot grade (a string where it reads an object, an
empty rubric), `validate_item` refuses it.

It is a module function and not a `validate` method of the evaluator, because `core/runner.py` calls
that method during a run: a stricter check there would stop items that run today.
"""

import importlib

from gooddata_eval.core.agentic._kinds import AGENTIC_KIND_MODULES
from gooddata_eval.core.evaluators import evaluator_modules
from gooddata_eval.core.models import DatasetItem


def _kind_modules() -> dict[str, str]:
    """Every registered test kind and the full name of the module that evaluates it.

    The LLM-judge kinds are listed whether or not the `llm-judge` extra is installed.
    """
    agentic = {kind: f"gooddata_eval.core.agentic.{name}" for kind, name in AGENTIC_KIND_MODULES.items()}
    return {**evaluator_modules(), **agentic}


def validate_item(item: DatasetItem) -> None:
    """Refuse an item that its test kind could not grade.

    Raises:
        ValueError: The reason: `test_kind` is blank or unknown, the kind has no validator, or the
            kind's validator refused the item.
    """
    modules = _kind_modules()
    if not item.test_kind.strip():
        raise ValueError("the item has no test_kind")
    if item.test_kind not in modules:
        raise ValueError(f"unknown test_kind {item.test_kind!r}; known: {sorted(modules)}")
    validator = getattr(importlib.import_module(modules[item.test_kind]), "validate_item", None)
    if validator is None:
        # Never a silent OK: the item was not checked.
        raise ValueError(f"test_kind {item.test_kind!r} has no validate_item in {modules[item.test_kind]}")
    try:
        validator(item)
    except ValueError:
        raise
    except Exception as exc:
        # A value of a shape the check did not expect, such as a number where it reads a list.
        raise ValueError(f"the item could not be read: {type(exc).__name__}: {exc}") from exc
