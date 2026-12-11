# (C) 2026 GoodData Corporation
"""Your LLM, for routing and combining: the package ships none, you pass a callable."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from gooddata_a2a_client._awaitable import settle

Purpose = Literal["route", "synthesize"]


@dataclass(frozen=True)
class LlmPrompt:
    """What the package asks your LLM.

    Attributes:
        system: The instructions.
        user: The material: the question, and workspace descriptions or answers.
        purpose: `route` or `synthesize`, so one callable can send each to a different model.
    """

    system: str
    user: str
    purpose: Purpose


LlmCallable = Callable[[LlmPrompt], str | Awaitable[str]]
"""Your LLM: takes an `LlmPrompt`, returns the model's text. A plain function runs in a worker thread."""

_FENCED = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


async def call_llm(llm: LlmCallable, prompt: LlmPrompt) -> str:
    """Call `llm` with `prompt` and return its text.

    A coroutine function is awaited; a plain function runs in a worker thread, so a blocking
    client does not stall the event loop.
    """
    if inspect.iscoroutinefunction(llm) or inspect.iscoroutinefunction(getattr(llm, "__call__", None)):
        pending = llm(prompt)
    else:
        pending = await asyncio.to_thread(llm, prompt)
    result = await settle(pending)
    if not isinstance(result, str):
        raise TypeError(f"The LLM callable returned {type(result).__name__}, not text.")
    return result


def extract_json(text: str) -> Any:
    """Return the JSON value in an LLM's text: the whole text, a fenced block, or the first object or array.

    Raises:
        ValueError: No JSON value was found.
    """
    candidates = [text.strip(), *(m.strip() for m in _FENCED.findall(text))]
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if 0 <= start < end:
            candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise ValueError("The LLM's text holds no JSON value.")
