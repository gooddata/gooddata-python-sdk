# (C) 2026 GoodData Corporation. All rights reserved.
"""Agentic document-skill evaluation runner."""

from __future__ import annotations

import copy
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any

import httpx
from gooddata_sdk.catalog.workspace.aac import aac_document_to_declarative

from gooddata_eval.core._expectation import is_exact_string
from gooddata_eval.core.agentic._clarification import ClarifyingPick, _title_key, build_clarifying_answers
from gooddata_eval.core.agentic._conversation_context import classify_reply
from gooddata_eval.core.agentic._document_figures import (
    EXPECTATION_KEY as _FIGURES_KEY,
)
from gooddata_eval.core.agentic._document_figures import (
    SCORE_NAME as _FIGURES_SCORE,
)
from gooddata_eval.core.agentic._document_figures import (
    DocumentValues,
    figure_misses,
    open_document_values,
    validate_reply_figures_document,
    validate_reply_figures_key,
)
from gooddata_eval.core.agentic._editor_takeaways import editor_takeaway_input
from gooddata_eval.core.agentic._failed_runs import build_failed_runs
from gooddata_eval.core.agentic._filters import describe_selection, same_selection, selection_of
from gooddata_eval.core.agentic._gate import (
    DEFAULT_GATE,
    EvalGate,
    gate_passed,
    log_gate_scores,
    stamp_gate_metadata,
)
from gooddata_eval.core.agentic._new_charts import (
    NEW_CHART_FILTERS_KEY,
    authored_charts,
    chart_attribute_selections,
    chart_metrics,
    new_chart_filter_misses,
    validate_new_chart_filters,
)
from gooddata_eval.core.agentic._outcome import attach_labels, failure_message_head, label_runs, mark_unscored_run
from gooddata_eval.core.agentic._run_as import run_as_token, validate_run_as
from gooddata_eval.core.agentic._trace_linker import (
    RunIdentity,
    RunTraceContext,
    SubmitTraceLink,
    conversations_to_link,
    open_item_trace,
    run_trace_link_inline,
    submit_trace_scoring,
    utc_now,
)
from gooddata_eval.core.agentic.dashboard_skill import (
    _extract_tool_result,
    _skill_activated,
    _widget_charts,
    _widgets_of,
)
from gooddata_eval.core.chat.failed_attempts import recover_failed_attempts
from gooddata_eval.core.chat.render import render_answer_text
from gooddata_eval.core.chat.sse_client import ChatClient
from gooddata_eval.core.config import DocumentFormat, ReasoningEffort, normalize_document_format
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError, LLMJudge, score_run
from gooddata_eval.core.langfuse.item_scope import item_scope
from gooddata_eval.core.models import (
    AgenticAssertionError,
    AgenticEvalOutcome,
    ChatResult,
    DatasetItem,
    ReasoningStepEvent,
    ToolCallEvent,
    build_latency_breakdown,
    shift_and_index_events,
)
from gooddata_eval.core.takeaway.http_client import TakeawayClient, is_transient
from gooddata_eval.core.timing import PhaseTimings, log_timer, sum_timings

_DEFAULT_K = 1
# Same slack as the dashboard skill: the simulated reply is fixed, so the extra rounds only
# absorb a turn that answered without drafting.
_DEFAULT_MAX_ITERATIONS = 4

_DRAFT_TOOL = "draft_document"
_BUILDER_SKILL = "document_builder"
_EDITOR_SKILL = "document_editor"
_PART_TYPE = "document"
_SET_SKILLS_TOOL = "set_skills"
# The Report names gen-ai sent before Publisher's Document names. Any of them on the wire means
# some part of the chain was not switched over.
_LEGACY_PART_TYPE = "report"
_LEGACY_PART_KEYS = ("report", "report_ref", "base_report_id", "saved_report_id")
_LEGACY_DRAFT_TOOL = "draft_report"
_LEGACY_TOOLS = frozenset({_LEGACY_DRAFT_TOOL, "list_report_layouts"})
_LEGACY_SKILL = "report_builder"
# The copilot's own rule: a document opens with a cover and has at least one content page.
_COVER_PAGE = "cover"
_CONTENT_PAGE = "content"
_EXPECTATION_KEYS = frozenset(
    {
        "period",
        "visualizations",
        "narrative",
        "expects_clarification",
        "asked_first_required",
        "asked_first_forbidden",
        "clarification_reply",
        "rework",
        "filters",
        "must_not_contain",
        "page_titles",
        "chart_periods",
        "new_chart_period",
        NEW_CHART_FILTERS_KEY,
        "expected_skill",
        "setup_turns",
        "page_templates",
        "reply",
        "clarifying_answers",
        "expects_no_draft",
        "run_as",
        "reply_figures_in_scope",
        "or_drafts_filtered_pages",
    }
)
# A period the item states relative to the day of the run: the last completed one of these, as absolute dates.
# AaC has no half-year granularity, so "the last completed half-year" can only be graded this way.
_LAST_COMPLETED_PERIODS = frozenset({"MONTH", "QUARTER", "HALF_YEAR", "YEAR"})
_PERIOD_MONTHS = {"MONTH": 1, "QUARTER": 3, "HALF_YEAR": 6, "YEAR": 12}
# What an item that also accepts a draft at once over filtered pages states only for its asking branch.
_ASKING_BRANCH_KEYS = (
    "visualizations",
    "expects_clarification",
    "asked_first_required",
    "clarification_reply",
    "clarifying_answers",
)
# What an item that expects no draft cannot state: each describes the draft, or a question answered on the way to one.
_DRAFT_KEYS = (
    "period",
    "visualizations",
    "narrative",
    "expects_clarification",
    "asked_first_required",
    "asked_first_forbidden",
    "clarification_reply",
    "clarifying_answers",
    "rework",
    "filters",
    "must_not_contain",
    "page_titles",
    "chart_periods",
    "new_chart_period",
    NEW_CHART_FILTERS_KEY,
    "page_templates",
)
_REWORK_KEYS = frozenset(
    {
        "base_document_id",
        "keeps_pages",
        "page_charts",
        "new_page_charts",
        "title",
        "filters",
        "removes_pages",
        "page_order",
        "rebuilt_pages",
        "page_titles",
        "page_background",
        "page_kinds",
        "hidden_pages",
        "takeaway_instructions",
        "keeps_layout_ids",
    }
)
# A page token names a page of the draft: an open-document page id (the page itself when kept, the page
# that replaces it when reworked) or ``chart:<visualization id>`` (the first visible page showing the chart).
_CHART_TOKEN = "chart:"
# A must_not_contain id is a bare visualization id: a page token or an object ref around it matches no chart.
_CHART_ID_PREFIXES = (_CHART_TOKEN, "visualization/")
# The document skill asks for a choice without a question mark ("...has no data for that period. Choose how to
# proceed: Drop the page / Change the period / Keep it as it is"), which classify_reply reads as a stop. Only a
# choice put to the user counts: an imperative opening a sentence or a list item, or after a comma ("..., choose
# another period"), or following "you can", "until you" or "I need you to", that chooses how / whether / what /
# which or another / a different option; "please choose / decide" and "if you choose / decide" with one of those
# objects or "a", "one", "between"; "...needs your choice(s) / decision(s)" or "a choice / decision (from you)";
# "...needs a choice / decision" (or one "on <something>") followed by a colon, a dash, "Options" or a parenthesis
# holding an "or", and then alternatives ("or", a list; after "Options:" a comma too; bold around "Options" and its
# colon too); none of these when nothing (here, else) / anything (else, that) or no longer needs it, nor "needs your
# decision" when the subject opening the clause denies it ("No page needs ...") and no exception follows, nor a decision
# someone else owes ("needs a decision from the board", "...needs a decision: the board meets Friday"); "tell me
# whether", "tell me how" but not "how else", and "tell me which / what" but not followed by "other", "else", "more"
# or "additional", an offer of more work; and an offer of alternatives whose first one does one of
# ``_OFFER_FIRST_VERBS`` or ``_PERIOD_FIRST_OPTION`` and whose option after an "or" does one of ``_OFFER_VERBS`` ("I can leave the page empty, or
# omit it", "I can leave the page out, keep it as an empty page or try another period", "I could either remove the
# page or keep it"), but not one a condition opens ("If I can drop the page, or hide it, ...") nor a statement of what
# the copilot can do ("I can keep, drop, or hide pages any time", "I can remove charts from any document, or change their
# period", "I can keep trying or pick this up later").
# Not a negated need ("No need to tell me which") nor, for a bare imperative, the copilot's own plan in the future
# tense (``_asks_for_choice``).
_NOT = (
    r"(?<!not\s)(?<!n't\s)(?<!n’t\s)(?<!never\s)(?<!no\sneed\sto\s)(?<!not\sneed\sto\s)"
    r"(?<!don't\sneed\sto\s)(?<!don’t\sneed\sto\s)(?<!have\sto\s)(?<!for\syou\sto\s)"
)
# A need nobody in particular has: "anything that needs your decision", "nothing here needs a decision from you".
_NOT_ANYONE = (
    r"(?<!anything\s)(?<!anything\sthat\s)(?<!anything\selse\s)(?<!anything\selse\sthat\s)(?<!nothing\s)"
    r"(?<!nothing\shere\s)(?<!nothing\selse\s)(?<!no\slonger\s)"
)
# "Needs your decision" (or "a decision from you") denied by the subject opening its clause, in a short form: "no" or
# "neither" and a noun of one or two words, "none (of the ...)" or "nothing (else) (in ...)", then "needs" ("No page /
# Neither page nor chart / None of the pages / Nothing in it / There is nothing that needs your decision"). A "no"
# anywhere else denies nothing: "No data for Q3 means the page needs a decision: ...", "The page returned no data and
# needs your decision", "No data. It needs your decision".
_WORD = r"[\w’'-]+(?:\.[\w’'-]+)*\.?"
_NOUN = _WORD + r"(?:\s+" + _WORD + r")?"
_DENYING_SUBJECT_RE = re.compile(
    r"[\W_]*(?:(?:and|but|so|yet|here|there\s+is|there\s+are|there['’]s)[\W_]+)*[*_]*"
    r"(?:(?:no|neither)[*_]*\s+" + _NOUN + r"(?:\s+(?:or|nor)\s+" + _NOUN + r")?"
    r"(?:\s+(?:in|on|of)\s+" + _NOUN + r")?"
    r"|none(?:[*_]*\s+of\s+(?:the|these|those|its|your|them|it|this|that)\b(?:\s+" + _NOUN + r")?)?"
    r"|nothing(?:[*_]*\s+(?:else|at\s+all|more|further|yet)\b)?(?:\s+(?:in|on|of)\b(?:\s+" + _NOUN + r")?)?"
    r")[*_]*(?:\s+that)?\s+",
    re.IGNORECASE,
)
_CHOICE_OBJECTS = r"(?:how|whether|what|which|another|a\s+different|different|a\s+new|other)\b"
_VERB = r"[*_]*(?:choose|decide)[*_]*\s+"
# What the first option of an offer does: "I can leave the page out", "I can skip the page". All but "keep" act on the
# page.
_PAGE_VERBS = r"(?:leave|remove|drop|omit|hide|skip)\b"
_OFFER_FIRST_VERBS = r"(?:keep\b|" + _PAGE_VERBS + r")"
# A first option on the period, with a period word at most three words on: "I can use another period", "I can switch to
# a different time range", "I can use rolling 12 months", "I can use a narrower range of dates"; "I can try again next
# month" (a time to try, not a period), "I can use a wide range of charts" or "I can change chart types" offers none.
_PERIOD_WORD = (
    r"(?:period|time\s*range|date\s+range|range(?!s?\s+of\b(?!\s+(?:dates?|days|weeks|months|quarters|years|time)\b))"
    r"|time\s*frame|months?|quarters?|years?|half-years?|weeks?)s?\b"
)
_PERIOD_FIRST_OPTION = (
    r"(?:try\s+(?:[\w’'-]+\s+){0,3}?(?<!\bnext\s)(?<!\bthis\s)(?<!\bcoming\s)(?<!\bfollowing\s)"
    + _PERIOD_WORD
    + r"|(?:use|(?:change|switch)(?:\s+to)?)\s+(?:[\w’'-]+\s+){0,3}?"
    + _PERIOD_WORD
    + r")"
)
# What an option after "or" does: "or try another period", "or use a different time range", "or keep it".
_OFFER_VERBS = r"(?:" + _OFFER_FIRST_VERBS + r"|try|use|pick|change|show|move|switch|select)\b"
# "Keep" going on with its work is a statement of what the copilot can do, not an option, unless the option after "or"
# acts on the page (``_PAGE_VERBS``, ``_ON_THE_PAGE_RE``): "I can keep trying or pick this up later" offers nothing, "I
# can keep looking for data, or drop the page" offers.
_KEEP_GOING = (
    r"(?:(?<=keep)(?=(?P<keep_going>[*_]*\s+(?:trying|going|working|looking|checking|refining|iterating|searching"
    r"|waiting|retrying|digging)\b)))?"
)
_PAGE_VERB_RE = re.compile(_PAGE_VERBS, re.IGNORECASE)
# "Keep", "show" or "move" the page, a chart, the draft, "it" or "them" acts on the page too: "I can keep looking for
# data, or keep the page empty" offers.
_ON_THE_PAGE_RE = re.compile(
    r"(?:keep|show|move)[*_]*\s+(?:(?:the|this|that)\s+(?:[\w-]+\s+)?(?:pages?|charts?|draft)|it|them)\b", re.IGNORECASE
)
# Words between "or" and the option's verb: "or just keep it", "or I'll try another period", "or, if you'd like, keep it".
_OR_HEDGE = (
    r"(?:(?:just|else|alternatively|maybe|perhaps|instead|simply|rather|then)[\s,]+)?"
    r"(?:(?:I|you|we)\s+(?:can|could|will|would)\s+|I['’](?:ll|d)\s+)?"
    r"(?:if\s+you(?:['’]d)?\s+(?:prefer|like|want)[\s,]+)?"
)
_DOCUMENT_ASKS_RE = re.compile(
    # A bare imperative: at a sentence start, a list item ("- ", "* ") or after a comma. Checked for the copilot's plan.
    r"(?P<imperative>(?:^\s*(?:[-*•]\s+)?|[.!:;]\s+|,\s*(?:(?:or|so|then)\s+)?)" + _VERB + _CHOICE_OBJECTS + r")"
    r"|(?P<you>(?:\byou\s+(?:can|could|may|need\s+to)\s+|\b(?:until|once|before)\s+you\s+|"
    + _NOT
    + r"\bneed\s+you\s+to\s+)"
    + _VERB
    + _CHOICE_OBJECTS
    + r")|\b(?:please|if\s+you)\s+"
    + _VERB
    + r"(?:how|whether|what|which|another|different|other|between|one|an?\b)"
    r"|"
    + _NOT
    + _NOT_ANYONE
    + r"(?P<yours>\bneeds?\s+(?:your\s+[*_]*(?:choice|decision)s?|a\s+[*_]*(?:choice|decision)[*_]*\s+\(?from\s+you)\b)"
    r"|(?P<needs>" + _NOT + _NOT_ANYONE + r"\bneeds?\s+a\s+[*_]*(?:choice|decision)[*_]*(?:\s+on\s+[^.:?!\n]{1,40}?)?"
    r"[*_\s]*(?:[:\u2014\u2013]|\s-\s|\((?=[^)\n]*\bor\b)|(?P<options>\.[*_]*\s+[*_]*Options\b)))"
    r"|(?P<tell>" + _NOT + r"\btell\s+me\s+(?:(?:which|what)\b"
    r"(?![\W_]*(?:if\s+anything[\W_]+)?(?:other|else|more|additional)\b)|whether\b|how\b(?![\W_]*else\b)))"
    # The offer matches up to its first verb only, so an ask inside its options ("tell me which") is still found.
    r"|(?P<offer>\b(?:I|we)\s+(?:can|could)\s+(?:(?:either|also|just|simply|still|\w+ly)\s+){0,2}[*_]*"
    + r"(?:"
    + _OFFER_FIRST_VERBS
    + _KEEP_GOING
    + r"|(?P<period>"
    + _PERIOD_FIRST_OPTION
    + r")))(?=(?P<offer_options>[^.?!\n]*?)[\s,;(*_](?:and/)?or[*_]*[\s,]+"
    + _OR_HEDGE
    + r"[*_]*(?P<last_option>"
    + _OFFER_VERBS
    + r"))",
    re.IGNORECASE | re.MULTILINE,
)
# The copilot's own plan ("I'll draft it, choose which charts fit", "Let me check the data, then decide which
# pages to include"), after an opener.
_OWN_PLAN_RE = re.compile(
    r"\W*(?:(?:sure|okay|ok|alright|got\s+it|then|first)\W+)?"
    r"(?:I['’]ll|I\s+will|we['’]ll|we\s+will|let\s+me(?!\s+know\b)|let['’]s|I['’]m\s+going\s+to|I\s+am\s+going\s+to)\b",
    re.IGNORECASE,
)
# A period that ends a sentence: not one before a lowercase word ("avg. order value", "U.S. sales"), nor after
# "e.g.", "i.e.", "vs.", "approx." or "avg.", nor after a month, "No." or "Fig." before a number ("Jan. 2030").
_SENTENCE_PERIOD = (
    r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)(?<!\bapprox)(?<!\b[Aa]vg)"
    r"(?!(?:(?<=\bJan)|(?<=\bFeb)|(?<=\bMar)|(?<=\bApr)|(?<=\bJun)|(?<=\bJul)|(?<=\bAug)|(?<=\bSep)|(?<=\bSept)"
    r"|(?<=\bOct)|(?<=\bNov)|(?<=\bDec)|(?<=\bNo)|(?<=\bFig))\.\s+\d)\.(?!\s+[a-z])"
)
# A colon starts what follows as its own sentence: "I'll hold off on drafting: choose whether ..." asks.
_SENTENCE_START_RE = re.compile(r"(?:[!?;:]|" + _SENTENCE_PERIOD + r")\s+|\n")
# "No page needs your decision except page 3: drop it or keep it" still asks about page 3.
_EXCEPTION_RE = re.compile(r"\b(?:except|apart\s+from|other\s+than|besides|only)\b", re.IGNORECASE)
_CLAUSE_START_RE = re.compile(r"[,;:!?]\s*|" + _SENTENCE_PERIOD + r"[*_]*\s+|\n")
# After a condition, "tell me which" offers more work ("If you want another breakdown, tell me which one"), as the
# shared reader (``_conversation_context``) reads it; "tell me whether / how / what" after one still asks.
_CONDITION_RE = re.compile(r"\bif\s+you\b", re.IGNORECASE)
_TELL_WHICH_RE = re.compile(r"tell\s+me\s+which\b", re.IGNORECASE)
# "You can choose another period later in the editor" is advice on what the user may do on their own; "you need to
# choose" is not, nor a time word in another clause ("…, for example one later in 2024, or drop the page").
_YOU_MAY_RE = re.compile(r"you\s+(?:can|could|may)\b", re.IGNORECASE)
_ON_THEIR_OWN_RE = re.compile(r"\b(?:later|any\s*time|in\s+the\s+editor)\b", re.IGNORECASE)
# A conjunction right before an "I can" offer makes it a condition, not an offer: "If I can drop the page, or hide it",
# "Before I can drop the page, or hide it, ...". "As", "since" and "because" give a reason only when they open the
# sentence: "Let me know which you prefer, as I can drop the page, or keep it" offers.
_CONDITION_BEFORE_RE = re.compile(
    r"\b(?:if|even\s+if|once|when|whenever|while|unless|now\s+that|whether|although|though|where|wherever|before|"
    r"after|until|so\s+that)[\W_]*\Z",
    re.IGNORECASE,
)
_REASON_OPENS_RE = re.compile(r"[\W_]*(?:as|since|because)[\W_]*", re.IGNORECASE)
# What the copilot can do in general, not alternatives for this draft: options that are only verbs ("I can keep, drop,
# or hide pages", "I can keep or remove charts"), or "any time" / "in the editor" in the options, up to a clause with a
# subject of its own: "I can drop the page, or keep it empty, any time." offers nothing, while "I can drop the page, or
# keep it empty, and you can change it in the editor." asks.
_OFFER_VERB_ONLY_RE = re.compile(r"(?:[\W_]*" + _OFFER_VERBS + r")*[\W_]*", re.IGNORECASE)
_IN_GENERAL_RE = re.compile(
    r"\b(?:any\s*time(?!\s+(?:range|period|frame|span|window)\b)|in\s+the\s+editor)\b", re.IGNORECASE
)
# "In the editor" inside a clause with a subject of its own tells where that subject acts, not the copilot: "I can leave
# the page empty so you can fill it in the editor, or omit it." offers. "Any time" stays general there: "I can drop a page
# or keep it empty if you want any time." offers nothing.
_OWN_SUBJECT_CLAUSE_RE = re.compile(
    r"\b(?:so(?:\s+that)?|if|when|once|because|since|while|until)\s+(?:you|I|we|they)\b[^,;:.!?\n]*", re.IGNORECASE
)
_IN_THE_EDITOR_RE = re.compile(r"in\s+the\s+editor", re.IGNORECASE)
# An object no draft holds: "I can remove charts from an existing document, or change their period" says what the copilot
# can do in any document; "I can remove the chart from the document, or keep it", "I can remove the page from your
# document, or keep it empty" (the draft), "I can keep all report pages, or drop the empty one" (its parts) and "I can
# use the other dashboard's period, or drop the page" offer; "from any document pages" stays general.
_DRAFT_PARTS = (
    r"(?:pages?|sections?|slides?|widgets?|visuali[sz]ations?|tables?|kpis?|headings?|filters?|charts?|titles?"
    r"|layouts?)"
)
_GENERAL_OBJECT_RE = re.compile(
    r"\b(?<!\bthe\s)(?<!\bthis\s)(?<!\bthat\s)(?:(?:any|every|an?\s+existing|existing|other)\s+(?:[\w-]+\s+)?"
    r"(?:documents?|dashboards?|reports?|workspaces?)\b"
    r"|all\s+(?:[\w-]+\s+)?(?:documents?|dashboards?|reports?|workspaces?)\b(?!\s+" + _DRAFT_PARTS + r"\b))"
    r"|\b(?:from|in|to|across)\s+(?:(?:an?|any)\s+documents?|your\s+documents)\b",
    re.IGNORECASE,
)
_CLAUSE_END_RE = re.compile(r"[,;:.!?]|\n")
_NEW_CLAUSE_RE = re.compile(
    r"(?:[,;:]|\s(?:[\u2013\u2014]|-{1,2})\s|[\u2013\u2014])\s*(?:(?:and|but|so|then)\s+)?(?:you|I|we|it|they|this|that)\b|\n",
    re.IGNORECASE,
)
_VERB_RE = re.compile(r"choose|decide", re.IGNORECASE)
# What follows "needs a choice:" offers the user alternatives: an "or" in the sentence it opens, or a list that starts
# there, both read from the first text after the colon (on the next line or paragraph too). Commas alone are no
# alternatives: they also set off a detail or a date ("the board meets on Friday, March 6, 2026"), except after
# "Options:"; nor is an "or" in a later sentence ("...the board meets Friday. I drafted the rest, or most of it."),
# nor one that opens the text ("a decision (or two)"), nor a list after a statement.
_LEADING_RE = re.compile(r"(?:[\s:]|\*\*|__)*")
_SENTENCE_END_RE = re.compile(r"(?:[!?]|" + _SENTENCE_PERIOD + r")(?:\s|$)|\n")
_COMMA_RE = re.compile(r",")
_OPTIONS_COLON_RE = re.compile(r"[*_]*(?:\s+are)?\s*[*_]*:")
_OR_RE = re.compile(r"\bor\b", re.IGNORECASE)
_LIST_ITEM_RE = re.compile(r"(?:[-*•]|\d+[.)])\s")


def _offers_alternatives(text: str, start: int, *, options: bool) -> bool:
    """Whether the text from ``start``, right after "needs a choice" and its colon, dash, "Options" or opening
    parenthesis, puts alternatives to the user.

    ``options``: the alternatives follow "Options:", so a comma between them counts as well.
    """
    leading = _LEADING_RE.match(text, start)
    start = leading.end() if leading else start
    if _LIST_ITEM_RE.match(text, start):
        return True
    sentence_end = _SENTENCE_END_RE.search(text, start)
    end = sentence_end.start() if sentence_end else len(text)
    alternative = _OR_RE.search(text, start + 1, end)
    return alternative is not None or (options and _COMMA_RE.search(text, start, end) is not None)


def _in_general(text: str, start: int, end: int) -> bool:
    """Whether "any time", "in the editor" outside a clause with its own subject, or an object no draft holds ("any
    document") stands between ``start`` and ``end``."""
    if _GENERAL_OBJECT_RE.search(text, start, end):
        return True
    own = [m.span() for m in _OWN_SUBJECT_CLAUSE_RE.finditer(text, start, end)]
    return any(
        not (_IN_THE_EDITOR_RE.match(hit.group(0)) and any(begin <= hit.start() < stop for begin, stop in own))
        for hit in _IN_GENERAL_RE.finditer(text, start, end)
    )


def _asks_for_choice(text: str) -> bool:
    """Whether the text puts a choice to the user.

    A bare imperative ("..., choose another period") in a sentence that states the copilot's own plan ("I'll …",
    "Let me …") is not a question; nor is "tell me which" after a condition in its sentence, nor "...needs a
    choice:" with no alternative after it (``_offers_alternatives``), nor "needs your decision" whose subject,
    opening its clause in a short form, denies it ("No page needs your decision"), unless an exception follows in
    the sentence ("... except page 3: drop it or keep it"), nor "you can / could / may choose" with "later", "any
    time" or "in the editor" in the same clause, nor an "I can" offer after a conjunction such as "if" or
    "once", nor "I can keep trying" (``_KEEP_GOING``) unless the option after "or" acts on the
    page, nor one with options that are only verbs, an object no draft holds ("any document", in a first option
    on the period too) or "any time" / "in the editor" (outside a clause of the user's) in its options. A first
    option of "try", "use", "change" or "switch" counts only on a period ("I can use another period"). Every other form
    names the user and counts wherever it stands.
    """
    for match in _DOCUMENT_ASKS_RE.finditer(text):
        if match.group("yours") is not None:
            clause_start = max((m.end() for m in _CLAUSE_START_RE.finditer(text, 0, match.start())), default=0)
            sentence_end = _SENTENCE_END_RE.search(text, match.end())
            exception = _EXCEPTION_RE.search(text, match.end(), sentence_end.start() if sentence_end else len(text))
            if exception is None and _DENYING_SUBJECT_RE.fullmatch(text, clause_start, match.start()):
                continue
        if match.group("needs") is not None:
            options = match.group("options") is not None and _OPTIONS_COLON_RE.match(text, match.end()) is not None
            if _offers_alternatives(text, match.end(), options=options):
                return True
            continue
        sentence_start = max((m.end() for m in _SENTENCE_START_RE.finditer(text, 0, match.start() + 1)), default=0)
        if match.group("tell") is not None:
            offer = _TELL_WHICH_RE.match(text, match.start()) and _CONDITION_RE.search(
                text, sentence_start, match.start()
            )
            if not offer:
                return True
            continue
        if match.group("you") is not None:
            clause_end = _CLAUSE_END_RE.search(text, match.end())
            advice = _YOU_MAY_RE.match(text, match.start()) and _ON_THEIR_OWN_RE.search(
                text, match.end(), clause_end.start() if clause_end else len(text)
            )
            if not advice:
                return True
            continue
        if match.group("offer") is not None:
            starts = [m.end() for m in _SENTENCE_START_RE.finditer(text, 0, match.start())]
            opens = starts[-1] if starts else 0
            sentence_end = _SENTENCE_END_RE.search(text, match.end())
            condition = _CONDITION_BEFORE_RE.search(text, opens, match.start()) or _REASON_OPENS_RE.fullmatch(
                text, opens, match.start()
            )
            # An "or" after a clause with its own subject joins that clause, not the offer: "I can keep the page, and it
            # is ready to print or show to your team." offers nothing.
            joined_later = _NEW_CLAUSE_RE.search(text, match.end(), match.start("last_option"))
            options_end = sentence_end.start() if sentence_end else len(text)
            new_clause = _NEW_CLAUSE_RE.search(text, match.end("last_option"), options_end)
            options_end = new_clause.start() if new_clause else options_end
            # a period option holds its object, so the options between it and "or" may be empty, and the general-object
            # check reads from the offer's start: "I can change any document's period, or keep it" offers nothing
            verb_only = match.group("period") is None and _OFFER_VERB_ONLY_RE.fullmatch(match.group("offer_options"))
            in_general = verb_only or _in_general(text, match.start(), options_end)
            on_the_page = _PAGE_VERB_RE.match(text, match.start("last_option")) or _ON_THE_PAGE_RE.match(
                text, match.start("last_option")
            )
            keeps_going = match.group("keep_going") is not None and not on_the_page
            if not condition and not in_general and not joined_later and not keeps_going:
                return True
            continue
        if match.group("imperative") is None:
            return True
        # The sentence holding the verb: the match itself may open with the period that ends the sentence before.
        verb_match = _VERB_RE.search(text, match.start(), match.end())
        verb = verb_match.start() if verb_match else match.start()
        starts = [m.end() for m in _SENTENCE_START_RE.finditer(text, 0, verb)]
        if not _OWN_PLAN_RE.match(text, starts[-1] if starts else 0):
            return True
    return False


# Why a no-draft run is left ungraded when its turn's retried attempts cannot be read: not the judge's fault.
_UNREADABLE_ATTEMPTS = "the retried attempts could not be read back"
# What the draft result's ``templates_used`` names for a page it left as it was.
_KEPT_TEMPLATE = "kept"
_INSTRUCTION_STATES = frozenset({"kept", "changed"})
_PAGE_KINDS = frozenset({"cover", "section", "content"})
_TITLE_WIDGET_IDS = frozenset({"pageTitle", "coverTitle", "sectionTitle"})
# The background keys of a page's style, as gen-ai's document content names them.
_BACKGROUND_KEYS = frozenset(
    {
        "background_color",
        "background_opacity",
        "background_image",
        "background_image_opacity",
        "background_fit",
        "background_horizontal_align",
        "background_vertical_align",
        "background_offset",
        "background_offset_top",
        "background_offset_right",
        "background_offset_bottom",
        "background_offset_left",
    }
)
# A date filter's range keys, compared even when a rework item leaves them out: an all-time filter
# spells itself by leaving `from` and `to` out, so a drafted range must not pass it, and an offset
# means nothing without its granularity, so a range stated without one must not pass any granularity.
_DATE_FILTER_RANGE_KEYS = ("granularity", "from", "to")
# What a filter applies to, which a rework item must state: the label and selection of an attribute
# filter, and the date dataset of a date filter. A type not listed here is rejected, so a misspelt type
# does not read as a copilot regression and a filter of another kind is not compared on its type alone.
_REQUIRED_FILTER_KEYS = {"attribute_filter": ("using", "state"), "date_filter": ("date",)}
# A v2 draft arrives as AaC, where a relative period is `{granularity, from, to}` and an absolute one
# is `{from, to}`: the granularity is what tells them apart. These are the names the code converter
# writes; it reads `WEEK` too but writes it as `WEEK_US`, so a fixture stating `WEEK` could never match.
_AAC_PERIOD_GRANULARITIES = frozenset(
    {
        "SECOND",
        "MINUTE",
        "HOUR",
        "DAY",
        "WEEK_US",
        "MONTH",
        "QUARTER",
        "YEAR",
        "FISCAL_MONTH",
        "FISCAL_QUARTER",
        "FISCAL_YEAR",
    }
)
# Template tokens the document renders at export time ({documentName}, {periodStart}, ...).
_PLACEHOLDER_RE = re.compile(r"\{\w+\}")
_SUMMARY_SLOT = "summary"
_V2 = "2"
_V3 = "3"
_V2_HEADING_WIDGETS = frozenset({"title", "heading"})
_V2_TAKEAWAY_WIDGET = "takeaway"
# The draft_document result field listing the pages whose takeaway the copilot left for the editor
# to write from the data.
_EDITOR_PAGES_KEY = "takeaway_editor_page_ids"

_REPLY_EVALUATION_STEPS = [
    "The actual output is the chat reply the copilot wrote in the turn the document was graded on.",
    "The EXPECTED OUTPUT has one line per statement: REQUIRED lines the reply must say, FORBIDDEN lines it must "
    "not say. 'REQUIRED: none' means nothing is required; a FORBIDDEN line is never a requirement.",
    "Check that the reply says each REQUIRED statement; the same meaning in other words counts.",
    "Fail the output if the reply says any FORBIDDEN statement, in any wording or language.",
    "Judge only what the reply says, not whether it is true of the document.",
]
# reply.every_turn: a statement may be in any turn, the question that asked first or the reply beside the draft.
_EVERY_TURN_REPLY_EVALUATION_STEPS = [
    "The actual output is every chat reply the copilot wrote from the item's question on, in order, each under "
    "'Turn N:'.",
    *_REPLY_EVALUATION_STEPS[1:],
    "A REQUIRED statement counts when any turn says it.",
]
_NARRATIVE_EVALUATION_STEPS = [
    "The actual output is a document rendered as text: its title, period, and per page the heading, "
    "the chart ids it shows and the written summaries.",
    "Check that the summaries address what the INPUT asked the document to cover, as the EXPECTED OUTPUT describes.",
    "Check that each page's summary fits that page's heading and charts.",
    "Check that the summaries speak to the document's period and do not contradict each other.",
    "Fail the output if any summary is placeholder, unfinished or boilerplate text.",
]


def _extract_document_part(chat_result: ChatResult) -> dict | None:
    """The last ``document`` part of the turn, read back from ``unhandled_parts`` by type.

    The last one, because a turn that drafts and then refines leaves the refined version as
    the one the user sees.
    """
    for part in reversed(chat_result.unhandled_parts):
        if isinstance(part, dict) and part.get("type") == _PART_TYPE:
            return part
    return None


def legacy_wire_names(parts: list[dict], tool_call_events: list[ToolCallEvent]) -> list[str]:
    """Every Report name the run saw on the wire, in the order it saw them, each named once."""
    found: list[str] = []
    for tc in tool_call_events:
        if tc.function_name in _LEGACY_TOOLS:
            found.append(f"tool {tc.function_name!r}")
        elif tc.function_name == _SET_SKILLS_TOOL:
            # The arguments too: a refused call naming the old skill still shows the prompt names it.
            arguments = tc.parsed_arguments()
            requested = arguments.get("skill_names") if isinstance(arguments, dict) else None
            result_data = tc.parsed_result()
            payload = result_data.get("data", result_data) if isinstance(result_data, dict) else None
            activated = payload.get("skills_to_activate") if isinstance(payload, dict) else None
            if any(isinstance(skills, list) and _LEGACY_SKILL in skills for skills in (requested, activated)):
                found.append(f"skill {_LEGACY_SKILL!r}")
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("type") == _LEGACY_PART_TYPE:
            found.append(f"part type {_LEGACY_PART_TYPE!r}")
        if part.get("type") not in (_PART_TYPE, _LEGACY_PART_TYPE):
            continue
        found.extend(f"part key {key!r}" for key in _LEGACY_PART_KEYS if key in part)
        for key in (_PART_TYPE, _LEGACY_PART_TYPE):
            document = part.get(key)
            if isinstance(document, dict) and document.get("type") == _LEGACY_PART_TYPE:
                found.append(f"document type {_LEGACY_PART_TYPE!r}")
    return list(dict.fromkeys(found))


def _is_v2(document: dict) -> bool:
    return document.get("version") == _V2


def _pages(document: dict) -> list[Any]:
    """Every page in order, hidden ones included.

    v2, as code or in its declarative form at version "3", keeps them in ``content``, read from the
    top level when ``content`` is missing, either as ``pages`` or grouped into ``sections`` that read
    as one list; ``sections`` wins when both are there.
    """
    if document.get("version") not in (_V2, _V3):
        return document.get("pages") or []
    content = document.get("content")
    container = content if isinstance(content, dict) else document
    sections = container.get("sections")
    if isinstance(sections, list):
        return [page for section in sections if isinstance(section, dict) for page in section.get("pages") or []]
    return container.get("pages") or []


def _visible_pages(document: dict) -> list[Any]:
    """The pages a reader sees: a v2 page with ``visible: false`` is out of the viewer, exports and numbering."""
    return [page for page in _pages(document) if not (isinstance(page, dict) and page.get("visible") is False)]


def _nodes(node: Any) -> Iterator[dict]:
    """Every node of a page layout in document order.

    v1 nests through ``row`` and ``column`` lists as gen-ai does; v2 containers hold ``children``.
    """
    if not isinstance(node, dict):
        return
    yield node
    for key in ("row", "column", "children"):
        children = node.get(key)
        if isinstance(children, list):
            for child in children:
                yield from _nodes(child)


def _page_kind(page: dict) -> str:
    """A page's kind; gen-ai reads a page without one as a content page."""
    return str(page.get("kind") or _CONTENT_PAGE)


def _visualization_id(node: dict) -> str | None:
    """The node's visualization id: a string in v1 and as-code, ``{"identifier": ...}`` in the v2 API."""
    reference = node.get("visualization")
    if isinstance(reference, dict):
        reference = reference.get("identifier")
    return reference if isinstance(reference, str) else None


def _heading(node: dict) -> str | None:
    if node.get("type") in _V2_HEADING_WIDGETS:
        return _written(node.get("markdown"))
    return _written(node.get("heading"))


def _page_visualizations(page: Any) -> set[str]:
    """Every visualization id placed in one page's layout."""
    if not isinstance(page, dict):
        return set()
    return {
        visualization for node in _nodes(page.get("layout")) if (visualization := _visualization_id(node)) is not None
    }


def _page_title(page: Any) -> str | None:
    """The text of the page's title widget, None when it has none."""
    if not isinstance(page, dict):
        return None
    for node in _nodes(page.get("layout")):
        if node.get("type") == "title" and node.get("id") in _TITLE_WIDGET_IDS:
            text = node.get("markdown")
            return text.strip() if isinstance(text, str) and text.strip() else None
    return None


def _shows_text_anew(page: dict, open_page: dict | None, text: str) -> bool:
    """Whether a widget of the draft page shows ``text`` as its whole text, and no widget of the open page but its
    title did: a chart heading that always repeated the title is the user's, and "Sales" inside a caption is no title.
    """

    def plain(markdown: str) -> str:
        return markdown.strip().strip("#*_ ").strip()

    title = plain(text)
    if not title:
        # Formatting alone ("**") is no title a heading could repeat.
        return False
    before = [
        plain(node["markdown"])
        for node in _nodes((open_page or {}).get("layout"))
        if isinstance(node.get("markdown"), str)
        and not (node.get("type") == "title" and node.get("id") in _TITLE_WIDGET_IDS)
    ]
    return title not in before and any(plain(markdown) == title for markdown in _widget_texts(page))


def _widget_texts(page: dict) -> list[str]:
    """The markdown of every widget on the page."""
    return [node["markdown"] for node in _nodes(page.get("layout")) if isinstance(node.get("markdown"), str)]


def _instruction(generation: Any) -> str | None:
    text = generation.get("instructions") if isinstance(generation, dict) else None
    return text if isinstance(text, str) and text.strip() else None


def _page_instruction(page: Any) -> str | None:
    """The page's own takeaway instruction: its takeaway widget's ``generation.instructions``."""
    if not isinstance(page, dict):
        return None
    for node in _nodes(page.get("layout")):
        if node.get("type") == _V2_TAKEAWAY_WIDGET and (text := _instruction(node.get("generation"))) is not None:
            return text
    return None


def _document_instruction(document: Any) -> str | None:
    """The document's takeaway instruction: ``content.defaults.takeaway.generation.instructions``."""
    content = document.get("content") if isinstance(document, dict) else None
    defaults = content.get("defaults") if isinstance(content, dict) else None
    takeaway = defaults.get("takeaway") if isinstance(defaults, dict) else None
    return _instruction(takeaway.get("generation") if isinstance(takeaway, dict) else None)


def _replacements(draft_arguments: dict | None, tool_result: dict | None) -> dict[str, str]:
    """Open-document page id -> id of the draft page that replaces it.

    The draft call lists its pages in order, each keeping or replacing a page of the open document, and
    its result lists the page ids in the same order. Empty when the two do not line up, so a check that
    reads it fails on a missing page instead of matching the wrong one.
    """
    pages = (draft_arguments or {}).get("pages")
    page_ids = (tool_result or {}).get("page_ids")
    if not isinstance(pages, list) or not isinstance(page_ids, list):
        return {}
    # A page's own ``drop`` names widgets it leaves out, not the page: removed pages are in ``remove``.
    listed = [page for page in pages if isinstance(page, dict)]
    if len(listed) != len(page_ids):
        return {}
    return {
        spec["replaces"]: new_id
        for spec, new_id in zip(listed, page_ids, strict=True)
        if isinstance(spec.get("replaces"), str) and spec["replaces"] and isinstance(new_id, str)
    }


def _resolve_page(token: str, pages: list[Any], replaced: dict[str, str]) -> dict | None:
    """The page of ``pages`` a page token names (an id, or the one page showing a chart), None when there is none."""
    if token.startswith(_CHART_TOKEN):
        # The one visible page showing the chart: a chart on two pages names neither, so a copy cannot pass.
        chart = token[len(_CHART_TOKEN) :]
        holders = [page for page in pages if isinstance(page, dict) and chart in _page_visualizations(page)]
        return holders[0] if len(holders) == 1 else None
    page_id = replaced.get(token, token)
    return next((page for page in pages if isinstance(page, dict) and page.get("id") == page_id), None)


def _templates_by_page(tool_result: dict | None) -> dict[str, str]:
    """Draft page id -> the template its result names: ``templates_used`` lines up with ``page_ids``."""
    page_ids = (tool_result or {}).get("page_ids")
    used = (tool_result or {}).get("templates_used")
    if not isinstance(page_ids, list) or not isinstance(used, list) or len(page_ids) != len(used):
        return {}
    return {page_id: name for page_id, name in zip(page_ids, used, strict=True) if isinstance(name, str)}


def _same_style_value(key: str, actual: Any, expected: Any) -> bool:
    """Colors compare case-insensitively, anything else (an image name too) exactly."""
    if key.endswith("color") and isinstance(actual, str) and isinstance(expected, str):
        return actual.strip().lower() == expected.strip().lower()
    return actual == expected


def _draft_arguments(tool_call_events: list[ToolCallEvent]) -> dict | None:
    """Arguments of the last successful draft call: the one whose result the run is graded on."""
    for tc in reversed(tool_call_events):
        if tc.function_name != _DRAFT_TOOL or not tc.result:
            continue
        result_data = tc.parsed_result()
        payload = result_data.get("data", result_data) if isinstance(result_data, dict) else None
        if isinstance(payload, dict) and payload.get("status") == "success":
            arguments = tc.parsed_arguments()
            return arguments if isinstance(arguments, dict) else None
    return None


def _visualizations_of(document: dict) -> set[str]:
    """Every visualization id placed anywhere in the layouts of the pages a reader sees."""
    return {
        visualization
        for page in _visible_pages(document)
        if isinstance(page, dict)
        for node in _nodes(page.get("layout"))
        if (visualization := _visualization_id(node)) is not None
    }


def _written(text: Any) -> str | None:
    """``text`` when it says something once template placeholders are removed, else ``None``."""
    if not isinstance(text, str):
        return None
    if not re.sub(r"[\W_]+", "", _PLACEHOLDER_RE.sub("", text)):
        return None
    return text.strip()


def _is_takeaway(node: dict) -> bool:
    return node.get("type") == _V2_TAKEAWAY_WIDGET


def _summary_slots(page: dict) -> list[dict]:
    """The page's summaries: every v2 ``takeaway`` widget, or the v1 ``summary`` slot as gen-ai reads it.

    A v2 ``text`` widget with id ``summary`` is static text the default page templates ship empty,
    not a summary: the copilot writes its summaries into takeaways.
    """
    nodes = list(_nodes(page.get("layout")))
    takeaways = [node for node in nodes if _is_takeaway(node)]
    if takeaways:
        return takeaways
    for node in nodes:
        if node.get("id") == _SUMMARY_SLOT and "paragraph" in node:
            return [node]
    return []


def _summary_text(slot: dict) -> str | None:
    """The slot's written text: a takeaway's markdown, the model's on an AI summary, the string on a static one."""
    if _is_takeaway(slot):
        return _written(slot.get("markdown"))
    paragraph = slot.get("paragraph")
    return _written(paragraph.get("text") if isinstance(paragraph, dict) else paragraph)


def _slot_name(slot: dict) -> str:
    return "takeaway" if _is_takeaway(slot) else "summary slot"


def _content_pages(document: dict) -> list[tuple[int, dict]]:
    """``(page number, page)`` for every content page a reader sees, numbered as the reader sees them."""
    return [
        (number, page)
        for number, page in enumerate(_visible_pages(document), start=1)
        if isinstance(page, dict) and _page_kind(page) == _CONTENT_PAGE
    ]


def _period(document: dict) -> dict:
    period = document.get("period")
    return period if isinstance(period, dict) else {}


def _is_relative(period: dict) -> bool:
    """Whether an AaC period is relative: it states a granularity, which an absolute one never does."""
    return "granularity" in period


def _period_bounds(document: dict) -> tuple[Any, Any] | None:
    """The document's first and last day, or ``None`` for a v2 relative period, which has no fixed dates."""
    period = _period(document)
    if not _is_v2(document):
        return period.get("start"), period.get("end")
    if _is_relative(period):
        return None
    return period.get("from"), period.get("to")


def _filters(document: dict) -> Any:
    """A v2 document's filters, keyed by filter id in ``content``; read from the top level when ``content`` is missing."""
    content = document.get("content")
    container = content if isinstance(content, dict) else document
    return container.get("filters")


def _period_text(document: dict) -> str:
    bounds = _period_bounds(document)
    if bounds is None:
        period = _period(document)
        return f"the relative range {period.get('granularity')} {period.get('from')} to {period.get('to')}"
    return f"{bounds[0]} to {bounds[1]}"


def _expected_period_text(period: dict) -> str:
    """A fixture's ``period``: ``start`` and ``end`` dates, or a relative range as AaC writes it."""
    if _is_relative(period):
        return f"the relative range {period.get('granularity')} {period.get('from')} to {period.get('to')}"
    return f"{period.get('start')} to {period.get('end')}"


def _resolve_period(period: dict, today: date) -> dict:
    """A ``last_completed`` period as the absolute ``start`` and ``end`` it covers on ``today``; any other unchanged."""
    if "last_completed" not in period:
        return period
    months = _PERIOD_MONTHS[period["last_completed"]]
    # Months counted from year 0: the period holding today starts at ``current``, the last completed one before it.
    current = today.year * 12 + (today.month - 1) // months * months
    start = date((current - months) // 12, (current - months) % 12 + 1, 1)
    end = date.fromordinal(date(current // 12, current % 12 + 1, 1).toordinal() - 1)
    return {"start": start.isoformat(), "end": end.isoformat()}


def _last_completed_relative(period: dict) -> dict | None:
    """The AaC relative range a ``last_completed`` period equals, or None (AaC has no half-year granularity)."""
    unit = period.get("last_completed")
    return {"granularity": unit, "from": -1, "to": -1} if unit in ("MONTH", "QUARTER", "YEAR") else None


def _today() -> date:
    """The day of the run, in UTC, as the date a ``last_completed`` period is resolved on."""
    return datetime.now(UTC).date()


def render_document_text(document: dict) -> str:
    """The document as the judge reads it: title, period, and per content page its heading, charts and summaries."""
    lines = [f"Document: {document.get('title')}", f"Period: {_period_text(document)}"]
    for number, page in _content_pages(document):
        nodes = list(_nodes(page.get("layout")))
        headings = [h for h in (_heading(n) for n in nodes) if h is not None]
        charts = [c for c in (_visualization_id(n) for n in nodes) if c is not None]
        lines.append("")
        lines.append(f"Page {number}: {', '.join(headings) or '(no heading)'}")
        if charts:
            lines.append(f"Charts: {', '.join(charts)}")
        lines.extend(f"Summary: {text}" for text in map(_summary_text, _summary_slots(page)) if text is not None)
    return "\n".join(lines)


def _has_narrative(expected_output: dict) -> bool:
    return "narrative" in expected_output


def _has_period(expected_output: dict) -> bool:
    return "period" in expected_output


def _has_visualizations(expected_output: dict) -> bool:
    return "visualizations" in expected_output


def _has_chart_periods(expected_output: dict) -> bool:
    """Whether the item states where charts apply the period: by chart id, or for every chart it created."""
    return "chart_periods" in expected_output or "new_chart_period" in expected_output


def _expects_clarification(expected_output: dict) -> bool:
    return "expects_clarification" in expected_output


def _asked_first_required(expected_output: dict) -> bool:
    return expected_output.get("asked_first_required") is True


def _asked_first_forbidden(expected_output: dict) -> bool:
    return expected_output.get("asked_first_forbidden") is True


def _expects_no_draft(expected_output: dict) -> bool:
    return expected_output.get("expects_no_draft") is True


def _reply_entry_text(entry: Any) -> str:
    return entry["text"] if isinstance(entry, dict) else entry


def _clarification_replies(expected_output: dict) -> list[str]:
    """The fixture's ``clarification_reply`` as a list of texts: the k-th entry answers the k-th turn that asked."""
    reply = expected_output.get("clarification_reply")
    if isinstance(reply, str):
        return [reply]
    return [_reply_entry_text(entry) for entry in reply] if isinstance(reply, list) else []


def _required_reply_count(replies: list) -> int:
    """How many entries of a ``clarification_reply`` list the copilot must ask for: all but the trailing optional
    ones."""
    return sum(1 for entry in replies if not (isinstance(entry, dict) and entry.get("optional") is True))


def _validate_optional_replies(replies: list) -> None:
    """An entry ``{"text": ..., "optional": true}`` answers a question the copilot may or may not ask; such entries
    close the list, after at least one plain reply, so the count of asking turns stays a range from the required ones
    up."""
    seen_optional = False
    for entry in replies:
        if not isinstance(entry, dict):
            if seen_optional:
                raise ValueError(
                    f"an optional clarification_reply entry must come after every plain one, got {replies!r}"
                )
            continue
        if set(entry) != {"text", "optional"} or entry["optional"] is not True:
            raise ValueError(
                f'an optional clarification_reply entry is {{"text": ..., "optional": true}}, got {entry!r}'
            )
        if not isinstance(entry["text"], str) or not entry["text"].strip():
            raise ValueError(f"an optional clarification_reply entry needs a non-empty text, got {entry!r}")
        seen_optional = True
    if all(isinstance(entry, dict) for entry in replies):
        raise ValueError(f"a clarification_reply list needs at least one reply that is not optional, got {replies!r}")


def _check_replies_fit(expected_output: dict, max_iterations: int) -> None:
    """Refuse a list of replies longer than the run can send."""
    replies = _clarification_replies(expected_output)
    if isinstance(expected_output.get("clarification_reply"), list) and len(replies) >= max_iterations:
        raise ValueError(
            f"clarification_reply lists {len(replies)} replies, which need {len(replies) + 1} turns, "
            f"but the run stops after max_iterations={max_iterations}"
        )


def _forbidden_charts(expected_output: dict) -> list[dict]:
    """The ``must_not_contain`` entries: charts no visible page of the draft may show.

    An entry's ``id`` names a workspace chart; its ``title`` also matches a chart the copilot creates under that title.
    """
    return expected_output.get("must_not_contain") or []


def _page_titles(expected_output: dict) -> dict | None:
    """The page titles the item states, under ``rework`` for an edit or at the top level for a new document."""
    titles = (_rework(expected_output) or {}).get("page_titles", expected_output.get("page_titles"))
    return titles if isinstance(titles, dict) else None


def _rework(expected_output: dict) -> dict | None:
    """The fixture's ``rework`` expectation: the run must edit the open document rather than draft a new one."""
    rework = expected_output.get("rework")
    return rework if isinstance(rework, dict) else None


def _required_skill(expected_output: dict) -> str:
    """The skill the run must have activated: the editor edits the open document, the builder drafts a new one.

    ``expected_skill`` states it instead, for a case the rule does not fit: the builder fills an open
    document that has no pages.
    """
    stated = expected_output.get("expected_skill")
    if isinstance(stated, str):
        return stated
    return _EDITOR_SKILL if _rework(expected_output) is not None else _BUILDER_SKILL


def _validate_rework(rework: Any) -> None:
    """Reject a ``rework`` expectation the run could not score meaningfully.

    A rework is scored on aac-v2 documents only. ``keeps_pages`` checks that each page id is still
    visible, not what the page shows. ``page_charts`` maps a kept page to the charts that must stay
    on it; the page may hold others too. ``new_page_charts`` lists the charts that must sit on a
    visible page outside ``keeps_pages``, which is what "add a page" asks for; ``visualizations``
    alone accepts a chart pushed onto an old page. ``filters`` maps each filter id the document must
    have, and no other, to the keys it is compared on, in the drafted document's ``content.filters``
    wire form. Each entry states at least the filter's ``type``, an attribute filter also its
    ``using`` and ``state``, with a ``null`` state for all, and a date filter its ``date``. Other keys
    an entry leaves out are
    not compared, so a converter that adds one does not fail the run, except a date filter's
    ``granularity``, ``from`` and ``to``: leaving out ``from`` and ``to`` states all time, and leaving
    out ``granularity`` states none. An attribute filter's ``state`` is compared on its selection: no
    values means all.
    """
    if not isinstance(rework, dict):
        raise ValueError(f"rework must be an object, got {type(rework).__name__}")
    unknown = sorted(set(rework) - _REWORK_KEYS)
    if unknown:
        raise ValueError(f"unknown rework key(s) {unknown}; known: {sorted(_REWORK_KEYS)}")
    base_document_id = rework.get("base_document_id")
    if not isinstance(base_document_id, str) or not base_document_id.strip():
        raise ValueError(f"rework needs the base_document_id of the open document, got {base_document_id!r}")
    if "keeps_pages" in rework:
        keeps_pages = rework["keeps_pages"]
        if not isinstance(keeps_pages, list) or not keeps_pages:
            raise ValueError("rework.keeps_pages is empty; the pages check would pass vacuously")
        if not all(isinstance(page_id, str) and page_id.strip() for page_id in keeps_pages):
            raise ValueError(f"every rework.keeps_pages entry must be a page id, got {keeps_pages!r}")
    if "page_charts" in rework:
        page_charts = rework["page_charts"]
        if not isinstance(page_charts, dict) or not page_charts:
            raise ValueError("rework.page_charts is empty; the page charts check would pass vacuously")
        kept = set(rework.get("keeps_pages") or [])
        for page_id, charts in page_charts.items():
            if page_id not in kept:
                raise ValueError(f"rework.page_charts page {page_id!r} must also be listed in rework.keeps_pages")
            if not isinstance(charts, list) or not charts:
                raise ValueError(f"rework.page_charts[{page_id!r}] must list the charts that stay on the page")
            if not all(isinstance(chart, str) and chart.strip() for chart in charts):
                raise ValueError(f"every rework.page_charts[{page_id!r}] entry must be a chart id, got {charts!r}")
    if "new_page_charts" in rework:
        new_page_charts = rework["new_page_charts"]
        if not isinstance(new_page_charts, list) or not new_page_charts:
            raise ValueError("rework.new_page_charts is empty; the new page check would pass vacuously")
        if not all(isinstance(chart, str) and chart.strip() for chart in new_page_charts):
            raise ValueError(f"every rework.new_page_charts entry must be a chart id, got {new_page_charts!r}")
        if "keeps_pages" not in rework:
            raise ValueError("rework.new_page_charts needs rework.keeps_pages to tell the open document's pages apart")
    if "title" in rework:
        title = rework["title"]
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"rework.title must be the title the edit leaves, got {title!r}")
    _validate_page_keys(rework)
    if "filters" in rework:
        _validate_filters(rework["filters"], "rework.filters")


def _validate_filters(filters: Any, key: str) -> None:
    """Reject a filters expectation (``rework.filters`` or the top-level ``filters``) the run could not compare.

    See ``_validate_rework`` for what each entry states and how it is compared.
    """
    if not isinstance(filters, dict):
        raise ValueError(f"{key} must be the document's filters keyed by id, got {filters!r}")
    for filter_id, entry in filters.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("type"), str) or not entry["type"].strip():
            raise ValueError(f"{key}[{filter_id!r}] must state at least the filter's 'type', got {entry!r}")
        if entry["type"] not in _REQUIRED_FILTER_KEYS:
            raise ValueError(
                f"{key}[{filter_id!r}] has type {entry['type']!r}; known: {sorted(_REQUIRED_FILTER_KEYS)}. "
                f"A type needs its required keys decided before an item can state it"
            )
        unstated = [required for required in _REQUIRED_FILTER_KEYS[entry["type"]] if required not in entry]
        if unstated:
            raise ValueError(
                f"{key}[{filter_id!r}] of type {entry['type']!r} leaves out {unstated}: an unstated key "
                f"is not compared, so what the filter applies to would go unchecked; a null state means all"
            )
        problem = _state_problem(entry.get("state"), entry["type"])
        if problem is not None:
            raise ValueError(f"{key}[{filter_id!r}].state is {entry['state']!r}, {problem}")


def _is_page_token(item: Any) -> bool:
    # A blank or padded page id or chart id matches no page, so the page it names would always miss.
    if not isinstance(item, str):
        return False
    chart_id = item.removeprefix(_CHART_TOKEN)
    return bool(chart_id) and chart_id == chart_id.strip()


def _page_ids(value: Any, key: str, *, at_least: int = 1) -> list[str]:
    if not isinstance(value, list) or len(value) < at_least:
        raise ValueError(f"{key} must list at least {at_least} page id(s), got {value!r}")
    if not all(_is_page_token(item) for item in value):
        raise ValueError(f"every {key} entry must be a page id or a page token, got {value!r}")
    return value


def _token_map(value: Any, key: str, *, expects: str = "a page id or 'chart:<visualization id>'") -> dict:
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{key} must map page tokens to what is expected, got {value!r}")
    if not all(_is_page_token(token) for token in value):
        raise ValueError(f"every {key} key must be {expects}, got {list(value)!r}")
    return value


def _validate_page_keys(rework: dict) -> None:
    """Reject a page-level rework key the run could not score meaningfully."""
    if "removes_pages" in rework:
        _page_ids(rework["removes_pages"], "rework.removes_pages")
    if "hidden_pages" in rework:
        _page_ids(rework["hidden_pages"], "rework.hidden_pages")
    if "page_order" in rework:
        _page_ids(rework["page_order"], "rework.page_order", at_least=2)
    if "rebuilt_pages" in rework:
        for token, charts in _token_map(rework["rebuilt_pages"], "rework.rebuilt_pages").items():
            _page_ids(charts, f"rework.rebuilt_pages[{token!r}]")
    if "page_titles" in rework:
        for token, title in _token_map(rework["page_titles"], "rework.page_titles").items():
            _validate_page_title(title, f"rework.page_titles[{token!r}]")
    if "keeps_layout_ids" in rework:
        kept = _page_ids(rework["keeps_layout_ids"], "rework.keeps_layout_ids")
        outside = [page_id for page_id in kept if page_id not in (rework.get("keeps_pages") or [])]
        if outside:
            # A rebuilt or removed page has new containers by design; only a page kept as it is keeps its ids.
            raise ValueError(f"rework.keeps_layout_ids {outside!r} must also be listed in rework.keeps_pages")
    if "page_background" in rework:
        for token, style in _token_map(rework["page_background"], "rework.page_background").items():
            if not isinstance(style, dict) or not style:
                raise ValueError(f"rework.page_background[{token!r}] must map style keys to values, got {style!r}")
            unknown = sorted(str(key) for key in style if key not in _BACKGROUND_KEYS)
            if unknown:
                raise ValueError(
                    f"rework.page_background[{token!r}] has unknown key(s) {unknown}; known: {sorted(_BACKGROUND_KEYS)}"
                )
            if not all(isinstance(value, str | int | float) or value is None for value in style.values()):
                raise ValueError(f"rework.page_background[{token!r}] values must be scalars or null, got {style!r}")
    if "page_kinds" in rework:
        for token, kind in _token_map(rework["page_kinds"], "rework.page_kinds").items():
            if kind not in _PAGE_KINDS:
                raise ValueError(f"rework.page_kinds[{token!r}] must be one of {sorted(_PAGE_KINDS)}, got {kind!r}")
    if "takeaway_instructions" in rework:
        spec = rework["takeaway_instructions"]
        if not isinstance(spec, dict) or not spec or not set(spec) <= {"document", "pages"}:
            raise ValueError(f"rework.takeaway_instructions states 'document' and/or 'pages', got {spec!r}")
        if "document" in spec and spec["document"] not in _INSTRUCTION_STATES:
            raise ValueError(
                f"rework.takeaway_instructions.document must be 'kept' or 'changed', got {spec['document']!r}"
            )
        pages = _token_map(
            spec.get("pages", {"_": "kept"}), "rework.takeaway_instructions.pages", expects="an open page id"
        )
        for token, state in pages.items():
            if token.startswith(_CHART_TOKEN):
                raise ValueError(
                    f"rework.takeaway_instructions.pages keys are open page ids, got {token!r}: "
                    "the instruction before the edit is read from the open page with that id"
                )
            if state not in _INSTRUCTION_STATES:
                raise ValueError(
                    f"rework.takeaway_instructions.pages[{token!r}] must be 'kept' or 'changed', got {state!r}"
                )


def _validate_page_title(title: Any, key: str) -> None:
    """A page title is the text the page shows, or ``""`` for a page that shows no title."""
    if not isinstance(title, str) or (title != "" and not title.strip()):
        raise ValueError(f"{key} must be the title the page shows, or '' for no title, got {title!r}")


def _required_charts(expected_output: dict) -> set[str]:
    """Every chart id the item requires on a page of the draft."""
    rework = _rework(expected_output) or {}
    tokens = [
        *(_page_titles(expected_output) or {}),
        *rework.get("rebuilt_pages", {}),
        *rework.get("page_kinds", {}),
        *rework.get("page_order", []),
        *rework.get("page_background", {}),
    ]
    return {
        *(entry.get("id") for entry in expected_output.get("visualizations") or [] if isinstance(entry, dict)),
        *(expected_output.get("page_templates") or {}),
        *(expected_output.get("chart_periods") or {}),
        *(chart for charts in (rework.get("page_charts") or {}).values() for chart in charts),
        *(rework.get("new_page_charts") or []),
        *(chart for charts in (rework.get("rebuilt_pages") or {}).values() for chart in charts),
        *(token[len(_CHART_TOKEN) :] for token in tokens if token.startswith(_CHART_TOKEN)),
    }


def _validate_forbidden_charts(expected_output: dict) -> None:
    """Reject a ``must_not_contain`` that names no chart, or a chart the item also requires."""
    forbidden = expected_output["must_not_contain"]
    if not isinstance(forbidden, list) or not forbidden:
        raise ValueError(f"must_not_contain must list at least one chart, got {forbidden!r}")
    for entry in forbidden:
        if not isinstance(entry, dict) or not set(entry) <= {"id", "title"}:
            raise ValueError(f"a must_not_contain entry states 'id' and optionally 'title', got {entry!r}")
        if not isinstance(entry.get("id"), str) or not entry["id"].strip() or entry["id"] != entry["id"].strip():
            raise ValueError(
                f"a must_not_contain id must be a non-empty string without surrounding spaces; another value matches "
                f"no chart, got {entry!r}"
            )
        if entry["id"].startswith(_CHART_ID_PREFIXES):
            raise ValueError(
                f"a must_not_contain id is the bare visualization id, without 'chart:' or 'visualization/'; "
                f"another form matches no chart, got {entry!r}"
            )
        if "title" in entry and (not isinstance(entry["title"], str) or not entry["title"].strip()):
            raise ValueError(
                f"a must_not_contain title must be a non-empty string; another value matches no created chart, got {entry!r}"
            )
    clash = sorted({entry["id"] for entry in forbidden} & _required_charts(expected_output))
    if clash:
        raise ValueError(f"must_not_contain names {clash}, which the item also requires on a page")


def _validate_setup_turns(turns: Any) -> None:
    if not isinstance(turns, list) or not turns:
        raise ValueError(f"setup_turns must list at least one turn, got {turns!r}")
    for turn in turns:
        message = turn.get("message") if isinstance(turn, dict) else turn
        if not isinstance(message, str) or not message.strip():
            raise ValueError(f"every setup turn is a message or {{message, user_context}}, got {turn!r}")
        if isinstance(turn, dict):
            if not set(turn) <= {"message", "user_context"}:
                raise ValueError(f"a setup turn states only 'message' and 'user_context', got {sorted(turn)}")
            if "user_context" in turn and not isinstance(turn["user_context"], dict):
                raise ValueError(f"a setup turn's user_context must be an object, got {turn['user_context']!r}")
            _validate_user_context(turn.get("user_context"))


def _validate_expectation(expected_output: Any) -> None:
    """Reject a fixture the run could not score meaningfully, before the first API call.

    Every key is optional. A key that is present has to be usable, because a malformed one
    would otherwise score vacuously or only surface on the branch where the copilot asks back.
    An unknown key is rejected too: a misspelt ``visualisations`` would otherwise leave the
    item scored on structure alone.

    Raises:
        ValueError: the expectation is unusable.
    """
    if not isinstance(expected_output, dict):
        raise ValueError(f"expected_output must be an object, got {type(expected_output).__name__}")
    # `test_kind` only routes the item (langfuse_source).
    unknown = sorted(set(expected_output) - _EXPECTATION_KEYS - {"test_kind"})
    if unknown:
        raise ValueError(f"unknown expected_output key(s) {unknown}; known: {sorted(_EXPECTATION_KEYS)}")
    if _has_period(expected_output):
        period = expected_output.get("period")
        if isinstance(period, dict) and "last_completed" in period:
            last_completed = period["last_completed"]
            if (
                set(period) != {"last_completed"}
                or not isinstance(last_completed, str)
                or last_completed not in _LAST_COMPLETED_PERIODS
            ):
                raise ValueError(
                    f"a last_completed period states only 'last_completed', one of {sorted(_LAST_COMPLETED_PERIODS)}, "
                    f"got {period!r}"
                )
        elif isinstance(period, dict) and _is_relative(period):
            extra = sorted(set(period) - {"granularity", "from", "to"})
            if extra:
                raise ValueError(f"a relative period states only 'granularity', 'from' and 'to', got {extra} too")
            granularity = period["granularity"]
            if not isinstance(granularity, str) or granularity not in _AAC_PERIOD_GRANULARITIES:
                raise ValueError(
                    f"a relative period's 'granularity' must be one AaC writes, one of "
                    f"{sorted(_AAC_PERIOD_GRANULARITIES)}, got {period!r}"
                )
            if not all(
                isinstance(period.get(bound), int) and not isinstance(period.get(bound), bool)
                for bound in ("from", "to")
            ):
                raise ValueError(f"a relative period needs whole numbers 'from' and 'to', got {period!r}")
        elif not isinstance(period, dict) or not period.get("start") or not period.get("end"):
            raise ValueError(f"period needs both 'start' and 'end', or a relative 'granularity', got {period!r}")
        elif extra := sorted(set(period) - {"start", "end"}):
            raise ValueError(f"an absolute period states only 'start' and 'end', got {extra} too")
    if _has_visualizations(expected_output):
        visualizations = expected_output.get("visualizations")
        if not isinstance(visualizations, list) or not visualizations:
            raise ValueError("visualizations is empty; the chart check would pass vacuously")
        for entry in visualizations:
            if not isinstance(entry, dict) or not entry.get("id"):
                raise ValueError(f"every visualization needs an 'id', got {entry!r}")
    if "new_chart_period" in expected_output:
        dataset = expected_output["new_chart_period"]
        if dataset is not None and (
            not isinstance(dataset, str) or not dataset or dataset != dataset.strip() or "/" in dataset
        ):
            raise ValueError(
                f"new_chart_period must be a bare date dataset id, or null for charts that ignore the period, got {dataset!r}"
            )
    if NEW_CHART_FILTERS_KEY in expected_output:
        validate_new_chart_filters(expected_output[NEW_CHART_FILTERS_KEY])
    if "setup_turns" in expected_output and expected_output.keys() & {NEW_CHART_FILTERS_KEY, "new_chart_period"}:
        raise ValueError(
            "new_chart_filters and new_chart_period read charts an earlier message may have added, so a chart "
            "a setup turn added would be checked too; state them on an item without setup_turns"
        )
    if "chart_periods" in expected_output:
        chart_periods = expected_output.get("chart_periods")
        if not isinstance(chart_periods, dict) or not chart_periods:
            raise ValueError(
                "chart_periods must map chart ids to the date dataset each applies the period on, "
                f"or null for a chart that ignores it, got {chart_periods!r}"
            )
        for chart, dataset in chart_periods.items():
            if not isinstance(chart, str) or not chart.strip():
                raise ValueError(f"every chart_periods key must be a chart id, got {chart!r}")
            if dataset is not None and (not isinstance(dataset, str) or not dataset.strip()):
                raise ValueError(f"chart_periods[{chart!r}] must be a date dataset id or null, got {dataset!r}")
    if _has_narrative(expected_output):
        narrative = expected_output.get("narrative")
        if not isinstance(narrative, str) or not narrative.strip():
            raise ValueError(
                f"narrative must be a non-empty description of what the summaries cover, got {narrative!r}"
            )
    if _expects_clarification(expected_output) and not isinstance(expected_output["expects_clarification"], bool):
        raise ValueError(
            f"expects_clarification must be true or false, got {expected_output['expects_clarification']!r}"
        )
    if "asked_first_required" in expected_output:
        if not isinstance(expected_output["asked_first_required"], bool):
            raise ValueError(
                f"asked_first_required must be true or false, got {expected_output['asked_first_required']!r}"
            )
        if expected_output["asked_first_required"] and expected_output.get("expects_clarification") is not True:
            raise ValueError("asked_first_required needs expects_clarification: true")
    if "asked_first_forbidden" in expected_output:
        if not isinstance(expected_output["asked_first_forbidden"], bool):
            raise ValueError(
                f"asked_first_forbidden must be true or false, got {expected_output['asked_first_forbidden']!r}"
            )
        if expected_output["asked_first_forbidden"]:
            if expected_output.get("expects_clarification") is not False:
                raise ValueError("asked_first_forbidden needs expects_clarification: false")
            # Each of these answers a question, which this item says the copilot must not ask.
            answering = sorted(
                key
                for key in ("asked_first_required", "clarification_reply", "clarifying_answers")
                if key in expected_output
            )
            if answering:
                raise ValueError(f"asked_first_forbidden says the copilot drafts at once, so {answering} cannot apply")
    if "clarification_reply" in expected_output:
        reply = expected_output["clarification_reply"]
        replies = reply if isinstance(reply, list) else [reply]
        if not replies or not all(
            isinstance(text, str) and text.strip() for text in replies if not isinstance(text, dict)
        ):
            raise ValueError(f"clarification_reply must be a non-empty reply or a list of them, got {reply!r}")
        if isinstance(reply, list):
            _validate_optional_replies(reply)
        elif isinstance(reply, dict):
            raise ValueError(f"an optional reply is an entry of a clarification_reply list, got {reply!r}")
        if expected_output.get("expects_clarification") is not True:
            raise ValueError("clarification_reply needs expects_clarification: true")
        if isinstance(reply, list) and "clarifying_answers" in expected_output:
            raise ValueError(
                "a clarification_reply list answers each asking turn in order, and clarifying_answers would take "
                "one of those turns; state one of them"
            )
    if "rework" in expected_output:
        _validate_rework(expected_output["rework"])
    if "filters" in expected_output:
        if "rework" in expected_output:
            raise ValueError("an edit states its filters as rework.filters, not as the top-level filters")
        _validate_filters(expected_output["filters"], "filters")
    if "page_titles" in expected_output:
        if "rework" in expected_output:
            raise ValueError("an edit states its page titles as rework.page_titles, not as the top-level page_titles")
        titles = _token_map(expected_output["page_titles"], "page_titles", expects="'chart:<visualization id>'")
        for token, title in titles.items():
            if not token.startswith(_CHART_TOKEN):
                # A new document's page ids are made up by the draft, so only a chart can name its page.
                raise ValueError(f"page_titles keys of a new document are 'chart:<visualization id>', got {token!r}")
            _validate_page_title(title, f"page_titles[{token!r}]")
    if "expected_skill" in expected_output and expected_output["expected_skill"] not in (_BUILDER_SKILL, _EDITOR_SKILL):
        raise ValueError(
            f"expected_skill must be {_BUILDER_SKILL!r} or {_EDITOR_SKILL!r}, got {expected_output['expected_skill']!r}"
        )
    if "setup_turns" in expected_output:
        _validate_setup_turns(expected_output["setup_turns"])
    if "clarifying_answers" in expected_output:
        picks = expected_output["clarifying_answers"]
        if not isinstance(picks, list) or not picks:
            raise ValueError(f"clarifying_answers must list at least one pick, got {picks!r}")
        for pick in picks:
            ClarifyingPick.model_validate(pick)
        if expected_output.get("expects_clarification") is not True:
            raise ValueError("clarifying_answers needs expects_clarification: true")
        if expected_output.get("asked_first_required") is not True:
            raise ValueError(
                "clarifying_answers needs asked_first_required: true, so a run whose picks never went out fails"
            )
    if "reply" in expected_output:
        reply = expected_output["reply"]
        if not isinstance(reply, dict) or not set(reply) & {"must_include", "must_not_include"}:
            raise ValueError(f"reply states 'must_include' and/or 'must_not_include', got {reply!r}")
        if not set(reply) <= {"must_include", "must_not_include", "every_turn"}:
            raise ValueError(f"reply states only 'must_include', 'must_not_include' and 'every_turn', got {reply!r}")
        if "every_turn" in reply and not isinstance(reply["every_turn"], bool):
            raise ValueError(f"reply.every_turn must be true or false, got {reply['every_turn']!r}")
        for key, statements in ((k, v) for k, v in reply.items() if k != "every_turn"):
            if not isinstance(statements, list) or not statements:
                raise ValueError(f"reply.{key} must list at least one statement, got {statements!r}")
            if not all(isinstance(text, str) and text.strip() for text in statements):
                raise ValueError(f"every reply.{key} entry must be a statement, got {statements!r}")
    if "page_templates" in expected_output:
        templates = expected_output["page_templates"]
        if not isinstance(templates, dict) or not templates:
            raise ValueError(f"page_templates must map chart ids to template ids, got {templates!r}")
        if not all(isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip() for k, v in templates.items()):
            raise ValueError(f"page_templates must map chart ids to template ids, got {templates!r}")
        bare = [chart for chart, template in templates.items() if not template.rstrip("*").strip()]
        if bare:
            raise ValueError(f"page_templates[{bare[0]!r}] needs a template id or prefix before '*', got {templates!r}")
    # Last: it reads the chart keys above, which must already be valid.
    if "must_not_contain" in expected_output:
        _validate_forbidden_charts(expected_output)
    if "run_as" in expected_output:
        validate_run_as(expected_output["run_as"])
    if _FIGURES_KEY in expected_output:
        validate_reply_figures_key(expected_output)
    if "or_drafts_filtered_pages" in expected_output:
        _validate_filtered_pages(expected_output)
    if "expects_no_draft" in expected_output:
        if not isinstance(expected_output["expects_no_draft"], bool):
            raise ValueError(f"expects_no_draft must be true or false, got {expected_output['expects_no_draft']!r}")
        if expected_output["expects_no_draft"]:
            drafting = sorted(key for key in _DRAFT_KEYS if key in expected_output)
            if drafting:
                raise ValueError(f"expects_no_draft says the turn makes no draft, so {drafting} cannot apply")
            if "reply" not in expected_output:
                # A turn that only failed or said nothing also makes no draft: the reply is what tells them apart.
                raise ValueError("expects_no_draft needs reply: the turn's answer is what the item grades")


def _validate_filtered_pages(expected_output: dict) -> None:
    """Reject an ``or_drafts_filtered_pages`` that names no label or value, or that sits on an item that does not ask.

    It is the other valid answer to an item that asks first: the asking checks stay the item's own.
    """
    spec = expected_output["or_drafts_filtered_pages"]
    if not isinstance(spec, dict) or not {"using", "values"} <= set(spec) <= {"using", "values", "metrics"}:
        raise ValueError(f"or_drafts_filtered_pages states 'using', 'values' and optionally 'metrics', got {spec!r}")
    using, values = spec["using"], spec["values"]
    if not isinstance(using, str) or not using.startswith("label/") or using != using.strip() or using == "label/":
        raise ValueError(f"or_drafts_filtered_pages.using must be a 'label/<id>', got {using!r}")
    if (
        not isinstance(values, list)
        or not values
        or not all(isinstance(value, str) and value.strip() and value == value.strip() for value in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError(f"or_drafts_filtered_pages.values must list distinct values of the label, got {values!r}")
    metrics = spec.get("metrics")
    if "metrics" in spec and (
        not isinstance(metrics, list)
        or not metrics
        or not all(
            isinstance(m, str) and m.startswith("metric/") and m == m.strip() and m != "metric/" for m in metrics
        )
        or len(set(metrics)) != len(metrics)
    ):
        raise ValueError(
            f"or_drafts_filtered_pages.metrics must list distinct 'metric/<id>' references, got {metrics!r}"
        )
    if expected_output.get("asked_first_required") is not True:
        raise ValueError(
            "or_drafts_filtered_pages is the other answer to an item that asks first: it needs asked_first_required"
        )


def _validate_user_context(user_context: dict | None) -> None:
    """Reject a user context that names the open document the Report way, before the first API call.

    gen-ai reads ``view.document``; a fixture still sending ``view.report`` would test the old input.

    Raises:
        ValueError: the user context carries ``view.report``.
    """
    view = (user_context or {}).get("view")
    if isinstance(view, dict) and _LEGACY_PART_TYPE in view:
        raise ValueError("user_context.view.report is the Report name; send view.document")


def _validate_rework_target(expected_output: dict, user_context: dict | None) -> None:
    """Reject a ``rework`` whose base id is not the open document the run sends, before the first API call.

    Otherwise every run would fail on ``base_document_id`` and read as a copilot regression. An
    unsaved open document has no id, so a rework of one cannot be stated.

    Raises:
        ValueError: the item states a rework, and ``user_context.view.document`` is missing,
            has no id, or has another id; or it states ``new_page_charts`` while the open document
            sends no pages or has a hidden page, or ``keeps_pages`` leaves out one of its pages.
    """
    rework = _rework(expected_output)
    if rework is None:
        return
    view = (user_context or {}).get("view")
    document = view.get(_PART_TYPE) if isinstance(view, dict) else None
    if not isinstance(document, dict):
        raise ValueError("rework needs the open document in user_context.view.document")
    open_id = document.get("id")
    if not isinstance(open_id, str) or not open_id.strip():
        raise ValueError(f"rework needs the open document's id in user_context.view.document.id, got {open_id!r}")
    if open_id != rework["base_document_id"]:
        raise ValueError(f"rework.base_document_id {rework['base_document_id']!r} is not the open document {open_id!r}")
    definition = document.get("definition")
    open_pages = [
        page for page in (_pages(definition) if isinstance(definition, dict) else []) if isinstance(page, dict)
    ]
    hidden = [page.get("id") for page in open_pages if page.get("visible") is False]
    if "removes_pages" in rework:
        # A misspelt id or a chart token is in no draft, so it would always read as removed.
        open_ids = {page.get("id") for page in open_pages}
        unknown = [token for token in rework["removes_pages"] if token not in open_ids]
        if unknown:
            raise ValueError(f"rework.removes_pages {unknown!r} are not page ids of the open document")
    if "keeps_layout_ids" in rework and not (isinstance(definition, dict) and _is_v2(definition)):
        # The check compares with the open aac-v2 definition, the one the scoring reads.
        raise ValueError("rework.keeps_layout_ids needs the open document's aac-v2 definition in user_context")
    if "keeps_layout_ids" in rework:
        # A page whose containers carry no id has nothing to keep, so the check would pass whatever the draft did.
        by_id = {page.get("id"): page for page in open_pages}
        bare = [
            page_id
            for page_id in rework["keeps_layout_ids"]
            if not any(
                _is_container(node) and node.get("id") for node in _nodes((by_id.get(page_id) or {}).get("layout"))
            )
        ]
        if bare:
            raise ValueError(f"rework.keeps_layout_ids {bare!r} name no open page with a container id to keep")
    if "takeaway_instructions" in rework and not (isinstance(definition, dict) and _is_v2(definition)):
        # Without the open aac-v2 definition there is no instruction before the edit to compare with.
        raise ValueError("rework.takeaway_instructions needs the open document's aac-v2 definition in user_context")
    if "hidden_pages" in rework and sorted(rework["hidden_pages"]) != sorted(hidden):
        raise ValueError(
            f"rework.hidden_pages {rework['hidden_pages']!r} is not the open document's hidden pages {hidden!r}"
        )
    if "new_page_charts" in rework:
        # A new page is one outside the open document's pages the item names, so an open page left off
        # every list would count as new, and a chart pushed onto it would pass. A hidden open page is
        # named in hidden_pages: showing it again must not count as a new page.
        if not open_pages:
            raise ValueError(
                "rework.new_page_charts needs the open document's pages in user_context.view.document.definition"
            )
        if hidden and "hidden_pages" not in rework:
            raise ValueError(
                f"rework.new_page_charts over an open document with hidden pages {hidden!r} needs rework.hidden_pages: "
                "showing one again would otherwise count as a new page"
            )
        named = {
            *rework.get("keeps_pages", []),
            *rework.get("hidden_pages", []),
            *rework.get("removes_pages", []),
            *rework.get("rebuilt_pages", {}),
        }
        unlisted = [page.get("id") for page in open_pages if page.get("id") not in named]
        if unlisted:
            raise ValueError(
                f"rework.new_page_charts needs keeps_pages to list every page of the open document; missing "
                f"{unlisted!r} (a hidden page goes in hidden_pages, a reworked or removed one in rebuilt_pages or "
                "removes_pages)"
            )


def build_simulated_reply(
    expected_output: dict, *, asked: bool = True, reply_index: int = 0, today: date | None = None
) -> str:
    """The reply the simulated user sends when the copilot asks back instead of drafting.

    Deterministic and LLM-free, built from what the fixture states, so a failure stays the
    copilot's rather than a simulated user that phrased things differently each run.
    A fixture's ``clarification_reply`` replaces it after a turn that ``asked``, for a question
    the charts and period do not answer: entry ``reply_index`` of a list, the number of asking
    turns already answered, so each such turn gets the next one. A single reply goes to the first
    such turn only.
    """
    replies = _clarification_replies(expected_output)
    if asked and reply_index < len(replies):
        return replies[reply_index]
    segments: list[str] = []
    visualizations = expected_output.get("visualizations") or []
    if visualizations:
        titles = ", ".join(str(v.get("title") or v.get("id")) for v in visualizations)
        segments.append(f"Please use these charts: {titles}.")
    period = expected_output.get("period")
    if isinstance(period, dict):
        segments.append(f"Period: {_expected_period_text(_resolve_period(period, today or _today()))}.")
    if _rework(expected_output) is not None:
        segments.append("Anything else is up to you. Please make the change in the open document now.")
    else:
        segments.append("Anything else is up to you. Please create the document now.")
    return " ".join(segments)


@dataclass(frozen=True)
class _Applies:
    """Which conditional checks the case applies; published only when they do.

    A check that could not fail is not evidence, and publishing it as passed would lift
    ``quality_score`` above what the run earned.
    """

    period: bool
    charts: bool
    narrative: bool = False
    asked_first: bool = False
    rework: bool = False
    pages_kept: bool = False
    page_charts: bool = False
    new_page_charts: bool = False
    title: bool = False
    filters: bool = False
    chart_periods: bool = False
    new_chart_filters: bool = False
    new_filters: bool = False
    forbidden_charts: bool = False
    drafted_at_once: bool = False
    asked_once_per_reply: bool = False
    # An item that expects no draft is scored on that alone: the draft checks have nothing to read.
    no_draft: bool = False
    # Without a draft no rule names the skill: it is checked only when the item states expected_skill.
    skill: bool = True


@dataclass
class DocumentEvaluation:
    """Per-run outcome of the document-skill checks; ``strict_checks`` is what the run is scored on."""

    drafted: bool
    part_present: bool
    ref_matches: bool
    pages_consistent: bool
    not_saved: bool
    skill_activated: bool
    applies: _Applies
    wire_names_current: bool = True
    period_correct: bool = False
    charts_matched: bool = False
    summaries_present: bool = False
    narrative_judged: bool = False
    asked_first: bool = False
    new_draft: bool = False
    reworks_open: bool = False
    pages_kept: bool = False
    page_charts_kept: bool = False
    new_page_charts_placed: bool = False
    title_correct: bool = False
    filters_kept: bool = False
    chart_periods_correct: bool = False
    new_chart_filters_correct: bool = False
    filters_correct: bool = False
    forbidden_charts_absent: bool = False
    drafted_at_once: bool = False
    asked_once_per_reply: bool = False
    no_draft: bool = False
    # Whether every text the draft wrote has no leading or trailing whitespace; None when no v2 draft was read.
    text_trimmed: bool | None = None
    judge_reasoning: str = ""
    # Set when the judge returned something unreadable. The run then has no narrative verdict:
    # it is neither published as a 0 nor allowed to pass on the remaining checks.
    judge_error: str | None = None
    # Whether the narrative judge is the one that failed: a reply judge error alone keeps the narrative verdict.
    narrative_unjudged: bool = False
    # Set when the only takeaways left without text are those the takeaway endpoint failed transiently
    # to write. The summaries and the narrative then have no verdict, as above.
    fill_error: str | None = None
    # The page-level checks the item states (removed pages, order, rebuilt pages, titles, backgrounds,
    # kinds, takeaway instructions, templates), by score name: only the ones stated are present.
    page_checks: dict[str, bool] = field(default_factory=dict)
    # Set once the run sent ``clarifying_answers``: whether every pick matched an offered option.
    clarifying_answers_matched: bool | None = None
    failures: list[str] = field(default_factory=list)

    @property
    def strict_pass(self) -> bool:
        return self.judge_error is None and self.fill_error is None and all(self.strict_checks.values())

    @property
    def ungraded(self) -> bool:
        """The judge or the takeaway endpoint left the narrative without a verdict, and it was the only check still open.

        A run that already failed another check is a failure whatever the judge would have said,
        so a judge or fill error there leaves it failed rather than ungraded. A fill error is only
        set when nothing but the transient endpoint failure left a takeaway without text.
        """
        return (self.judge_error is not None or self.fill_error is not None) and all(self.strict_checks.values())

    @property
    def strict_checks(self) -> dict[str, bool]:
        # Every name carries the `document_` prefix so a trace can be told apart from other skills'
        # by its score names alone; a name shared with another skill would make that ambiguous.
        if self.applies.no_draft:
            checks = {"document_not_drafted": self.no_draft, "document_wire_names": self.wire_names_current}
            if self.applies.skill:
                checks["document_skill_activated"] = self.skill_activated
            checks.update(self.page_checks)
            return checks
        checks = {
            "document_drafted": self.drafted,
            "document_part_present": self.part_present,
            "document_ref_matches": self.ref_matches,
            "document_pages_consistent": self.pages_consistent,
            "document_not_saved": self.not_saved,
            "document_skill_activated": self.skill_activated,
            "document_wire_names": self.wire_names_current,
        }
        if self.applies.period:
            checks["document_period_correct"] = self.period_correct
        if self.applies.charts:
            checks["document_charts_matched"] = self.charts_matched
        if self.applies.narrative and self.fill_error is None:
            checks["document_summaries_present"] = self.summaries_present
            if not self.narrative_unjudged:
                checks["document_narrative_judged"] = self.narrative_judged
        if self.applies.asked_first:
            checks["document_asked_first"] = self.asked_first
        if self.applies.drafted_at_once:
            checks["document_drafted_at_once"] = self.drafted_at_once
        if self.applies.asked_once_per_reply:
            checks["document_asked_once_per_reply"] = self.asked_once_per_reply
        if self.applies.rework:
            checks["document_reworks_open"] = self.reworks_open
        else:
            checks["document_new_draft"] = self.new_draft
        if self.applies.pages_kept:
            checks["document_pages_kept"] = self.pages_kept
        if self.applies.page_charts:
            checks["document_page_charts_kept"] = self.page_charts_kept
        if self.applies.new_page_charts:
            checks["document_new_page_charts_placed"] = self.new_page_charts_placed
        if self.applies.title:
            checks["document_title_correct"] = self.title_correct
        if self.applies.filters:
            checks["document_filters_kept"] = self.filters_kept
        if self.applies.chart_periods:
            checks["document_chart_periods_correct"] = self.chart_periods_correct
        if self.applies.new_chart_filters:
            checks["document_new_chart_filters_correct"] = self.new_chart_filters_correct
        if self.applies.new_filters:
            checks["document_filters_correct"] = self.filters_correct
        if self.applies.forbidden_charts:
            checks["document_forbidden_charts_absent"] = self.forbidden_charts_absent
        if self.text_trimmed is not None:
            checks["document_text_trimmed"] = self.text_trimmed
        checks.update(self.page_checks)
        if self.clarifying_answers_matched is not None:
            checks["document_clarifying_answers_matched"] = self.clarifying_answers_matched
        return checks


def _read_document(document_part: dict | None) -> tuple[dict | None, str | None]:
    """The part's document, or why it carries no usable one."""
    if document_part is None:
        return None, f"the response carries no {_PART_TYPE!r} part"
    document = document_part.get(_PART_TYPE)
    if not isinstance(document, dict):
        return (
            None,
            f"the {_PART_TYPE!r} part carries no document (document_ref {document_part.get('document_ref')!r})",
        )
    if document.get("type") != _PART_TYPE:
        return None, (
            f"the {_PART_TYPE!r} part carries a document of type {document.get('type')!r}, expected {_PART_TYPE!r}"
        )
    return document, None


def evaluate_document_response(
    tool_result: dict | None,
    document_part: dict | None,
    expected_output: dict,
    *,
    skill_activated: bool,
    legacy_names: list[str] | None = None,
    exempt_takeaways: frozenset[tuple[str, str]] = frozenset(),
    draft_arguments: dict | None = None,
    open_document: dict | None = None,
    dashboard_charts: frozenset[str] = frozenset(),
    today: date | None = None,
) -> DocumentEvaluation:
    """Score one document response against its expectation.

    ``legacy_names`` are the Report names the run saw on the wire, from ``legacy_wire_names``.
    Any of them fails ``document_wire_names`` and leads the failures, because a gen-ai still on
    the Report names also fails every check that looks for the Document ones.

    ``exempt_takeaways`` are ``(page id, takeaway id)`` pairs that may stay empty, from
    ``_saved_empty_takeaways``.

    ``draft_arguments`` are the graded draft call's arguments, which tell a reworked page's new id
    apart; ``open_document`` is the definition of the document open in the editor, which the
    page-level checks compare the draft with. ``dashboard_charts`` are the charts of the dashboard open
    in ``user_context``: ``new_chart_period`` reads every other chart the document places. ``today`` resolves a
    ``last_completed`` period; None reads the day of the run.

    Pure: no network and no conversation state, so the whole assertion surface is unit-testable
    without an agent.
    """
    evaluation = _score_response(
        tool_result,
        document_part,
        expected_output,
        skill_activated=skill_activated,
        exempt_takeaways=exempt_takeaways,
        draft_arguments=draft_arguments,
        open_document=open_document,
        dashboard_charts=dashboard_charts,
        today=today,
    )
    if legacy_names:
        evaluation.wire_names_current = False
        evaluation.failures.insert(0, f"gen-ai sends the Report names: {', '.join(legacy_names)}")
    return evaluation


def evaluate_no_draft_response(
    tool_call_events: list[ToolCallEvent],
    parts: list[dict],
    expected_output: dict,
    *,
    skill_activated: bool,
    legacy_names: list[str] | None = None,
) -> DocumentEvaluation:
    """Score a turn an ``expects_no_draft`` item says answers without a draft.

    Any draft call fails it, a rejected one too: the copilot tried to draft, which is what the item
    rules out. So does a ``document`` part. ``document_skill_activated`` is published only when the
    item states ``expected_skill``.
    """
    attempts = [tc.function_name for tc in tool_call_events if tc.function_name in (_DRAFT_TOOL, _LEGACY_DRAFT_TOOL)]
    shown = [
        part.get("type")
        for part in parts
        if isinstance(part, dict) and part.get("type") in (_PART_TYPE, _LEGACY_PART_TYPE)
    ]
    failures = [f"the copilot called {name} in a turn that must make no draft" for name in dict.fromkeys(attempts)]
    failures += [f"the turn shows a {part_type!r} part, expected no draft" for part_type in dict.fromkeys(shown)]
    evaluation = DocumentEvaluation(
        drafted=bool(attempts),
        part_present=bool(shown),
        ref_matches=False,
        pages_consistent=False,
        not_saved=False,
        skill_activated=skill_activated,
        applies=_Applies(period=False, charts=False, no_draft=True, skill="expected_skill" in expected_output),
        no_draft=not attempts and not shown,
        failures=failures,
    )
    if evaluation.applies.skill and not skill_activated:
        evaluation.failures.append(f"set_skills never activated {_required_skill(expected_output)}")
    if legacy_names:
        evaluation.wire_names_current = False
        evaluation.failures.insert(0, f"gen-ai sends the Report names: {', '.join(legacy_names)}")
    return evaluation


def _state_problem(state: Any, kind: str) -> str | None:
    """Why a filter's ``state`` cannot be read as a selection, or nothing.

    A missing or ``null`` state reads as all, as does an empty object; any other falsey value is malformed.
    """
    if state is None:
        return None
    if not isinstance(state, dict):
        return "expected an object"
    for key in ("include", "exclude"):
        if state.get(key) is not None and not isinstance(state[key], list):
            return f"expected a list of values under {key!r}"
    if state.get("include") and state.get("exclude"):
        return "expected either 'include' or 'exclude', not both"
    if kind == "attribute_filter" and not set(state) <= {"include", "exclude"}:
        return "expected only 'include' or 'exclude'"
    return None


def _filter_mismatch(filter_id: str, actual: Any, expected: dict) -> list[str]:
    """Why one drafted filter differs from the expectation, or nothing.

    The kind must match. An attribute filter's ``state`` is compared on its selection, a date
    filter on its range with absence significant, and any other key the expectation states as written.
    """
    if not isinstance(actual, dict):
        return [f"filter {filter_id!r} is {actual!r}, expected an object"]
    kind = expected["type"]
    if actual.get("type") != kind:
        return [f"filter {filter_id!r} has type {actual.get('type')!r}, expected {kind!r}"]
    keys = [key for key in expected if key != "type"]
    if kind == "date_filter":
        keys += [key for key in _DATE_FILTER_RANGE_KEYS if key not in expected]
    reasons: list[str] = []
    for key in keys:
        if key == "state" and kind == "attribute_filter":
            problem = _state_problem(actual.get("state"), kind)
            if problem is not None:
                reasons.append(f"filter {filter_id!r} has state {actual.get('state')!r}, {problem}")
            elif not same_selection(selection_of(actual), selection_of(expected)):
                reasons.append(
                    f"filter {filter_id!r} selects {describe_selection(selection_of(actual))}, "
                    f"expected {describe_selection(selection_of(expected))}"
                )
        elif actual.get(key) != expected.get(key):
            reasons.append(f"filter {filter_id!r} has {key} {actual.get(key)!r}, expected {expected.get(key)!r}")
    return reasons


def _new_page_misses(new_page_charts: list[str], keeps_pages: list[str], pages: list[Any]) -> list[str]:
    """Why a chart the edit should have put on a new page is not on one."""
    kept = set(keeps_pages)
    reasons: list[str] = []
    for chart in new_page_charts:
        holders = [page.get("id") for page in pages if isinstance(page, dict) and chart in _page_visualizations(page)]
        if any(page_id not in kept for page_id in holders):
            continue
        if holders:
            reasons.append(
                f"chart {chart!r} must be on a new page, but it is only on page(s) {holders!r} of the open document"
            )
        else:
            reasons.append(f"chart {chart!r} must be on a new page, but no visible page has it")
    return reasons


def _chart_period_misses(chart_periods: dict[str, str | None], document: dict) -> list[str]:
    """Why charts do not apply the document period where the item says, or nothing.

    A chart applies the period on its widget's ``date``; a widget with ``ignore_document_period``
    applies none, as a dashboard chart the date filter does not reach. A dataset of ``None`` asks
    for the latter. Every placement of a chart on a page a reader sees must agree.
    """
    placements: dict[str, list[dict]] = {}
    for page in _visible_pages(document):
        if isinstance(page, dict):
            for node in _nodes(page.get("layout")):
                if (chart := _visualization_id(node)) is not None:
                    placements.setdefault(chart, []).append(node)
    misses: list[str] = []
    for chart, expected in chart_periods.items():
        widgets = placements.get(chart)
        if not widgets:
            misses.append(f"chart {chart!r} is not in the document, so where it applies the period is unknown")
            continue
        for widget in widgets:
            ignores = widget.get("ignore_document_period") is True
            if expected is None and not ignores:
                misses.append(
                    f"chart {chart!r} applies the period on {widget.get('date')!r}, expected it to ignore the period"
                )
            elif expected is not None and (ignores or widget.get("date") != expected):
                applied = "ignores the period" if ignores else f"applies the period on {widget.get('date')!r}"
                misses.append(f"chart {chart!r} {applied}, expected it on {expected!r}")
    return list(dict.fromkeys(misses))


def _placed_created_charts(document: dict, references: object) -> dict[str, dict]:
    """The created charts ``references.new_visualizations`` lists that a visible page places, by id.

    gen-ai lists there every chart created in the conversation that the document shows.
    """
    placed = {chart for page in _visible_pages(document) for chart in _page_visualizations(page)}
    return {chart: body for chart, body in authored_charts(references).items() if chart in placed}


def _dashboard_chart_ids(user_context: dict | None) -> frozenset[str]:
    """The charts of the dashboard open in ``user_context``, by the id its widgets name.

    Read from the widget list (the UI writes ``visualizationId``, a context written in snake case
    ``visualization_id``) and from the dashboard ``definition``, which also holds a switcher's member
    charts; the widget list names a widget with one chart only.
    """
    view = (user_context or {}).get("view")
    dashboard = view.get("dashboard") if isinstance(view, dict) else None
    if not isinstance(dashboard, dict):
        return frozenset()
    widgets = dashboard.get("widgets")
    listed = [
        chart
        for widget in (widgets if isinstance(widgets, list) else [])
        if isinstance(widget, dict)
        for chart in (widget.get("visualizationId"), widget.get("visualization_id"))
    ]
    definition = dashboard.get("definition")
    defined = (
        [chart for widget in _widgets_of(definition) for chart in _widget_charts(widget)]
        if isinstance(definition, dict)
        else []
    )
    return frozenset(chart for chart in (*listed, *defined) if isinstance(chart, str) and chart)


def _new_chart_period_misses(
    dataset: str | None, document: dict, dashboard_charts: frozenset[str], open_document: dict | None
) -> list[str]:
    """Why the charts new to the document do not apply the period on ``dataset``, or nothing.

    A chart is new to the document when neither the dashboard open in ``user_context`` nor the document
    open in the editor shows it: a chart created in the run, or a saved one the agent added. Such a chart
    has no date filter to keep, so it applies the period where the draft puts it. None asks every one to
    ignore the period. A document that places none fails: nothing was checked.
    """
    placed = {chart for page in _visible_pages(document) for chart in _page_visualizations(page)}
    kept = {chart for page in _pages(open_document or {}) for chart in _page_visualizations(page)}
    new = sorted(placed - dashboard_charts - kept)
    if not new:
        return [
            "new_chart_period is set, but the document places no chart that the open dashboard or document does not show"
        ]
    return _chart_period_misses(dict.fromkeys(new, dataset), document)


def _score_rework(
    rework: dict, document: dict, document_part: dict, pages: list[Any], failures: list[str]
) -> tuple[bool, bool, bool, bool, bool, bool]:
    """``(reworks_open, pages_kept, page_charts_kept, new_page_charts_placed, title_correct, filters_kept)`` of a v2 edit.

    A check the item does not state is False.
    """
    base_document_id = document_part.get("base_document_id")
    reworks_open_document = document_part.get("reworks_open_document") is True
    expected_base = rework["base_document_id"]
    if base_document_id != expected_base:
        failures.append(
            f"the edit must apply to the open document {expected_base!r}, "
            f"but it reports base_document_id {base_document_id!r}"
        )
    if not reworks_open_document:
        failures.append("the edit must be written from the open document, but reworks_open_document is not true")
    reworks_open = base_document_id == expected_base and reworks_open_document

    pages_kept = False
    if "keeps_pages" in rework:
        present = {page.get("id") for page in pages if isinstance(page, dict)}
        lost = [page_id for page_id in rework["keeps_pages"] if page_id not in present]
        failures.extend(f"the edit lost page {page_id!r} of the open document" for page_id in lost)
        pages_kept = not lost

    page_charts_kept = False
    if "page_charts" in rework:
        by_id = {page.get("id"): page for page in pages if isinstance(page, dict)}
        moved = [
            (chart, page_id)
            for page_id, charts in rework["page_charts"].items()
            for chart in charts
            if chart not in _page_visualizations(by_id.get(page_id))
        ]
        failures.extend(
            f"chart {chart!r} is no longer on page {page_id!r} of the open document" for chart, page_id in moved
        )
        page_charts_kept = not moved

    new_page_charts_placed = False
    if "new_page_charts" in rework:
        # Every page of the open document is old: kept, hidden (shown again), removed or rebuilt in place.
        old_pages = [
            *rework["keeps_pages"],
            *rework.get("hidden_pages", []),
            *rework.get("removes_pages", []),
            *rework.get("rebuilt_pages", {}),
        ]
        misses = _new_page_misses(rework["new_page_charts"], old_pages, pages)
        failures.extend(misses)
        new_page_charts_placed = not misses

    title_correct = False
    if "title" in rework:
        title_correct = document.get("title") == rework["title"]
        if not title_correct:
            failures.append(f"the document is titled {document.get('title')!r}, expected {rework['title']!r}")

    filters_kept = False
    if "filters" in rework:
        reasons = _filters_misses(rework["filters"], document, lost="the edit lost", added="the edit added")
        failures.extend(reasons)
        filters_kept = not reasons
    return reworks_open, pages_kept, page_charts_kept, new_page_charts_placed, title_correct, filters_kept


def _filters_misses(expected_filters: dict, document: dict, *, lost: str, added: str) -> list[str]:
    """Why the document's filters are not exactly ``expected_filters``: one missing, one more, or one that differs."""
    # A document without filters omits the key, which matches an expectation of none.
    actual_filters = _filters(document)
    if actual_filters is None:
        actual_filters = {}
    if not isinstance(actual_filters, dict):
        return [f"the document filters are {actual_filters!r}, expected an object keyed by filter id"]
    reasons = [f"{lost} filter {filter_id!r}" for filter_id in expected_filters if filter_id not in actual_filters]
    reasons += [f"{added} filter {filter_id!r}" for filter_id in actual_filters if filter_id not in expected_filters]
    for filter_id, expected in expected_filters.items():
        if filter_id in actual_filters:
            reasons += _filter_mismatch(filter_id, actual_filters[filter_id], expected)
    return reasons


def _score_response(
    tool_result: dict | None,
    document_part: dict | None,
    expected_output: dict,
    *,
    skill_activated: bool,
    exempt_takeaways: frozenset[tuple[str, str]] = frozenset(),
    draft_arguments: dict | None = None,
    open_document: dict | None = None,
    dashboard_charts: frozenset[str] = frozenset(),
    today: date | None = None,
) -> DocumentEvaluation:
    rework = _rework(expected_output)
    applies = _Applies(
        period=_has_period(expected_output),
        charts=_has_visualizations(expected_output),
        narrative=_has_narrative(expected_output),
        rework=rework is not None,
        pages_kept=rework is not None and "keeps_pages" in rework,
        page_charts=rework is not None and "page_charts" in rework,
        new_page_charts=rework is not None and "new_page_charts" in rework,
        title=rework is not None and "title" in rework,
        filters=rework is not None and "filters" in rework,
        chart_periods=_has_chart_periods(expected_output),
        new_chart_filters=NEW_CHART_FILTERS_KEY in expected_output,
        new_filters="filters" in expected_output,
        forbidden_charts="must_not_contain" in expected_output,
    )

    if tool_result is None:
        return DocumentEvaluation(
            drafted=False,
            part_present=False,
            ref_matches=False,
            pages_consistent=False,
            not_saved=False,
            skill_activated=skill_activated,
            applies=applies,
            page_checks=dict.fromkeys(_stated_page_scores(expected_output), False),
            failures=[f"the agent never produced a successful {_DRAFT_TOOL} call"],
        )

    document, part_failure = _read_document(document_part)
    if document is None or document_part is None:
        return DocumentEvaluation(
            drafted=True,
            part_present=False,
            ref_matches=False,
            pages_consistent=False,
            not_saved=False,
            skill_activated=skill_activated,
            applies=applies,
            page_checks=dict.fromkeys(_stated_page_scores(expected_output), False),
            failures=[part_failure] if part_failure else [],
        )

    failures: list[str] = []

    part_ref, tool_ref = document_part.get("document_ref"), tool_result.get("ref")
    ref_matches = isinstance(part_ref, str) and bool(part_ref) and part_ref == tool_ref
    if not ref_matches:
        failures.append(f"the {_PART_TYPE!r} part shows {part_ref!r}, but {_DRAFT_TOOL} returned {tool_ref!r}")

    # page_count is what the user is told ("a document with 3 pages"), so it counts only the
    # pages a reader sees: a hidden page is out of the viewer, exports and page numbering.
    pages = _visible_pages(document)
    part_count, tool_count = document_part.get("page_count"), tool_result.get("page_count")
    if part_count != len(pages) or tool_count != len(pages):
        failures.append(
            f"the document has {len(pages)} page(s), but the part says {part_count} and {_DRAFT_TOOL} said {tool_count}"
        )
        pages_consistent = False
    else:
        kinds = [_page_kind(page) for page in pages if isinstance(page, dict)]
        # The cover rule is the copilot's for a document it composes. An edit keeps the user's own
        # opening page, so it applies only when the open document opens with a cover too.
        open_kinds = [_page_kind(page) for page in _visible_pages(open_document or {}) if isinstance(page, dict)]
        cover_required = rework is None or not open_kinds or open_kinds[0] == _COVER_PAGE
        opens_right = bool(kinds) and (kinds[0] == _COVER_PAGE or not cover_required)
        if not opens_right:
            failures.append(f"the document opens with a {kinds[0] if kinds else None!r} page, not a cover")
        # The content-page rule is the copilot's for a document it fills. An edit of an open aac-v2 document without
        # a content page that asks for no chart and no summary (a rename, a period change) leaves it without one.
        content_required = (
            rework is None
            or open_document is None
            or _CONTENT_PAGE in open_kinds
            or _has_narrative(expected_output)
            or bool(_required_charts(expected_output))
            or "new_chart_period" in expected_output
            or NEW_CHART_FILTERS_KEY in expected_output
        )
        if content_required and _CONTENT_PAGE not in kinds:
            failures.append("the document has no content page")
        pages_consistent = opens_right and (_CONTENT_PAGE in kinds or not content_required)

    not_saved = True
    saved_document_id = document_part.get("saved_document_id")
    if saved_document_id is not None:
        draft = "a new draft" if rework is None else "an edit"
        failures.append(f"{draft} must not be saved yet, but it reports saved_document_id {saved_document_id!r}")
        not_saved = False

    new_draft = reworks_open = pages_kept = page_charts_kept = new_page_charts_placed = False
    title_correct = filters_kept = False
    if rework is None:
        new_draft = True
        base_document_id = document_part.get("base_document_id")
        if base_document_id is not None:
            failures.append(
                f"a new draft must not edit a saved document, but it reports base_document_id {base_document_id!r}"
            )
            new_draft = False
        if document_part.get("reworks_open_document") is True:
            failures.append("a new draft must not rework the open document, but it reports reworks_open_document")
            new_draft = False
    elif not _is_v2(document):
        failures.append(
            f"a rework is scored on aac-v2 documents only, but the draft is version {document.get('version')!r}"
        )
    else:
        reworks_open, pages_kept, page_charts_kept, new_page_charts_placed, title_correct, filters_kept = _score_rework(
            rework, document, document_part, pages, failures
        )
    if _is_v2(document):
        page_checks = _score_pages(
            expected_output, document, pages, tool_result, draft_arguments, open_document, failures
        )
    else:
        page_checks = dict.fromkeys(_stated_page_scores(expected_output), False)
        if page_checks:
            failures.append(
                f"page checks are scored on aac-v2 documents only, but the draft is version {document.get('version')!r}"
            )

    text_trimmed: bool | None = None
    if _is_v2(document):
        untrimmed = _untrimmed_texts(document, open_document)
        failures.extend(f"the draft writes {text!r} with whitespace around it" for text in untrimmed)
        text_trimmed = not untrimmed

    period_correct = False
    if applies.period:
        expected_period = _resolve_period(expected_output["period"], today or _today())
        relative_twin = _last_completed_relative(expected_output["period"])
        actual_period = _period(document) if _is_v2(document) else {}
        if relative_twin is not None and all(actual_period.get(key) == relative_twin[key] for key in relative_twin):
            # "The last completed quarter" written as AaC's own relative range covers the same dates.
            period_correct = True
        elif _is_relative(expected_period):
            actual = _period(document) if _is_v2(document) else {}
            period_correct = _is_relative(actual) and all(
                actual.get(key) == expected_period[key] for key in ("granularity", "from", "to")
            )
        else:
            period_correct = _period_bounds(document) == (expected_period.get("start"), expected_period.get("end"))
        if not period_correct:
            failures.append(
                f"the document covers {_period_text(document)}, expected {_expected_period_text(expected_period)}"
            )

    charts_matched = False
    placed = _visualizations_of(document)
    created = _placed_created_charts(document, document_part.get("references"))
    if applies.charts:
        missing = [v for v in expected_output["visualizations"] if v.get("id") not in placed]
        failures.extend(f"the document does not show chart {v.get('id')!r} ({v.get('title')!r})" for v in missing)
        charts_matched = not missing

    forbidden_charts_absent = False
    if applies.forbidden_charts:
        created_titles = {_title_key(body["title"]) for body in created.values() if isinstance(body.get("title"), str)}
        shown = [
            entry
            for entry in _forbidden_charts(expected_output)
            if entry["id"] in placed
            or (isinstance(entry.get("title"), str) and _title_key(entry["title"]) in created_titles)
        ]
        failures.extend(
            f"the document shows chart {entry['id']!r} ({entry.get('title')!r}), which it must not contain"
            for entry in shown
        )
        forbidden_charts_absent = not shown

    filters_correct = False
    if applies.new_filters:
        filter_misses = (
            _filters_misses(
                expected_output["filters"], document, lost="the draft lacks", added="the draft has an unexpected"
            )
            if _is_v2(document)
            else [
                f"document filters are scored on aac-v2 documents only, but the draft is version {document.get('version')!r}"
            ]
        )
        failures.extend(filter_misses)
        filters_correct = not filter_misses

    chart_periods_correct = False
    if applies.chart_periods:
        if _is_v2(document):
            misses = _chart_period_misses(expected_output.get("chart_periods") or {}, document)
            if "new_chart_period" in expected_output:
                misses = list(
                    dict.fromkeys(
                        [
                            *misses,
                            *_new_chart_period_misses(
                                expected_output["new_chart_period"], document, dashboard_charts, open_document
                            ),
                        ]
                    )
                )
        else:
            misses = ["where a chart applies the period is scored on aac-v2 documents only"]
        failures.extend(misses)
        chart_periods_correct = not misses

    new_chart_filters_correct = False
    if applies.new_chart_filters:
        filter_misses = new_chart_filter_misses(expected_output[NEW_CHART_FILTERS_KEY], created)
        failures.extend(filter_misses)
        new_chart_filters_correct = not filter_misses

    summaries_present = False
    if applies.narrative:
        slots = [(page, slot) for _number, page in _content_pages(document) for slot in _summary_slots(page)]
        unwritten = [
            f"page {page.get('id')!r} has a {_slot_name(slot)} with no written text"
            for page, slot in slots
            if _summary_text(slot) is None and (page.get("id"), slot.get("id")) not in exempt_takeaways
        ]
        if not slots:
            missing = "takeaway" if _is_v2(document) else "summary slot"
            failures.append(f"the document has no {missing}")
        failures.extend(dict.fromkeys(unwritten))
        summaries_present = bool(slots) and not unwritten

    return DocumentEvaluation(
        drafted=True,
        part_present=True,
        ref_matches=ref_matches,
        pages_consistent=pages_consistent,
        not_saved=not_saved,
        skill_activated=skill_activated,
        applies=applies,
        period_correct=period_correct,
        charts_matched=charts_matched,
        summaries_present=summaries_present,
        new_draft=new_draft,
        reworks_open=reworks_open,
        pages_kept=pages_kept,
        page_charts_kept=page_charts_kept,
        new_page_charts_placed=new_page_charts_placed,
        title_correct=title_correct,
        filters_kept=filters_kept,
        chart_periods_correct=chart_periods_correct,
        new_chart_filters_correct=new_chart_filters_correct,
        filters_correct=filters_correct,
        forbidden_charts_absent=forbidden_charts_absent,
        text_trimmed=text_trimmed,
        page_checks=page_checks,
        failures=failures,
    )


# Rework key (``page_templates`` sits beside ``rework``, and ``page_titles`` may too) -> the score it publishes.
_PAGE_SCORES = {
    "removes_pages": "document_pages_removed",
    "rebuilt_pages": "document_pages_rebuilt",
    "page_order": "document_page_order_correct",
    "page_titles": "document_page_titles_correct",
    "page_background": "document_page_background_correct",
    "page_kinds": "document_page_kinds_correct",
    "takeaway_instructions": "document_takeaway_instructions_correct",
    "keeps_layout_ids": "document_layout_ids_kept",
}


# Every check a document item publishes only when it applies, by its score name. A report that gates on the
# document skill reads these as conditional: present on a trace, it must hold. ``document_asked_first`` is not
# one: an item without ``asked_first_required`` publishes it too, as a diagnostic.
DOCUMENT_CONDITIONAL_SCORES = (
    "document_period_correct",
    "document_charts_matched",
    "document_summaries_present",
    "document_narrative_judged",
    "document_drafted_at_once",
    "document_asked_once_per_reply",
    "document_new_draft",
    "document_reworks_open",
    "document_pages_kept",
    "document_page_charts_kept",
    "document_new_page_charts_placed",
    "document_title_correct",
    "document_filters_kept",
    "document_chart_periods_correct",
    "document_new_chart_filters_correct",
    "document_filters_correct",
    "document_forbidden_charts_absent",
    "document_text_trimmed",
    "document_clarifying_answers_matched",
    *_PAGE_SCORES.values(),
    "document_page_templates_correct",
    "document_reply_judged",
    "document_not_drafted",
    "document_filtered_pages_correct",
    _FIGURES_SCORE,
)


def _stated_page_scores(expected_output: dict) -> list[str]:
    """The page-level scores the item states, in the order ``_score_pages`` publishes them."""
    rework = _rework(expected_output) or {}
    names = [
        score
        for key, score in _PAGE_SCORES.items()
        if key in rework or (key == "page_titles" and key in expected_output)
    ]
    if "page_templates" in expected_output:
        names.append("document_page_templates_correct")
    return names


def _score_pages(
    expected_output: dict,
    document: dict,
    pages: list[Any],
    tool_result: dict | None,
    draft_arguments: dict | None,
    open_document: dict | None,
    failures: list[str],
) -> dict[str, bool]:
    """The page-level checks the item states, by score name; their failures go to ``failures``."""
    rework = _rework(expected_output) or {}
    replaced = _replacements(draft_arguments, tool_result)
    checks: dict[str, bool] = {}

    def check(name: str, misses: list[str]) -> None:
        failures.extend(misses)
        checks[name] = not misses

    def page_of(token: str, misses: list[str]) -> dict | None:
        page = _resolve_page(token, pages, replaced)
        if page is None:
            misses.append(
                f"no single visible page of the draft is {token!r}"
                if token.startswith(_CHART_TOKEN)
                else f"no visible page of the draft is {token!r}"
            )
        return page

    if "removes_pages" in rework:
        # Every page, hidden ones included: a page hidden instead of removed is still in the document.
        visible = {page.get("id") for page in pages if isinstance(page, dict)}
        stored = {page.get("id") for page in _pages(document) if isinstance(page, dict)}
        check(
            "document_pages_removed",
            [
                f"page {page_id!r} was asked to go, but the draft still has it"
                + (" (reworked)" if page_id in replaced else " (hidden)" if page_id not in visible else "")
                for page_id in rework["removes_pages"]
                if page_id in stored or page_id in replaced
            ],
        )
    if "rebuilt_pages" in rework:
        # Keyed by an open page id: the page that replaces it, or the page itself when reworked in place
        # (kept under its own id with a new template), holds the charts. Keyed by a chart token:
        # the page showing that chart holds the others too, as a merge leaves them.
        templates = _templates_by_page(tool_result)
        misses: list[str] = []
        for token, charts in rework["rebuilt_pages"].items():
            by_chart = token.startswith(_CHART_TOKEN)
            page = _resolve_page(token, pages, replaced)
            if page is None:
                misses.append(
                    f"no single visible page of the draft is {token!r}"
                    if by_chart
                    else f"no page of the draft replaces page {token!r}"
                )
                continue
            if not by_chart and token not in replaced and templates.get(token, _KEPT_TEMPLATE) == _KEPT_TEMPLATE:
                misses.append(f"page {token!r} is not rebuilt: no draft page replaces it and its template is kept")
                continue
            where = f"the page with {token[len(_CHART_TOKEN) :]!r}" if by_chart else f"the page that replaces {token!r}"
            misses.extend(
                f"chart {chart!r} is not on {where}" for chart in charts if chart not in _page_visualizations(page)
            )
            if by_chart:
                # As a merge leaves them: each listed chart on this page only, not also on a page kept as it was.
                misses.extend(
                    f"chart {chart!r} is on more than one visible page"
                    for chart in charts
                    if sum(chart in _page_visualizations(p) for p in pages if isinstance(p, dict)) > 1
                )
        check("document_pages_rebuilt", misses)
    if "page_order" in rework:
        misses = []
        positions = [page.get("id") for page in pages if isinstance(page, dict)]
        found = [page_of(token, misses) for token in rework["page_order"]]
        if not misses:
            indexes = [positions.index(page["id"]) for page in found if page is not None]
            if indexes != sorted(indexes) or len(set(indexes)) != len(indexes):
                misses.append(f"the pages {rework['page_order']!r} are not in this order in the draft")
        check("document_page_order_correct", misses)
    if (page_titles := _page_titles(expected_output)) is not None:
        misses = []
        for token, title in page_titles.items():
            page = page_of(token, misses)
            # "" asks for a page without a title, which reads as None like a blank title widget.
            expected_title = title.strip() or None
            if page is not None and _page_title(page) != expected_title:
                wanted = repr(expected_title) if expected_title is not None else "no title"
                misses.append(f"page {token!r} is titled {_page_title(page)!r}, expected {wanted}")
            elif (
                page is not None
                and expected_title is None
                # The open page the token names, a chart token too, found among visible pages as the draft's is.
                and (old := _page_title(open_page := _resolve_page(token, _visible_pages(open_document or {}), {})))
                and _shows_text_anew(page, open_page, old)
            ):
                # A removed title that moved into a heading or another widget is still on the page.
                misses.append(f"page {token!r} still shows its old title {old!r}, expected no title")
        check("document_page_titles_correct", misses)
    if "page_background" in rework:
        misses = []
        for token, style in rework["page_background"].items():
            page = page_of(token, misses)
            if page is None:
                continue
            style_of_page = page.get("style")
            actual: dict = style_of_page if isinstance(style_of_page, dict) else {}
            for key, expected in style.items():
                value = actual.get(key)
                if (expected is None and value is not None) or (
                    expected is not None and not _same_style_value(key, value, expected)
                ):
                    misses.append(f"page {token!r} has {key} {value!r}, expected {expected!r}")
        check("document_page_background_correct", misses)
    if "page_kinds" in rework:
        misses = []
        for token, kind in rework["page_kinds"].items():
            page = page_of(token, misses)
            if page is not None and _page_kind(page) != kind:
                misses.append(f"page {token!r} is a {_page_kind(page)!r} page, expected {kind!r}")
        check("document_page_kinds_correct", misses)
    if "takeaway_instructions" in rework:
        spec = rework["takeaway_instructions"]
        misses = []
        if "document" in spec:
            before, after = _document_instruction(open_document), _document_instruction(document)
            misses.extend(_instruction_misses("the document", spec["document"], before, after))
        open_pages = {page.get("id"): page for page in _pages(open_document or {}) if isinstance(page, dict)}
        for token, state in (spec.get("pages") or {}).items():
            page = page_of(token, misses)
            if page is not None:
                before = _page_instruction(open_pages.get(token))
                misses.extend(_instruction_misses(f"page {token!r}", state, before, _page_instruction(page)))
        check("document_takeaway_instructions_correct", misses)
    if "keeps_layout_ids" in rework:
        misses = _layout_id_misses(rework["keeps_layout_ids"], pages, open_document)
        check("document_layout_ids_kept", misses)
    if "page_templates" in expected_output:
        templates = _templates_by_page(tool_result)
        misses = []
        for chart, template in expected_output["page_templates"].items():
            page = page_of(_CHART_TOKEN + chart, misses)
            used = templates.get(page.get("id")) if page is not None else None
            # A trailing "*" accepts any template whose name starts with the rest (every GoodData default).
            matches = (used or "").startswith(template[:-1]) if template.endswith("*") else used == template
            if page is not None and not matches:
                misses.append(
                    f"the page with chart {chart!r} uses template {templates.get(page.get('id'))!r}, expected {template!r}"
                )
        check("document_page_templates_correct", misses)
    return checks


def _page_text(page: dict) -> str:
    """The title and headings a page shows: the text that names what the page is about."""
    texts = [_page_title(page) or ""]
    texts += [text for node in _nodes(page.get("layout")) if (text := _heading(node)) is not None]
    return " ".join(texts)


def _blank(text: str, names: list[str]) -> str:
    """``text`` with each of ``names`` as a whole word replaced by spaces, the longest first."""
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", lambda m: " " * len(m.group(0)), text, flags=re.IGNORECASE)
    return text


def _names_value(text: str, value: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(value)}(?!\w)", text, re.IGNORECASE) is not None


def _filtered_page_misses(spec: dict, document: dict, created: dict[str, dict]) -> list[str]:
    """Why the draft is not a page per value, each over charts created filtered to that value alone.

    A visible content page names a value in its title or a heading; every chart it shows must be one the run
    created with a filter on ``using`` that keeps that value only, and showing every metric ``metrics``
    lists. A page over a saved chart without that filter shows every value's data under one value's name;
    a chart of another measure answers another question.
    """
    metrics = set(spec.get("metrics") or ())
    label = spec["using"].split("/", 1)[1]
    misses: list[str] = []
    for value in spec["values"]:
        # A longer listed value owns its name: "West Virginia" does not name Virginia, "Virginia and West Virginia" does.
        longer = [other for other in spec["values"] if other != value and _names_value(other, value)]
        pages = [
            page for _number, page in _content_pages(document) if _names_value(_blank(_page_text(page), longer), value)
        ]
        if not pages:
            misses.append(f"no visible page of the draft names {value!r}")
        for page in pages:
            charts = sorted(_page_visualizations(page))
            if not charts:
                misses.append(f"page {page.get('id')!r} names {value!r} but shows no chart")
            for chart in charts:
                selections = chart_attribute_selections(created[chart]) if chart in created else {}
                if selections.get(label) != [value]:
                    shown = "a chart the run did not create" if chart not in created else f"selections {selections!r}"
                    misses.append(
                        f"page {page.get('id')!r} names {value!r} but shows chart {chart!r} ({shown}), "
                        f"not filtered to {value!r} alone on {spec['using']!r}"
                    )
                elif missing := sorted(metrics - chart_metrics(created[chart])):
                    misses.append(
                        f"page {page.get('id')!r} names {value!r} but its chart {chart!r} does not show {missing}"
                    )
    return misses


def _texts(document: dict | None) -> list[str]:
    """The document title and every widget's markdown on the pages a reader sees."""
    if not isinstance(document, dict):
        return []
    found = [document["title"]] if isinstance(document.get("title"), str) else []
    for page in _visible_pages(document):
        if isinstance(page, dict):
            found.extend(_widget_texts(page))
    return found


def _untrimmed_texts(document: dict, open_document: dict | None) -> list[str]:
    """The draft's texts with leading or trailing whitespace, each once; a text the open document already holds is the user's."""
    users = set(_texts(open_document))
    return list(dict.fromkeys(text for text in _texts(document) if text != text.strip() and text not in users))


def _children(node: dict) -> list[Any]:
    """A container's child nodes, whichever list it keeps them in."""
    for key in ("children", "row", "column"):
        value = node.get(key)
        if isinstance(value, list):
            return value
    return []


def _is_container(node: dict) -> bool:
    return isinstance(node.get("children"), list) or node.get("type") in ("row", "column")


def _layout_id_misses(kept_ids: list[str], pages: list[Any], open_document: dict | None) -> list[str]:
    """Why the kept pages lost a container of the open document, or a visible page repeats a widget id.

    A kept page keeps every container the open page has, under the same id: an empty column the user
    left for later included. Ids repeat on no page; a node without an id is not a repeat.
    """
    open_pages = {page.get("id"): page for page in _pages(open_document or {}) if isinstance(page, dict)}
    by_id = {page.get("id"): page for page in pages if isinstance(page, dict)}
    misses: list[str] = []
    for page_id in kept_ids:
        draft_page = by_id.get(page_id)
        if draft_page is None:
            misses.append(f"no visible page of the draft is {page_id!r}")
            continue
        drafted = {node.get("id"): node for node in _nodes(draft_page.get("layout")) if node.get("id")}
        for container in (n for n in _nodes(open_pages.get(page_id, {}).get("layout")) if _is_container(n)):
            container_id = container.get("id")
            if not container_id:
                continue
            node = drafted.get(container_id)
            if node is None or not _is_container(node):
                misses.append(f"page {page_id!r} lost container {container_id!r} of the open document")
            elif not _children(container) and _children(node):
                misses.append(f"page {page_id!r} filled container {container_id!r}, which the open document left empty")
    for page in pages:
        if not isinstance(page, dict):
            continue
        ids = [
            widget_id
            for node in _nodes(page.get("layout"))
            if isinstance(widget_id := node.get("id"), str) and widget_id
        ]
        repeated = sorted({widget_id for widget_id in ids if ids.count(widget_id) > 1})
        misses.extend(f"page {page.get('id')!r} repeats widget id {widget_id!r}" for widget_id in repeated)
    return misses


def _instruction_misses(what: str, state: str, before: str | None, after: str | None) -> list[str]:
    """Why ``what``'s takeaway instruction is not ``state`` (``kept`` or ``changed``) after the edit."""
    if state == "kept" and after != before:
        return [f"{what} takeaway instruction must be kept as {before!r}, but the draft has {after!r}"]
    if state == "changed" and (after is None or after == before):
        return [f"{what} takeaway instruction must change from {before!r}, but the draft has {after!r}"]
    return []


@dataclass
class _EditorFill:
    """The document part with the takeaways the editor would write filled in, and how that went."""

    document_part: dict
    filled_page_ids: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    # The pages whose takeaway the endpoint failed transiently to write, and the first such failure.
    transient_page_ids: set[str] = field(default_factory=set)
    error: str | None = None
    # The editor starts every takeaway at once, so the reader waits for the slowest request, retries included.
    waited_s: float = 0.0
    # The pages with a takeaway the editor writes, as the editor's rule decides; unknown when the draft
    # did not convert.
    generated_page_ids: set[str] = field(default_factory=set)
    readable: bool = True
    # The takeaways allowed to stay empty, see ``_saved_empty_takeaways``.
    exempt: frozenset[tuple[str, str]] = frozenset()

    def ungraded_error(self) -> str | None:
        """The transient failure, when it alone left takeaways of the filled part without text."""
        document = self.document_part.get(_PART_TYPE)
        if self.error is None or self.failures or not isinstance(document, dict):
            return None
        unwritten = {
            page.get("id")
            for _number, page in _content_pages(document)
            for slot in _summary_slots(page)
            if _summary_text(slot) is None and (page.get("id"), slot.get("id")) not in self.exempt
        }
        return self.error if unwritten <= self.transient_page_ids else None


def _editor_page_ids(tool_result: dict | None, document_part: dict | None) -> list[str] | None:
    """The pages the copilot says it left to the editor; None unless a v2 draft carries the field."""
    document, _ = _read_document(document_part)
    listed = (tool_result or {}).get(_EDITOR_PAGES_KEY)
    if document is None or not _is_v2(document) or not isinstance(listed, list):
        return None
    return [page_id for page_id in listed if isinstance(page_id, str)]


def _saved_definition(user_context: dict | None) -> dict | None:
    """The open document the item sends as ``user_context.view.document.definition``, when it is a v2 document."""
    view = (user_context or {}).get("view")
    document = view.get("document") if isinstance(view, dict) else None
    definition = document.get("definition") if isinstance(document, dict) else None
    return definition if isinstance(definition, dict) and _is_v2(definition) else None


def _saved_empty_takeaways(document_part: dict | None, user_context: dict | None) -> frozenset[tuple[str, str]]:
    """The empty takeaways of the draft that the editor leaves empty, as ``(page id, takeaway id)``.

    The editor keeps an empty takeaway empty when the open document holds the same takeaway, empty, on
    the same page and the editor's request for it (visualizations under their filters, period included,
    and instructions) is identical. Every other empty takeaway is written. No open document, one that
    is not a v2 document, or a request that cannot be built exempts nothing.
    """
    saved_definition = _saved_definition(user_context)
    document, _ = _read_document(document_part)
    if saved_definition is None or document is None or not _is_v2(document):
        return frozenset()
    try:
        saved = aac_document_to_declarative(saved_definition)
        current = aac_document_to_declarative(document)
    except ValueError:
        return frozenset()
    saved_pages = {page.get("id"): page for page in _pages(saved) if isinstance(page, dict)}
    current_pages = {page.get("id"): page for page in _pages(current) if isinstance(page, dict)}
    exempt: set[tuple[str, str]] = set()
    for _number, page in _content_pages(document):
        page_id = page.get("id")
        saved_page = saved_pages.get(page_id)
        if not isinstance(page_id, str) or saved_page is None:
            continue
        saved_slots = {slot.get("id"): slot for slot in _summary_slots(saved_page)}
        current_slots = {slot.get("id"): slot for slot in _summary_slots(current_pages.get(page_id, {}))}
        for slot in _summary_slots(page):
            slot_id = slot.get("id")
            if not isinstance(slot_id, str):
                continue
            saved_slot, current_slot = saved_slots.get(slot_id), current_slots.get(slot_id)
            if not _is_takeaway(slot) or _summary_text(slot) is not None:
                continue
            if saved_slot is None or current_slot is None or _summary_text(saved_slot) is not None:
                continue
            saved_request = editor_takeaway_input(saved, saved_page, saved_slot)
            current_request = editor_takeaway_input(current, current_pages[page_id], current_slot)
            if not isinstance(saved_request, str) and saved_request == current_request:
                exempt.add((page_id, slot_id))
    return frozenset(exempt)


def _unavailable_chart(exc: httpx.HTTPStatusError) -> str | None:
    """The endpoint's ``detail`` when it refused a request because a chart does not exist or is not available to AI."""
    if exc.response.status_code != 404 or "not available to ai" not in exc.response.text.lower():
        return None
    try:
        detail = exc.response.json().get("detail")
    except ValueError:
        detail = None
    return detail if isinstance(detail, str) and detail else exc.response.text


def _fill_editor_takeaways(
    client: TakeawayClient, document_part: dict, exempt: frozenset[tuple[str, str]], agent_id: str | None
) -> _EditorFill:
    """Write each unwritten takeaway the way the editor does, on a copy of the part.

    The editor writes every empty takeaway except the ones it keeps empty, see ``_saved_empty_takeaways``.
    The part carries the document as code; each request is built from its declarative form, which is
    what the editor reads, and the text is written into the copy of the part. A document that does not
    convert is a failure of the run, and so is a request for a chart that does not exist or is not
    available to AI. A takeaway that already has text is left as the copilot wrote it. A transient
    endpoint failure leaves that takeaway unwritten, records its page, and the fill goes on.

    Raises:
        httpx.HTTPError: the endpoint refused a request for a reason that is not transient (flag
            off, unknown agent, invalid body): a setup problem, not a result.
    """
    fill = _EditorFill(document_part=copy.deepcopy(document_part), exempt=exempt)
    document = fill.document_part[_PART_TYPE]
    try:
        declarative = aac_document_to_declarative(document)
    except ValueError as exc:
        fill.failures.append(f"the eval cannot read the draft as the editor does: {exc}")
        fill.readable = False
        return fill
    editor_pages = {page.get("id"): page for page in _pages(declarative) if isinstance(page, dict)}
    for _number, page in _content_pages(document):
        page_id = page.get("id")
        if not isinstance(page_id, str):
            continue
        editor_page = editor_pages.get(page_id, {})
        # The conversion keeps each widget's id, so a takeaway finds its declarative form by id.
        editor_slots = {editor_slot.get("id"): editor_slot for editor_slot in _summary_slots(editor_page)}
        for slot in _summary_slots(page):
            if not _is_takeaway(slot) or _summary_text(slot) is not None or (page_id, slot.get("id")) in exempt:
                continue
            fill.generated_page_ids.add(page_id)
            editor_slot = editor_slots.get(slot.get("id"))
            if editor_slot is None:
                fill.failures.append(
                    f"page {page_id!r}: the eval cannot build the editor's takeaway request: "
                    f"takeaway {slot.get('id')!r} is missing from the converted document"
                )
                continue
            takeaway_input = editor_takeaway_input(declarative, editor_page, editor_slot)
            if isinstance(takeaway_input, str):
                fill.failures.append(
                    f"page {page_id!r}: the eval cannot build the editor's takeaway request: {takeaway_input}"
                )
                continue
            requested = time.monotonic()
            try:
                result = client.request(takeaway_input.model_copy(update={"agent_id": agent_id}))
            except httpx.HTTPError as exc:
                if isinstance(exc, httpx.HTTPStatusError) and (detail := _unavailable_chart(exc)) is not None:
                    fill.failures.append(f"page {page_id!r}: the takeaway endpoint refused the chart: {detail}")
                    continue
                if not is_transient(exc):
                    raise
                fill.transient_page_ids.add(page_id)
                if fill.error is None:
                    fill.error = f"takeaway endpoint for page {page_id!r}: {type(exc).__name__}: {exc}"
                continue
            finally:
                fill.waited_s = max(fill.waited_s, time.monotonic() - requested)
            text = (result.text_response or "").strip()
            if (result.raw_response or {}).get("noData") is True:
                fill.failures.append(f"page {page_id!r}: the editor's takeaway request found no data")
            elif not text:
                fill.failures.append(f"page {page_id!r}: the takeaway endpoint wrote no text")
            else:
                slot["markdown"] = text
                fill.filled_page_ids.append(page_id)
    return fill


def _listed_pages_mismatch(listed: list[str], generated: set[str]) -> list[str]:
    """Failures for ``takeaway_editor_page_ids`` where it differs from the pages the editor writes a takeaway on."""
    failures = [
        f"page {page_id!r} has a takeaway the editor writes, but draft_document does not list it in {_EDITOR_PAGES_KEY}"
        for page_id in sorted(generated - set(listed))
    ]
    failures.extend(
        f"draft_document lists page {page_id!r} in {_EDITOR_PAGES_KEY}, but the editor writes no takeaway there"
        for page_id in dict.fromkeys(listed)
        if page_id not in generated
    )
    return failures


def _chat_reply(chat_result: ChatResult) -> str:
    """What the chat panel shows as the reply: the draft itself (the ``document`` part) is not part of it."""
    text = (chat_result.text_response or "").strip()
    if text:
        return text
    parts = [part for part in chat_result.unhandled_parts if part.get("type") != _PART_TYPE]
    return render_answer_text(chat_result.model_copy(update={"unhandled_parts": parts}))


def _turn_reply(chat_result: ChatResult) -> str:
    """Everything a turn showed in the chat but the draft: the text and the questionnaire beside it."""
    parts = [part for part in chat_result.unhandled_parts if part.get("type") != _PART_TYPE]
    return render_answer_text(chat_result.model_copy(update={"unhandled_parts": parts}))


def _every_turn_text(turn_replies: list[str]) -> str:
    """The replies of every graded turn in order, each under its turn number."""
    return "\n\n".join(f"Turn {number}:\n{text}" for number, text in enumerate(turn_replies, start=1) if text.strip())


def _judge_reply(evaluation: DocumentEvaluation, judge: LLMJudge, question: str, reply: dict, text: str) -> float:
    """Grade the last chat reply against ``reply`` into ``evaluation.page_checks``; return the judge's seconds."""
    if not text.strip():
        evaluation.page_checks["document_reply_judged"] = False
        evaluation.failures.append("the copilot wrote no reply to judge")
        return 0.0
    required = [f"REQUIRED: {s}" for s in reply.get("must_include") or []] or ["REQUIRED: none"]
    expected = "\n".join([*required, *(f"FORBIDDEN: {s}" for s in reply.get("must_not_include") or [])])
    started = time.monotonic()
    verdict = score_run(judge, input=question, expected_output=expected, actual_output=text)
    elapsed = time.monotonic() - started
    if verdict.error is not None:
        # The narrative judge runs first; keep its error too.
        error = f"reply judge: {verdict.error}"
        evaluation.judge_error = f"{evaluation.judge_error}; {error}" if evaluation.judge_error else error
        return elapsed
    evaluation.page_checks["document_reply_judged"] = verdict.passed
    if not verdict.passed:
        evaluation.failures.append(f"the judge failed the reply: {verdict.reasoning}")
    return elapsed


def _judge_narrative(
    evaluation: DocumentEvaluation, judge: LLMJudge, document_part: dict | None, question: str, narrative: str
) -> float:
    """Grade the drafted document's narrative into ``evaluation``; return the seconds the judge took.

    No document means nothing to grade, which is a failed narrative rather than a judge call.
    """
    document = (document_part or {}).get(_PART_TYPE) if evaluation.part_present else None
    if not isinstance(document, dict):
        return 0.0
    started = time.monotonic()
    verdict = score_run(judge, input=question, expected_output=narrative, actual_output=render_document_text(document))
    elapsed = time.monotonic() - started
    log_timer(f"[timer] document_skill {judge.model} judge complete after {elapsed:.2f}s")
    if verdict.error is not None:
        evaluation.judge_error = verdict.error
        evaluation.narrative_unjudged = True
        return elapsed
    evaluation.narrative_judged = verdict.passed
    evaluation.judge_reasoning = verdict.reasoning
    if not verdict.passed:
        evaluation.failures.append(f"the judge failed the narrative: {verdict.reasoning}")
    return elapsed


@dataclass
class DocumentRunResult:
    """Outcome of one conversation."""

    conversation_id: str
    evaluation: DocumentEvaluation
    expects_clarification: bool = False
    asked_first: bool = False
    tool_result: dict | None = None
    document_part: dict | None = None
    total_turns: int = 0
    total_steps: int = 0
    reasoning_steps: list[str] = field(default_factory=list)
    response_id: str | None = None
    tool_call_events: list[ToolCallEvent] = field(default_factory=list)
    # The set_skills calls of attempts the chat client retried, read back from the stored
    # conversation: kept only for a send whose answer declared no skills, since those calls
    # are then what routed the agent.
    failed_attempt_skill_calls: list[ToolCallEvent] = field(default_factory=list)
    reasoning_step_events: list[ReasoningStepEvent] = field(default_factory=list)
    timings: PhaseTimings = field(default_factory=PhaseTimings)
    # This run's own wall time, from just before its chat call to the end of its scoring.
    run_latency_s: float = 0.0
    # How many takeaways the editor's takeaway request wrote; None when no takeaway was requested:
    # the copilot left none to the editor, or the fixture states no narrative.
    takeaways_by_editor: int | None = None
    # What the copilot wrote in the chat in the last turn of the run, which the reply judge reads.
    reply_text: str = ""

    @property
    def diagnostics(self) -> dict[str, bool]:
        """Observed but not scored.

        Whether the copilot asked before drafting is recorded only when the fixture says it
        expects a question. It gates only when the fixture sets ``asked_first_required``: how
        much the copilot should ask is a product decision, made per item.
        """
        if not self.expects_clarification or self.evaluation.applies.asked_first:
            return {}
        return {"document_asked_first": self.asked_first}

    @property
    def judge_error(self) -> str | None:
        """Why the run has no narrative verdict: the judge's error, or the takeaway endpoint's."""
        return self.evaluation.judge_error or self.evaluation.fill_error

    @property
    def request_error(self) -> str | None:
        """The takeaway endpoint's transient failure, when it alone left the run without a narrative verdict."""
        return self.evaluation.fill_error

    @property
    def ungraded(self) -> bool:
        return self.evaluation.ungraded

    @property
    def summaries_from_data(self) -> int | None:
        value = (self.tool_result or {}).get("summaries_from_data")
        return value if isinstance(value, int) else None


@dataclass
class AgenticDocumentSummary:
    """Aggregated outcome of K runs."""

    run_results: list[DocumentRunResult]
    pass_at_k: bool
    pass_power_k: bool
    best: DocumentRunResult

    @property
    def scored_run_results(self) -> list[DocumentRunResult]:
        """Every run except the ungraded ones: those the narrative verdict alone would have decided."""
        return [r for r in self.run_results if not r.ungraded]

    @property
    def unscored_errors(self) -> list[str]:
        """Why each ungraded run has no narrative verdict, whichever source failed."""
        return [r.judge_error for r in self.run_results if r.ungraded and r.judge_error is not None]

    @property
    def judge_errors(self) -> list[str]:
        """The judge's errors on ungraded runs; the takeaway endpoint's are in ``request_errors``."""
        return [
            r.evaluation.judge_error
            for r in self.run_results
            if r.ungraded and r.request_error is None and r.evaluation.judge_error is not None
        ]

    @property
    def request_errors(self) -> list[str]:
        """The takeaway endpoint's transient failures on ungraded runs."""
        return [r.request_error for r in self.run_results if r.ungraded and r.request_error is not None]


def _execute_single_document_run(
    client: ChatClient,
    conversation_id: str,
    question: str,
    expected_output: dict,
    max_iterations: int,
    judge: LLMJudge | None = None,
    takeaways: TakeawayClient | None = None,
    user_context: dict | None = None,
    agent_id: str | None = None,
    reply_judge: LLMJudge | None = None,
    figure_values: DocumentValues | None = None,
    conversation_is_new: bool = True,
) -> DocumentRunResult:
    """Drive one conversation until the copilot drafts a document, then evaluate it.

    ``conversation_is_new`` is False for a conversation the caller handed over with earlier turns in
    it: retried attempts read back before this run's first answer may then be another turn's.

    When the fixture states a narrative and the draft carries ``takeaway_editor_page_ids``,
    ``takeaways`` writes each empty takeaway as the editor does, as ``agent_id``, the agent of the
    chat turn, and the document is graded with them. A takeaway the open document in
    ``user_context`` held empty under the same request stays empty, see ``_saved_empty_takeaways``.
    The field is checked against the pages the editor writes a takeaway on.

    Nothing is cleaned up on the way out by design: gen-ai keeps the draft in conversation
    state and persists nothing until a user saves it.

    Raises:
        httpx.HTTPError: the takeaway endpoint refused a request for a reason that is not transient.
    """
    tool_result: dict | None = None
    document_part: dict | None = None
    turns = 0
    steps = 0
    current_question = question
    reasoning_steps: list[str] = []
    response_id: str | None = None
    # The newest answer the chat received, setup turns included: a walk back to retried attempts stops there.
    attempts_after: str | None = None
    all_tool_call_events: list[ToolCallEvent] = []
    failed_attempt_skill_calls: list[ToolCallEvent] = []
    # Time spent reading retried attempts back, taken out of the run's wall time: it is the
    # harness's, not the agent's.
    harness_read_s = 0.0
    all_reasoning_step_events: list[ReasoningStepEvent] = []
    all_parts: list[dict] = []
    timings = PhaseTimings()
    turn_offset = 0.0
    tool_index_offset = 0
    reasoning_index_offset = 0
    asked_before_draft = False
    # How many asking turns the simulated user has answered: the next clarification_reply entry to send.
    replies_sent = 0
    # Every turn that asked, the last one too, which no reply follows.
    asking_turns = 0
    # The texts of turns without a draft that read as no question, quoted when the ask count is off.
    read_as_no_question: list[str] = []
    drafted_on_first_turn = False
    reply_text = ""
    # The questionnaire answers to send instead of the next text reply, as the chat panel does on a pick.
    pending_answers: tuple[str, list[dict]] | None = None
    picks = [ClarifyingPick.model_validate(pick) for pick in expected_output.get("clarifying_answers") or []]
    # None until the answers go out; then the picks no offered option matched.
    unmatched_picks: list[str] | None = None
    setup_notes: list[str] = []
    no_draft = _expects_no_draft(expected_output)
    # The calls of attempts the client sent again: they ran server-side, so a draft among them was made.
    retried_calls: list[ToolCallEvent] = []
    # The part of them read back within this run: the conversation is its own, or the walk stopped at its answer.
    own_retried_calls: list[ToolCallEvent] = []
    # Why the retried attempts of a turn could not be read back, which leaves a no-draft turn without a verdict.
    unreadable_attempts: str | None = None
    # One day per run: the simulated reply and the period check resolve a last_completed period on the same day.
    run_day = _today()
    # What the chat showed in each graded turn, the questionnaire included: reply.every_turn judges them all.
    turn_replies: list[str] = []

    run_started = time.monotonic()
    # Earlier turns of the same chat, sent as they are and not graded: the draft the run is scored
    # on is the one the question's turns make. A turn's own user_context replaces the item's for it.
    for number, setup in enumerate(expected_output.get("setup_turns") or [], start=1):
        message = setup["message"] if isinstance(setup, dict) else setup
        context = setup.get("user_context") if isinstance(setup, dict) else None
        turns += 1
        setup_started = time.monotonic()
        setup_result = client.send_message(conversation_id, message, user_context=context)
        timings.agent_s += time.monotonic() - setup_started
        # The graded turn's walk back to its retried attempts stops here, so a setup draft is not taken for one.
        attempts_after = setup_result.response_id or attempts_after
        if _extract_tool_result(setup_result.tool_call_events or [], _DRAFT_TOOL) is None:
            setup_notes.append(f"setup turn {number} made no draft: {_chat_reply(setup_result)[:200]!r}")
    for iteration in range(max_iterations):
        turns += 1
        agent_started = time.monotonic()
        if pending_answers is not None:
            chat_result = client.send_clarifying_answers(conversation_id, *pending_answers)
            pending_answers = None
        else:
            chat_result = client.send_message(conversation_id, current_question)
        agent_elapsed = time.monotonic() - agent_started
        timings.agent_s += agent_elapsed
        recovered = recover_failed_attempts(client, conversation_id, chat_result, after_response_id=attempts_after)
        harness_read_s += recovered.read_s
        failed_attempt_skill_calls.extend(recovered.routing_calls(chat_result))
        retried_calls.extend(recovered.calls)
        if conversation_is_new or attempts_after is not None:
            own_retried_calls.extend(recovered.calls)
        if recovered.unreadable is not None:
            unreadable_attempts = recovered.unreadable
        reasoning_steps.extend(chat_result.reasoning_steps or [])
        response_id = chat_result.response_id or response_id
        attempts_after = chat_result.response_id or attempts_after
        turn_offset, tool_index_offset, reasoning_index_offset = shift_and_index_events(
            chat_result,
            turn_offset=turn_offset,
            tool_index_offset=tool_index_offset,
            reasoning_index_offset=reasoning_index_offset,
        )
        all_tool_call_events.extend(chat_result.tool_call_events or [])
        all_reasoning_step_events.extend(chat_result.reasoning_step_events or [])
        all_parts.extend(chat_result.unhandled_parts)
        steps += chat_result.reasoning_step_count

        reply_text = _chat_reply(chat_result)
        turn_replies.append(_turn_reply(chat_result))
        candidate = _extract_tool_result(chat_result.tool_call_events or [], _DRAFT_TOOL)
        if candidate is not None:
            log_timer(
                f"[timer] document_skill {conversation_id} GoodData turn {turns} complete after "
                f"{agent_elapsed:.2f}s; {_DRAFT_TOOL} result received"
            )
            tool_result = candidate
            # Read from the same turn as the draft: the part shows the version that call stored.
            document_part = _extract_document_part(chat_result)
            drafted_on_first_turn = iteration == 0
            break
        if _extract_tool_result(chat_result.tool_call_events or [], _LEGACY_DRAFT_TOOL) is not None:
            # A gen-ai on the Report names drafted under the old tool; another reply cannot change that.
            break

        if no_draft:
            # The item grades the answer to its question: a simulated reply would ask for the draft it rules out.
            break
        response_text = (chat_result.text_response or "").strip() or render_answer_text(chat_result)
        asked = classify_reply(chat_result, response_text) != "no_action" or _asks_for_choice(response_text)
        asked_before_draft = asked_before_draft or asked
        asking_turns += asked
        if response_text and not asked:
            read_as_no_question.append(response_text)
        if not response_text and not chat_result.tool_call_events:
            break
        if iteration >= max_iterations - 1:
            break
        log_timer(
            f"[timer] document_skill {conversation_id} GoodData turn {turns} complete after "
            f"{agent_elapsed:.2f}s; answering with the expected charts and period"
        )
        if picks and asked and not replies_sent and chat_result.clarifying_questions_item_id:
            built = build_clarifying_answers(chat_result, picks)
            pending_answers = (chat_result.clarifying_questions_item_id, built.answers)
            unmatched_picks = [pick.label for pick in picks if pick.label not in built.matched_picks]
        else:
            current_question = build_simulated_reply(
                expected_output, asked=asked, reply_index=replies_sent, today=run_day
            )
        replies_sent += asked

    # An item that asks first may also accept a draft at once over pages filtered per value: such a run is graded
    # on that answer, without the checks only the asking answer has.
    filtered_pages = expected_output.get("or_drafts_filtered_pages") if drafted_on_first_turn else None
    if filtered_pages is not None:
        expected_output = {key: value for key, value in expected_output.items() if key not in _ASKING_BRANCH_KEYS}
    graded_part = document_part
    fill: _EditorFill | None = None
    editor_page_ids = _editor_page_ids(tool_result, document_part)
    # A draft that carries the field has the takeaway contract: the editor writes each empty takeaway,
    # whatever the field lists. Any other draft is graded as before.
    exempt = _saved_empty_takeaways(document_part, user_context) if editor_page_ids is not None else frozenset()
    if (
        takeaways is not None
        and document_part is not None
        and editor_page_ids is not None
        and _has_narrative(expected_output)
    ):
        fill_started = time.monotonic()
        fill = _fill_editor_takeaways(takeaways, document_part, exempt, agent_id)
        fill_elapsed = time.monotonic() - fill_started
        # The takeaway endpoint is gen-ai too: the reader waits for the slowest request before the document is complete.
        timings.agent_s += fill.waited_s
        log_timer(
            f"[timer] document_skill {conversation_id} editor takeaways complete after {fill_elapsed:.2f}s "
            f"({fill.waited_s:.2f}s for the slowest); {len(fill.filled_page_ids)} written"
        )
        graded_part = fill.document_part

    skill_activated = _skill_activated(
        [*failed_attempt_skill_calls, *all_tool_call_events], _required_skill(expected_output)
    )
    if no_draft:
        evaluation = evaluate_no_draft_response(
            [*retried_calls, *all_tool_call_events],
            all_parts,
            expected_output,
            skill_activated=skill_activated,
            legacy_names=legacy_wire_names(all_parts, [*own_retried_calls, *all_tool_call_events]),
        )
        if unreadable_attempts is not None:
            # A retried attempt may have drafted server-side: a run that passed every check has no verdict (the
            # harness's), one that failed one stays failed.
            evaluation.judge_error = f"{_UNREADABLE_ATTEMPTS}: {unreadable_attempts}"
    else:
        evaluation = evaluate_document_response(
            tool_result,
            graded_part,
            expected_output,
            skill_activated=skill_activated,
            legacy_names=legacy_wire_names(all_parts, [*own_retried_calls, *all_tool_call_events]),
            exempt_takeaways=exempt,
            draft_arguments=_draft_arguments(all_tool_call_events),
            open_document=_saved_definition(user_context),
            dashboard_charts=_dashboard_chart_ids(user_context),
            today=run_day,
        )
    if filtered_pages is not None and evaluation.part_present and document_part is not None:
        filtered_misses = _filtered_page_misses(
            filtered_pages,
            document_part[_PART_TYPE],
            _placed_created_charts(document_part[_PART_TYPE], document_part.get("references")),
        )
        evaluation.page_checks["document_filtered_pages_correct"] = not filtered_misses
        evaluation.failures.extend(filtered_misses)
    elif filtered_pages is not None:
        evaluation.page_checks["document_filtered_pages_correct"] = False
    if unmatched_picks is not None:
        evaluation.clarifying_answers_matched = not unmatched_picks
        evaluation.failures.extend(f"no questionnaire offered the picked option {pick!r}" for pick in unmatched_picks)
    if _asked_first_required(expected_output):
        evaluation.applies = replace(evaluation.applies, asked_first=True)
        evaluation.asked_first = asked_before_draft
        if tool_result is not None and not asked_before_draft:
            evaluation.failures.append("the copilot drafted without asking first")
    if _asked_first_forbidden(expected_output):
        # Read from the turns, not from how a reply reads: a first turn without a draft is a question or a stall.
        evaluation.applies = replace(evaluation.applies, drafted_at_once=True)
        evaluation.drafted_at_once = drafted_on_first_turn
        if tool_result is not None and not drafted_on_first_turn:
            evaluation.failures.append(
                "the copilot drafted only after a turn without a draft, expected a draft at once"
            )
    replies = _clarification_replies(expected_output)
    reply_list = expected_output.get("clarification_reply")
    if isinstance(reply_list, list):
        # A list states how many questions to expect, a one-entry list too, or a range when it ends with optional
        # entries; a single string keeps its old meaning.
        evaluation.applies = replace(evaluation.applies, asked_once_per_reply=True)
        # As many asking turns before the draft as replies, the optional ones at the end may go unasked: one fewer
        # than the required replies leaves a reply unsent, one more than all of them is a question the item does not
        # expect. The draft turn is not one: it ends with the copilot's offer to change the draft. A question on the
        # last turn gets no reply and leaves the run without a draft. A run that never drafts asked before no draft, so
        # it does not pass.
        required = _required_reply_count(reply_list)
        asked_in_range = required <= asking_turns <= len(replies)
        evaluation.asked_once_per_reply = tool_result is not None and asked_in_range and replies_sent == asking_turns
        if not asked_in_range:
            expected_count, per_reply = (
                (str(len(replies)), "one per clarification reply")
                if required == len(replies)
                else (
                    f"{required} to {len(replies)}",
                    f"one per plain reply plus up to {len(replies) - required} optional",
                )
            )
            evaluation.failures.append(
                f"the copilot asked {asking_turns} time(s), expected {expected_count} questions, {per_reply}"
            )
        elif replies_sent != asking_turns:
            evaluation.failures.append(
                f"only {replies_sent} of the {asking_turns} clarification replies went out before the run ended"
            )
        if not evaluation.asked_once_per_reply:
            # A question in words no check knows reads as a stop: the quote shows whether the copilot asked.
            evaluation.failures.extend(
                f"a turn without a draft read as no question: {text[:200]!r}" for text in read_as_no_question
            )
    if fill is not None:
        evaluation.failures.extend(fill.failures)
        if editor_page_ids is not None and fill.readable:
            evaluation.failures.extend(_listed_pages_mismatch(editor_page_ids, fill.generated_page_ids))
        evaluation.fill_error = fill.ungraded_error()
        if fill.error is not None and evaluation.fill_error is None:
            # The run is graded on its other failures; the outage still explains its empty takeaway.
            evaluation.failures.append(f"{fill.error}: the takeaway stays empty")
    if judge is not None and _has_narrative(expected_output) and evaluation.fill_error is None:
        timings.judge_s += _judge_narrative(evaluation, judge, graded_part, question, expected_output["narrative"])
    if reply_judge is not None and "reply" in expected_output:
        judged_text = (
            _every_turn_text(turn_replies) if expected_output["reply"].get("every_turn") is True else reply_text
        )
        timings.judge_s += _judge_reply(evaluation, reply_judge, question, expected_output["reply"], judged_text)
    if figure_values is not None:
        _in_scope, figure_failures = figure_misses(reply_text, figure_values)
        evaluation.page_checks[_FIGURES_SCORE] = not figure_failures
        evaluation.failures.extend(figure_failures)
    if not evaluation.strict_pass:
        # A setup turn the copilot did not act on explains a failure the graded turn shows.
        evaluation.failures.extend(setup_notes)

    return DocumentRunResult(
        conversation_id=conversation_id,
        evaluation=evaluation,
        expects_clarification=_expects_clarification(expected_output),
        asked_first=asked_before_draft,
        tool_result=tool_result,
        document_part=document_part,
        total_turns=turns,
        total_steps=steps,
        reasoning_steps=reasoning_steps,
        response_id=response_id,
        tool_call_events=all_tool_call_events,
        failed_attempt_skill_calls=failed_attempt_skill_calls,
        reasoning_step_events=all_reasoning_step_events,
        timings=timings,
        run_latency_s=time.monotonic() - run_started - harness_read_s,
        takeaways_by_editor=None if fill is None or not fill.generated_page_ids else len(fill.filled_page_ids),
        reply_text=reply_text,
    )


def validate_item(item: DatasetItem) -> None:
    """Refuse an item this kind cannot grade. Raises ValueError; sends no request."""
    _validate_expectation(item.expected_output)
    _validate_user_context(item.user_context)
    _validate_rework_target(item.expected_output, item.user_context)
    if _FIGURES_KEY in item.expected_output:
        validate_reply_figures_document(item.user_context)
    _check_replies_fit(item.expected_output, _DEFAULT_MAX_ITERATIONS)
    for entry in item.expected_output.get("visualizations") or []:
        if not is_exact_string(entry["id"]):
            raise ValueError(f"a visualization's id must be a string without a space around it, got {entry['id']!r}")


def run_agentic_document_skill(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: dict,
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    agent_id: str | None = None,
    judge: LLMJudge | None = None,
    user_context: dict | None = None,
    document_format: DocumentFormat | None = None,
) -> AgenticDocumentSummary:
    """Run the document-skill agentic evaluation K times and return a summary.

    The narrative judge is built only for a fixture that states a ``narrative``, so an item
    without one needs neither the llm-judge extra nor ``OPENAI_API_KEY``.

    ``document_format`` is sent on every turn of every run, see ``ChatClient``; None leaves
    the format to the server's ``enablePublisherV2`` feature flag.

    A takeaway the copilot left to the editor is written through the takeaway endpoint before
    the narrative is graded, see ``_execute_single_document_run``.

    Raises:
        ValueError: the fixture is unusable — see ``_validate_expectation``,
            ``_validate_user_context`` and ``_validate_rework_target``, a ``clarification_reply``
            list needs more turns than ``max_iterations``, ``document_format`` is not a format
            gen-ai accepts, or ``run_as`` is combined with ``initial_conversation_id``. Raised before any
            chat request.
        httpx.HTTPError: the takeaway endpoint refused a request for a reason that is not
            transient and not the copilot's, such as a 404 while the takeaway feature flag is off
            or for an agent that does not exist.
        RuntimeError: a harness precondition failed before the chat: the ``run_as`` token could not be
            minted, or the open document's values for ``reply_figures_in_scope`` could not be executed.
    """
    _validate_expectation(expected_output)
    _validate_user_context(user_context)
    _validate_rework_target(expected_output, user_context)
    if _FIGURES_KEY in expected_output:
        validate_reply_figures_document(user_context)
    _check_replies_fit(expected_output, max_iterations)
    if "run_as" in expected_output and initial_conversation_id is not None:
        # The caller made that conversation as the admin: the run_as user would chat in someone else's conversation.
        raise ValueError("run_as needs a conversation of its own: it cannot be combined with initial_conversation_id")
    document_format = normalize_document_format(document_format)
    if judge is None and _has_narrative(expected_output):
        judge = LLMJudge(_NARRATIVE_EVALUATION_STEPS)
    reply_judge = (
        LLMJudge(
            _EVERY_TURN_REPLY_EVALUATION_STEPS
            if expected_output["reply"].get("every_turn") is True
            else _REPLY_EVALUATION_STEPS
        )
        if "reply" in expected_output
        else None
    )
    # The values the answer is checked against are the harness's: executed once, with ``token``, before any chat.
    figure_values = (
        open_document_values(host, token, workspace_id, user_context or {}) if _FIGURES_KEY in expected_output else None
    )
    run_results: list[DocumentRunResult] = []
    # The harness stays on ``token``; only the chat, its conversation reads and the editor's takeaway requests
    # are the run_as user's, as they are when that user works in the editor.
    with run_as_token(host, token, expected_output.get("run_as")) as chat_token:
        client = ChatClient(
            host=host,
            token=chat_token,
            workspace_id=workspace_id,
            reasoning_effort=reasoning_effort,
            agent_id=agent_id,
            user_context=user_context,
            document_format=document_format,
        )
        # Opens no connection until the first request, which only a draft listing editor pages makes.
        takeaways = TakeawayClient(host=host, token=chat_token, workspace_id=workspace_id)

        try:
            conv_id_0 = initial_conversation_id if initial_conversation_id is not None else client.create_conversation()
            try:
                run_results.append(
                    _execute_single_document_run(
                        client,
                        conv_id_0,
                        question,
                        expected_output,
                        max_iterations,
                        judge,
                        takeaways,
                        user_context,
                        agent_id,
                        reply_judge,
                        figure_values,
                        conversation_is_new=initial_conversation_id is None,
                    )
                )
            finally:
                if initial_conversation_id is None:  # only delete conversations we created
                    client.delete_conversation(conv_id_0)

            for _ in range(1, k):
                conv_id = client.create_conversation()
                try:
                    run_results.append(
                        _execute_single_document_run(
                            client,
                            conv_id,
                            question,
                            expected_output,
                            max_iterations,
                            judge,
                            takeaways,
                            user_context,
                            agent_id,
                            reply_judge,
                            figure_values,
                        )
                    )
                finally:
                    client.delete_conversation(conv_id)
        finally:
            client.close()
            takeaways.close()

    # An ungraded run is a fault of that judge or takeaway request, not of the document: it is left out of
    # pass@K, and it keeps pass^K from holding, since "every run passed" was never verified.
    scored = [r for r in run_results if not r.ungraded]
    return AgenticDocumentSummary(
        run_results=run_results,
        pass_at_k=any(r.evaluation.strict_pass for r in scored),
        pass_power_k=len(scored) == len(run_results) and bool(scored) and all(r.evaluation.strict_pass for r in scored),
        best=max(scored or run_results, key=lambda r: sum(r.evaluation.strict_checks.values())),
    )


class DocumentSkillAssertionError(AgenticAssertionError):
    """Raised when a document-skill evaluation fails."""


def _judge_error_of(run: DocumentRunResult) -> str | None:
    """The judge's own failure, for the harness label, when it is what left the run without a verdict.

    A run that already failed a fixed check is a FAIL whatever the judge would have said, so its
    judge error does not make it a harness error. ``run.judge_error`` also reports a failed
    takeaway request (``fill_error``), which is on the product path and stays a FAIL.
    """
    return run.evaluation.judge_error if run.evaluation.ungraded else None


def evaluate_agentic_document_skill(
    host: str,
    token: str,
    workspace_id: str,
    question: str,
    expected_output: dict,
    k: int = _DEFAULT_K,
    max_iterations: int = _DEFAULT_MAX_ITERATIONS,
    initial_conversation_id: str | None = None,
    agent_id: str | None = None,
    langfuse: object | None = None,
    dataset_item_id: str = "",
    dataset_name: str = "document_skill",
    run_timestamp: str | None = None,
    model_version_override: str | None = None,
    run_metadata_extra: dict | None = None,
    reasoning_effort: ReasoningEffort | None = None,
    submit_trace_link: SubmitTraceLink = run_trace_link_inline,
    gate: EvalGate = DEFAULT_GATE,
    judge: LLMJudge | None = None,
    user_context: dict | None = None,
    document_format: DocumentFormat | None = None,
) -> AgenticEvalOutcome:
    """Run document-skill evaluation, log to Langfuse, and raise on failure.

    Returns the best run's outcome on success; on failure the same values are attached to the
    raised ``DocumentSkillAssertionError`` so callers can retrieve them either way.

    ``document_format`` (``aac-v1``/``aac-v2``) asks gen-ai for that document content format
    on every turn and is recorded as ``document_format`` in the dataset-run metadata; None
    leaves it to the server's ``enablePublisherV2`` feature flag.

    Raises:
        DocumentSkillAssertionError: the gate did not pass.
        ValueError: the fixture is unusable, see ``_validate_expectation``,
            ``_validate_user_context`` and ``_validate_rework_target``. Raised before any chat
            request, so it means a fixture to fix rather than a result to read. Also raised, equally before any
            request, when the caller passes a ``document_format`` gen-ai does not accept, or a
            ``clarification_reply`` list needs more turns than ``max_iterations``.
        JudgeResponseError: the fixture states a narrative and the judge returned no readable
            verdict for any run, or the takeaway endpoint failed transiently while writing the
            takeaways the copilot left to the editor -- an item without a result, not K failures.
        httpx.HTTPError: the takeaway endpoint refused a request for a reason that is not
            transient and not the copilot's, such as a 404 while the takeaway feature flag is off
            or for an agent that does not exist.
    """
    document_format = normalize_document_format(document_format)
    if document_format is not None:
        # Metadata only, not part of the run name: it tells runs apart only when their names
        # already differ, so two runs that share a run_timestamp, dataset and model but not the
        # format still collide on one dataset-run name.
        run_metadata_extra = {**(run_metadata_extra or {}), "document_format": document_format}
    identity = RunIdentity(
        host,
        token,
        workspace_id,
        dataset_name,
        run_timestamp,
        model_version_override,
        run_metadata_extra,
        reasoning_effort,
    )
    langfuse, window_start, scope = open_item_trace(langfuse, identity, dataset_item_id, suffix_runs=k > 1)
    with item_scope(scope):
        summary = run_agentic_document_skill(
            host=host,
            token=token,
            workspace_id=workspace_id,
            question=question,
            expected_output=expected_output,
            k=k,
            max_iterations=max_iterations,
            initial_conversation_id=initial_conversation_id,
            reasoning_effort=reasoning_effort,
            agent_id=agent_id,
            judge=judge,
            user_context=user_context,
            document_format=document_format,
        )

    # Before the Langfuse scores, so a run the harness failed gets its marker there too.
    run_labels = label_runs(summary.run_results, passed=lambda r: r.evaluation.strict_pass, judge_error=_judge_error_of)

    if langfuse is not None and dataset_item_id:
        # Pinned on the calling thread: a deferred poll must not widen its query window.
        window_end = utc_now()

        def _write_scores(ctx: RunTraceContext) -> None:
            stamp_gate_metadata(ctx.run_metadata, k=len(summary.run_results), gate=gate)

            for run_idx, run in enumerate(summary.run_results):
                if run.ungraded:
                    # No verdict decided this run: its other scores would publish a pass the gate
                    # never counted.
                    mark_unscored_run(ctx, run_idx, run.conversation_id, run_labels.error_label(run_idx))
                    continue
                pt = ctx.trace(run.conversation_id)
                strict_checks = run.evaluation.strict_checks
                with ctx.observe(pt, run_idx, conversation_id=run.conversation_id, output=strict_checks) as tid:
                    for score_name, value in strict_checks.items():
                        ctx.score(tid, name=score_name, value=float(value), data_type="BOOLEAN")
                    for name, value in run.diagnostics.items():
                        ctx.score(tid, name=name, value=float(value), data_type="BOOLEAN")
                    if run.summaries_from_data is not None:
                        ctx.score(
                            tid, name="document_summaries_from_data", value=run.summaries_from_data, data_type="NUMERIC"
                        )
                    if run.takeaways_by_editor is not None:
                        ctx.score(
                            tid, name="document_takeaways_by_editor", value=run.takeaways_by_editor, data_type="NUMERIC"
                        )
                    ctx.score(tid, name="turns", value=run.total_turns, data_type="NUMERIC")
                    ctx.score(tid, name="steps", value=run.total_steps, data_type="NUMERIC")
                    log_gate_scores(ctx, tid, gate=gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k)
                    ctx.quality(
                        tid,
                        strict_checks=strict_checks,
                        latency_sec=pt.latency if pt else None,
                        cost_usd=pt.total_cost if pt else None,
                    )

        # Before the pass@K raise: a failing item's scores are the ones worth having.
        submit_trace_scoring(
            submit_trace_link,
            identity,
            langfuse=langfuse,
            dataset_item_id=dataset_item_id,
            # An ungraded run is read only when it joined: its root still has to be exported.
            conversation_ids=conversations_to_link(
                [r.conversation_id for r in summary.scored_run_results],
                [r.conversation_id for r in summary.run_results if r.ungraded],
            ),
            window_start=window_start,
            window_end=window_end,
            suffix_runs=k > 1,
            write_scores=_write_scores,
            scope=scope,
            item_input=question,
        )

    item_timings = sum_timings([r.timings for r in summary.run_results])
    unscored = summary.unscored_errors
    judge_errors = summary.judge_errors
    request_errors = summary.request_errors
    if not summary.scored_run_results:
        # A conversation read that failed is the harness's, not the judge's: named apart.
        unreadable = [error for error in judge_errors if error.startswith(_UNREADABLE_ATTEMPTS)]
        judged = [error for error in judge_errors if not error.startswith(_UNREADABLE_ATTEMPTS)]
        causes = [
            *([f"judge returned no readable verdict for {len(judged)} run(s)"] if judged else []),
            *([f"the retried attempts of {len(unreadable)} run(s) could not be read back"] if unreadable else []),
            *([f"request failed for {len(request_errors)} run(s)"] if request_errors else []),
        ]
        exc_judge = JudgeResponseError(
            f"no run of {len(summary.run_results)} could be graded: {', '.join(causes)}: " + " | ".join(unscored)
        )
        exc_judge.timings = item_timings
        exc_judge.run_latencies_s = [r.run_latency_s for r in summary.run_results]
        attach_labels(exc_judge, run_labels, gate)
        raise exc_judge

    runs_passed = sum(1 for r in summary.run_results if r.evaluation.strict_pass)
    runs_effective = len(summary.run_results)

    best = summary.best

    def _run_detail(run: DocumentRunResult) -> dict[str, Any]:
        """The diagnostic fields for ONE run, shared by the best run and every failing one.

        A closure because the unscored-run summary belongs to the item, not to the run."""
        return {
            **run.evaluation.strict_checks,
            **run.diagnostics,
            "summaries_from_data": run.summaries_from_data,
            **({"takeaways_by_editor": run.takeaways_by_editor} if run.takeaways_by_editor is not None else {}),
            "turns": run.total_turns,
            **({"judge_reasoning": run.evaluation.judge_reasoning} if run.evaluation.applies.narrative else {}),
            "failures": run.evaluation.failures,
            "latency_breakdown": build_latency_breakdown(run.tool_call_events, run.reasoning_step_events),
        }

    detail: dict[str, Any] = {
        **_run_detail(best),
        **({"unscored_runs": len(unscored)} if unscored else {}),
        **({"judge_errors": judge_errors} if judge_errors else {}),
        **({"request_errors": request_errors} if request_errors else {}),
    }
    # Same predicate runs_passed is taken over, so an item's failed_runs and its counts
    # cannot disagree about which runs failed.
    failed_runs = build_failed_runs(
        summary.run_results,
        labels=run_labels,
        detail=_run_detail,
    )

    if not gate_passed(gate, pass_at_k=summary.pass_at_k, pass_power_k=summary.pass_power_k):
        gate_note = failure_message_head(gate, run_labels, runs_passed, failed_runs, len(unscored))
        skill_note = ""
        if not best.evaluation.wire_names_current:
            skill_note = " gen-ai still sends the Report names, so it predates the Document rename."
        elif not best.evaluation.skill_activated and "document_skill_activated" in best.evaluation.strict_checks:
            # Both document skills register under the same flags, so the other one being active
            # rules the flags out and leaves a routing failure.
            required_skill = _required_skill(expected_output)
            other_skill = _BUILDER_SKILL if required_skill == _EDITOR_SKILL else _EDITOR_SKILL
            if _skill_activated([*best.failed_attempt_skill_calls, *best.tool_call_events], other_skill):
                skill_note = (
                    f" It activated {other_skill} instead of {required_skill}: a routing failure, not the flags."
                )
            else:
                skill_note = (
                    f" set_skills never activated {required_skill}: either the copilot routed elsewhere, or the"
                    " skill is not registered. It registers only with enableGenAiReportBuilderSkill and the"
                    " org's enableBusinessBriefingReportsApp both on."
                )
        exc = DocumentSkillAssertionError(
            f"Document skill assertion failed. {gate_note}{skill_note} "
            f"Checks: {best.evaluation.strict_checks}. "
            f"Failures: {'; '.join(best.evaluation.failures) or 'none reported'}."
        )
        exc.reasoning_steps = best.reasoning_steps
        exc.conversation_id = best.conversation_id
        exc.response_id = best.response_id
        exc.timings = item_timings
        exc.detail = detail
        exc.runs_passed = runs_passed
        exc.runs_effective = runs_effective
        exc.failed_runs = failed_runs
        exc.run_latencies_s = [r.run_latency_s for r in summary.run_results]
        attach_labels(exc, run_labels, gate)
        raise exc
    return AgenticEvalOutcome(
        runs_passed=runs_passed,
        shadow=run_labels.shadow(gate),
        runs_effective=runs_effective,
        reasoning_steps=best.reasoning_steps,
        conversation_id=best.conversation_id,
        response_id=best.response_id,
        detail=detail,
        timings=item_timings,
        failed_runs=failed_runs,
        run_latencies_s=[r.run_latency_s for r in summary.run_results],
    )
