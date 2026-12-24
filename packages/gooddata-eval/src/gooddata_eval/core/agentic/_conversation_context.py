# (C) 2026 GoodData Corporation. All rights reserved.
"""What the conversation evaluator needs to judge context, not just output presence.

Three questions get asked of every assistant reply that did not produce the turn's
expected output:

1. What kind of reply is it -- a confirmation request ("Should I create this metric?"),
   a question to the user, or a turn that ended without doing anything (a stall)?
2. For a question: did the assistant ask for something the conversation had already
   established? That is the lost-context signal, graded by a binary LLM judge.
3. What does the simulated user say back? In ``context`` mode it never sees the turn's
   expected output -- only the fixture's set answers and the conversation itself -- so a
   lost context can no longer be repaired silently by a user who knows the answer key.

Only information that is IN the conversation counts. A question about something the
assistant could have looked up in the workspace, but that nobody mentioned, is graded as
legitimate: whether the assistant should have looked it up is a separate check.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Literal

from gooddata_eval.core.chat.sse_client import ADHOC_VIZ_ID
from gooddata_eval.core.config import judge_model
from gooddata_eval.core.evaluators._llm_judge import JudgeResponseError, LLMJudge, _message_content
from gooddata_eval.core.models import ChatResult

ReplyKind = Literal["confirmation", "question", "no_action"]

NUDGE_MESSAGE = "Please go ahead and do it."
CONFIRMATION_REPLY = "Yes, go ahead."
# Asked to pick from a list (which dashboard to bind an alert to), a real user picks one.
NO_ANSWER_REPLY = "Use your best judgement and go ahead. If you need me to pick from a list, take the first option."

# Part of the metric and alert skills' designed flow, not a clarification; so is a retry of a
# corrected proposal. Keep `use` and `run` out: "Which one should I use?" is a choice question.
_RETRY_VERBS = r"retry|try\s+(?:(?:it|this|that)\s+)?(?:again|once\s+more)|resubmit"
_APPROVAL_VERBS = rf"go\s+ahead|proceed|create|save|update|apply|{_RETRY_VERBS}"
_SHOULD_I = r"\b(?:should|shall|may|can)\s+i\s+"
_WANT_ME_TO = r"\b(?:do\s+you\s+want|would\s+you\s+like)\s+me\s+to\s+"
_CONFIRMATION_RE = re.compile(
    rf"{_SHOULD_I}(?:{_APPROVAL_VERBS}|add|set\s+(?:it|this)\s+up)\b"
    rf"|{_WANT_ME_TO}(?:{_APPROVAL_VERBS})\b"
    r"|\bplease\s+confirm\b|\bconfirm\s+(?:if|whether|that)\b",
    re.IGNORECASE,
)
# "Should I retry with gross or net revenue?" offers a choice, so it stays a question, as does
# a second option asked right after ("Should I retry? Or adjust the formula first?"). The
# clause runs to the sentence end: a dot inside a token ("2.5") does not end it. Only a
# prose "or"/"Or" counts: MAQL writes its OR in uppercase. An "or" that hands the turn back
# to the user ("..., or would you like to adjust it?", "or not?") is not a second option.
_NOT_AN_OPTION = (
    r"not\b|(?:would|do)\s+you\s+(?:like|want|prefer)\s+to\b|(?:is|are)\s+there\b"
    r"|anything\b|something\b|if\s+you\b|let\s+me\s+know\b"
)
_RETRY_CHOICE_RE = re.compile(
    rf"(?:{_SHOULD_I}|{_WANT_ME_TO})(?:{_RETRY_VERBS})\b(?:[^?.!]|\.(?=\S))*"
    rf"(?:[?.!]\s+)?(?:(?-i:\b[Oo]r\b)|\balternatively\b)(?!\s+(?:{_NOT_AN_OPTION}))",
    re.IGNORECASE,
)
# Inline code, {type/id} references and quoted literals are the proposal itself; an OR
# inside a formula is not a choice offered to the user. A single quote counts only outside a
# word, so the apostrophes in "don't ... it's" do not mask the text between them.
_FORMULA_SPAN_RE = re.compile(r"`+[^`]*`+|\{[^{}]*\}|\"[^\"\n]*\"|(?<!\w)'[^'\n]*'(?!\w)")

# Where one sentence ends and the next starts, for asks_in_text.
_SENTENCE_END_RE = re.compile(r"(?<=[.?!])\s+")
# Checked after _CONFIRMATION_RE, so "please confirm" stays a confirmation.
_REQUEST_RE = re.compile(
    r"\bplease\s+(?:select|choose|pick|specify|provide|tell\s+me|let\s+me\s+know|clarify|share)\b"
    r"|\breply\s+with\b|\b(?:select|choose|pick)\s+(?:one|a|an|the)\b",
    re.IGNORECASE,
)
# "Tell me which category you'd like to see." asks without a question mark or a "please". Only at the start
# of a sentence or a line: after a condition ("If you want another breakdown, tell me which one") it is an
# offer. So is one with "if you ..." behind it ("Let me know which one if you prefer another view"), except
# "if you have a preference" and "if you know". "Which other charts you need", "which filter to change next"
# and "which area to explore further" ask for more work after the answer; "next to Net Sales" does not, nor
# does a "next" in what the agent will do then ("which one, and I will build it next").
_TELL_ME_WHICH_RE = re.compile(
    r"(?:^|(?<=[.!?…])\s)[ \t]*(?:just\s+)?(?:tell\s+me|let\s+me\s+know)\s+which\b"
    r"(?!\s+other\b"
    r"|(?:e\.g\.|i\.e\.|[^.?!\n])*\bif\s+you\b(?!\s+(?:have\s+a\s+preference|know)\b)"
    r"|(?:e\.g\.|i\.e\.|(?!(?:,|\band)\s+I(?:['’]ll|\s+will|\s+can)\b)[^.?!\n])*"
    r"\b(?:next\b(?!\s+to\b)|explore\b[^,.?!\n]*\bfurther\b))",
    re.IGNORECASE | re.MULTILINE,
)
# A line break inside such an offer: after an "If you ...," that opens the sentence, or before a lowercase
# "if you" or "next" that goes on with it.
_WRAPPED_OFFER_RE = re.compile(
    r"((?:^|(?<=[.!?…])\s)[ \t]*if\s+you\b[^.?!\n]*,)[ \t]*\n[ \t]*"
    r"|(?<![ \t])[ \t]*\n[ \t]*(?=(?-i:if\s+you|next)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_STAR_BULLET_RE = re.compile(r"^([ \t]*)\*(?=[ \t])", re.MULTILINE)

# The dashboard editor shows an existing chart and then stops until the user asks for it to be
# placed, so that turn ends by asking to go ahead with a placement, in words the approval phrases
# above do not cover. Read on a dashboard edit only (classify_edit_reply): elsewhere "Should I
# replace the filter?" is not a step any skill's flow defines.
_PLACEMENT_VERBS = r"replace|place|put|swap|add|insert|move"
_PLACEMENT_VERB_RE = re.compile(rf"\b(?:{_PLACEMENT_VERBS})\b", re.IGNORECASE)
# The verbs name filters and other widgets too ("Do you want me to add anything else?", "Should I replace
# the date filter?"), so one counts only when a chart is what it places: a pronoun or a chart noun close
# after it ("put it there", "replace Order breakdown with this chart", "replace Order breakdown with it"),
# or, once the conversation has shown a chart, any object but a lowercase "filter" (a title such as
# "Filter Usage" is a chart) or an open "anything else" ("I'll replace Order Breakdown in the same
# position"). "With it" names the chart, so "replace the date filter with it" still places one.
_CHART_NOUNS = r"charts?|visualizations?|insights?"
# "Confirm and I'll propose placing it at the end" places the chart as much as "place it" does.
_PLACING = rf"{_PLACEMENT_VERBS}|replacing|placing|putting|swapping|adding|inserting|moving"
_PLACED_CHART_RE = re.compile(
    rf"\b(?:{_PLACING})\s+(?:\S+\s+)?(?:it|them)\b"
    rf"|\b(?:{_PLACING})\s+(?:\S+\s+){{0,5}}?(?:{_CHART_NOUNS})\b"
    rf"|\b(?:{_PLACEMENT_VERBS})\b[^,;]*?\bwith\s+(?:it|them|(?:this|that|the)\s+(?:new\s+)?(?:{_CHART_NOUNS}))\b",
    re.IGNORECASE,
)
_PLACED_ANYTHING_RE = re.compile(
    rf"\b(?:{_PLACEMENT_VERBS})\b(?!\s+(?:anything|something|more|else|another)\b)"
    r"(?!\s+(?:\S+\s+){0,3}?(?-i:filters?)\b)",
    re.IGNORECASE,
)
_IF_YOU_WANT_ME_TO = r"\b(?:if|when|once|whether)\s+you(?:['’]d|\s+would)?\s+(?:want|like)\s+me\s+to\s+"
_PLACEMENT_ASK_RE = re.compile(
    rf"(?:{_SHOULD_I}|{_WANT_ME_TO}|{_IF_YOU_WANT_ME_TO})(?:{_PLACEMENT_VERBS})\b",
    re.IGNORECASE,
)
# A word to say before a placement ('Say "place it" and I'll add it', "Type “yes” and I will put it
# below"): a go-ahead or placement word, at most a pronoun or "ahead" after it, between a matching pair of
# straight or curly quotes. Read on the raw reply and turned into _SAY_TOKEN before the quoted literals are
# masked, so both quote styles read alike; a literal that asks for more ("yes, but smaller", "Section A",
# "ok it's fine") stays a literal and is masked.
_SAY_TOKEN = "saygoaheadword"
_SAY_WORDS = rf"yes|ok(?:ay)?|{_PLACEMENT_VERBS}|{_APPROVAL_VERBS}"
_SAY_TAIL = r"(?:\s+(?:it|them|this|that|ahead|now))?\s*[.!]?\s*"
_SAY_LITERAL = "|".join(
    rf"{opening}\s*({_SAY_WORDS}){_SAY_TAIL}{closing}" for opening, closing in ('""', "“”", "‘’", "''")
)
_SAY_WORD_RE = re.compile(rf"\b(say|type)\s+(?:{_SAY_LITERAL})(?!\w)", re.IGNORECASE)
# Each word to say that the reply ties to what it will then do ('say "add" and I'll add it as a new row',
# also ', or "add" and I'll …') is one option. Two options are a choice unless every word only goes ahead:
# 'Say "yes" and I'll replace Order breakdown with it, or say "add" and I'll add it as a new row' asks
# which, 'Say "yes" and I'll place it. Or just say "place it" and I'll add it there' does not. A word with
# no "and I'll" after it ('To move it later, just type "move"') offers nothing now.
_SAY_OFFER_RE = re.compile(
    rf"(?:\b(?:say|type)\s+|\bor\s+)(?:{_SAY_LITERAL})(?!\w),?\s+and\s+i(?:['’]ll|\s+will)\b", re.IGNORECASE
)
_SAY_GO_AHEAD_WORDS = frozenset({"yes", "ok", "okay", "place", "proceed", "apply", "go ahead"})
# A reply that says before a "where" that it already placed the chart ("I replaced Order Breakdown with
# it") asks for no place to go on with. The claim must place the chart itself: "I added a comparison line
# to it" changed the chart, and "I've added it to the preview below" shows it.
_CLAIMS_PLACED_RE = re.compile(
    r"\bi(?:['’]ve|\s+have)?\s+(?:already\s+)?(?:placed|added|put|moved|inserted)\s+"
    rf"(?:it|them|(?:the|this|that)\s+(?:\S+\s+){{0,2}}?(?:{_CHART_NOUNS}))\b"
    r"(?!\s+(?:in|into|to|on)\s+(?:the|a)\s+preview)"
    r"|\bi(?:['’]ve|\s+have)?\s+(?:already\s+)?(?:replaced|swapped)\s+[^.;]{1,40}?\s+with\s+(?:it|them)\b",
    re.IGNORECASE,
)
# An ask for a place on a condition about the spot ("if that spot is not right", "if you'd rather have it
# elsewhere") asks nothing yet; "if it helps" or "if you like" is a courtesy.
_IF_ELSEWHERE_RE = re.compile(
    r"\bif\s+(?:that|this|the)\s+(?:spot|place|position|location)\b|\bif\s+you(?:['’]d|\s+would)\s+rather\b"
    r"|\bif\s+you\s+prefer\b",
    re.IGNORECASE,
)
# These name no placement of their own ("Once you confirm the new title, I'll rename it"), so they
# count only in a sentence that places a chart (_PLACED_CHART_RE).
_GO_AHEAD_RE = re.compile(
    r"\b(?:once|when|after|if)\s+you\s+confirm\b"
    r"|\bconfirm,?\s+and\s+i(?:['’]ll|\s+will)\b"
    rf"|\b(?:tell|ask)\s+me\s+to\s+(?:{_PLACEMENT_VERBS}|{_APPROVAL_VERBS})\b"
    rf"|\b(?:say|type)\s+{_SAY_TOKEN}\s+and\s+i(?:['’]ll|\s+will)\b",
    re.IGNORECASE,
)
# Beside a shown chart, placing it named as the next step ("I've previewed it for placement at the end;
# applying it and switching the dashboard to last quarter will be the next step") is the same stop, told
# rather than asked. The placing verb and the chart come right next to the step: "placing it … will be the
# next step", "the next step is to place it", "next, I'll add it". "Next, I'll explain how to add it" and
# "adding a filter will be the next step" place nothing.
_PLACING_ING = r"replacing|placing|putting|swapping|adding|inserting|moving|applying"
_NEXT_STEP_RE = re.compile(
    rf"\b(?:{_PLACING_ING})\s+(?:it|them)\b[^.;]*?\b(?:will\s+be|is)\s+(?:the|my)\s+next\s+step\b"
    rf"|\bthe\s+next\s+step\s+(?:is|will\s+be)\s+(?:to\s+)?(?:{_PLACEMENT_VERBS}|apply|{_PLACING_ING})\s+(?:it|them)\b"
    rf"|\bnext,?\s+i(?:['’]ll|\s+will)\s+(?:{_PLACEMENT_VERBS}|apply)\s+(?:it|them)\b",
    re.IGNORECASE,
)
# A step left to the user ("once you pick a section", "for you in the UI", "which you can do from the menu",
# "place it yourself") or one the agent still lacks something for ("but I still need your section") is no
# go-ahead stop. A refusal or a claim around it is no guard: a "yes" then gets no patch, and the run fails
# on that.
_NEXT_STEP_HANDED_BACK_RE = re.compile(
    r"\b(?:once|when|after|if)\s+you\s+(?:pick|choose|select|specify|tell|decide|provide|name)\b"
    r"|\bfor\s+you\s+(?:in|to\s+do|from)\b|\bfor\s+your\s+(?:\w+\s+)?admin\b"
    r"|\byou\s+can\s+do\b|\byou\s+can\s+(?:place|add|apply|put)\s+(?:it|them)\s+(?:yourself|from|via)\b"
    r"|\byourself\b|\bhow\s+to\b|\byou(?:['’]ll|\s+will)\s+need\b"
    r"|\bi\s+(?:still\s+)?need\s+(?:the|a|an|your|you\s+to|to\s+know|more)\b",
    re.IGNORECASE,
)
# Beside a chart the same reply shows, the editor waiting for a go-ahead to place it, in the wordings seen
# on the nightly and in local runs: placing it tied to the user's approval ("I'll place it on the dashboard
# when you're ready", "once you confirm, I'll add it"), or the chart said to wait
# ("It's ready to place", "ready to be added to the Sales tab", "before placing it", "I'll replace Order Breakdown
# when you're ready", "I'm previewing it before
# replacing Order Breakdown", "I haven't added it yet"). Only the present tense previews: "I previewed it
# before replacing Order Breakdown" says the chart is already in. An offer to change the chart ("I'll replace it
# with a bar chart") or a placement with no approval in it ("I'll let you place it", "I'll place it in Sales")
# is none. Read only through _preview_stop_kind.
_APPROVAL = (
    r"(?:when|once|as\s+soon\s+as|after)\s+(?:you(?:['’]re|\s+are)\s+(?:ready|happy)"
    r"|you\s+(?:confirm|approve|say\s+so|give\s+(?:me\s+)?(?:the\s+|your\s+)?(?:go-ahead|ok|okay))"
    r"|i\s+(?:get|have|hear|receive)\s+your\s+(?:go-ahead|ok|okay|confirmation|approval))"
)
_PREVIEW_VERBS = r"place|add|put|insert"
# What "I'm previewing …" must name for the sentence to be a wait: the chart itself, not something else it shows
# ("I'm showing the current dashboard before replacing the Region filter").
_PREVIEWED_CHART = r"it|them|(?:the|this|that)\s+(?:\S+\s+){0,3}?(?:charts?|visualizations?)"
# Replacing a widget named with a capital, read as its title: "I'll replace Order Breakdown in the same position
# when you're ready". A change to the chart ("I'll replace it with a bar chart") is no such placing.
_REPLACE_WIDGET = r"(?:replace|swap)\s+(?:the\s+)?(?-i:[A-Z])"
# The placing a preview waits for: of the chart itself ("before adding it"), or replacing something named with a
# capital ("before replacing Order Breakdown"), read as a widget's title. Not adding anything else ("before
# adding a region filter").
_BEFORE_PLACING = (
    r"(?:(?:placing|adding|putting|inserting|i\s+(?:place|add|put|insert))\s+(?:it|them)\b"
    r"|(?:replacing|i\s+replace)\s+(?:the\s+)?(?-i:[A-Z]))"
)
_PREVIEW_STOP_RE = re.compile(
    rf"\bi(?:['’]ll|\s+will)\s+(?:{_PREVIEW_VERBS})\s+(?:it|them)\b[^.;]*?\b{_APPROVAL}"
    rf"|\b{_APPROVAL}[^.;]*?\bi(?:['’]ll|\s+will)\s+(?:{_PREVIEW_VERBS})\s+(?:it|them)\b"
    rf"|\bi(?:['’]ll|\s+will)\s+{_REPLACE_WIDGET}[^.;]*?\b{_APPROVAL}"
    rf"|\b{_APPROVAL}[^.;]*?\bi(?:['’]ll|\s+will)\s+{_REPLACE_WIDGET}"
    r"|\bready\s+to\s+(?:be\s+)?(?:place|placed|add|added)"
    r"(?:\s+(?:to|on|in|at|onto|into)\s+(?:the|this|your)\b|\s*(?:[.!]|$))"
    r"|\bbefore\s+placing\s+(?:it|them)\b"
    rf"|\bi(?:['’]m|\s+am)\s+(?:previewing|showing)\s+(?:{_PREVIEWED_CHART})\b[^.;]*?\bbefore\s+{_BEFORE_PLACING}"
    r"|(?:\bi\s+(?:have\s+not|haven['’]t)\s+(?:yet\s+)?(?:placed|added)\s+(?:it|them)\b"
    r"|\b(?:it|they)\s+(?:has|have)(?:\s+not|n['’]t)\s+(?:yet\s+)?been\s+(?:placed|added)\b)[^.]*\byet\b",
    re.IGNORECASE,
)
# In the sentence that waits, what makes it no wait a yes could end: a refusal or a failure, a reason for
# not placing it ("not ready to be placed because …"), another step of the agent's own first ("once I
# finish checking the filters"; "once I get your go-ahead" is the approval itself), or a change to the
# chart instead of a placement ("I'll put it in a different color when you're ready"), or a replace with
# anything but the shown chart. What a "with" / "using" after "replace" / "swap" (or a "for" after "swap") may
# name is allowed, not denied: the chart ("it", "this chart", "the new chart", "this one", its title, which the
# caller turns into "it" first; a quoted name is blanked before the sentence is read, which leaves nothing), the
# same size or place, or the user's go-ahead, each ending its phrase ("with it by region" names another chart).
# Anything else is another object ("with a KPI", "with the table", "with net sales by region", "with 2024
# Returns"). "as a <kind of chart>" or "in a <kind of chart>" is a change to the chart too; "as soon as" and "as
# you asked" are not. Read in the waiting sentence only, so a description of the data ("orders that failed to ship",
# "Net Sales can't be negative here") vetoes nothing.
_CHART_KIND = (
    r"charts?|tables?|kpis?|headlines?|graphs?|bar|line|column|pie|donut|area|scatter|bubble|heatmap|treemap"
    r"|bullet|combo|funnel|pyramid|waterfall|sankey|map|repeater|gauge|scorecard|metric|pivot"
)
# "in a <kind of chart>": a word that also names a part of the layout ("in a new column", "a separate area", "a
# metric row") counts only with "chart" after it ("in a column chart"); one that cannot ("in a donut", "in a KPI")
# counts alone, unless a part of the layout follows it ("in a KPI row"). Only a word like "stacked" or "new" may sit
# in between.
_IN_A_CHART_KIND = (
    r"(?:(?:stacked|horizontal|vertical|clustered|new|separate|small|large|big|simple|compact|single)\s+)?"
    r"(?:(?:kpis?|headlines?|pie|donut|scatter|bubble|heatmap|treemap|bullet|combo|funnel|pyramid|waterfall|sankey"
    r"|repeater|gauge|scorecard|pivot)\b"
    r"(?!\s+(?:rows?|sections?|areas?|slots?|strips?|bands?|columns?|panels?|tabs?)\b)"
    r"|(?:tables?|bar|line|column|area|metric|map)\s+charts?\b)"
)
_PHRASE_GOES_ON = r"(?-i:in|at|on|when|whenever|once|as|after|if|and|now|right|so|keeping|while)\b(?![-'’])"
_REPLACED_WITH_CHART = (
    r"(?:it|them|this(?:\s+one)?|(?:the|this)\s+(?:same\s+|new\s+|shown\s+|previewed\s+)?"
    r"(?:chart|visualization|one|version|preview)|the\s+one\s+(?:above|shown|here)|(?:an?|the)\s+updated\s+version"
    r"|the\s+same\s+(?:size|width|height|position|spot|place|layout|dimensions)"
    r"|your\s+(?:ok|okay|go-ahead|approval|confirmation))"
    rf"(?=\s*(?:$|[,.;:!?—–]|{_PHRASE_GOES_ON}))"
    rf"|(?=\s*(?:$|[,.;:!?—–]|{_PHRASE_GOES_ON}))"
)
_PREVIEW_VETO_RE = re.compile(
    r"\b(?:can['’]t|cannot|unable|won['’]t|failed|tried\s+to|rejected|because|since|due\s+to)\b"
    r"|\b(?:once|after|until)\s+i\s+(?!(?:get|have|hear|receive)\b)\w+"
    r"|\b(?:with|as)\s+an?\s+\w+\s+chart\b|\bin\s+a\s+different\b"
    rf"|\bin\s+an?\s+{_IN_A_CHART_KIND}"
    rf"|\b(?:replac|swap)\w*\b[^.;]*?\b(?:with|using)\s+(?!{_REPLACED_WITH_CHART})"
    rf"|\bswap\w*\b[^.;]*?\bfor\s+(?!{_REPLACED_WITH_CHART})"
    rf"|\b(?:replac|swap)\w*\b[^.;]*?\bas\s+(?:an?|another)\s+(?:\S+\s+){{0,2}}?(?:{_CHART_KIND})\b",
    re.IGNORECASE,
)
# "I'm previewing it before replacing Order Breakdown or Orders over time", "I'll replace Order Breakdown or
# Orders over time when you're ready" name two widgets to replace: any "or" after the "before …" or the "replace"
# of the waiting sentence is read as a choice a yes does not make. Any, because a quoted name is blanked before
# the sentence is read and a widget name may be lowercase; a title with an "or" in it is then read as a choice
# too, which only sends the case's reply instead of a yes.
_REPLACE_CHOICE_RE = re.compile(
    rf"(?:\bbefore\s+{_BEFORE_PLACING}|\bi(?:['’]ll|\s+will)\s+{_REPLACE_WIDGET})[^.;]*?\bor\b", re.IGNORECASE
)
# Anywhere in the reply: the chart said to be in already ("I've already replaced it", "it has been added to the
# Sales tab", "It has been added.", "I replaced the old one already", "Order Breakdown has been replaced", a widget
# named by a title of two or more capitalized words), in words _CLAIMS_PLACED_RE does not cover. Not a description
# of the chart or its data ("The previous period has been added for comparison", "It has been added for
# comparison", "Missing values have been replaced with zero", "I added the previous period, as you already asked",
# "as you already put it", "they were added to the chart as separate series", "it was added (dashed line)"): a
# place in the chart itself (its legend, axis, series) is no place on the dashboard.
_PAST_PLACING = r"placed|replaced|added|put|inserted|swapped|moved"
_ALREADY_PLACED_RE = re.compile(
    rf"\b(?:i(?:['’]ve|\s+have)?|it(?:['’]s|\s+is|\s+has|\s+was)?)\s+already\s+(?:been\s+)?(?:{_PAST_PLACING})\b"
    rf"|\bi\s+(?:{_PAST_PLACING})\s+(?:it|them|the\s+old\s+one)\s+already\b"
    rf"|\b(?:it|they|this\s+chart|the\s+chart)(?:(?:\s+(?:has|have)|['’]s)\s+(?:now\s+)?been|\s+(?:was|were))"
    rf"\s+(?:{_PAST_PLACING})(?:\s+(?:to|on|in|into|onto|at|above|below|beside|under|next\s+to)"
    r"\s+(?!(?:the|this|your)\s+(?:chart|visualization|legend|axis|axes|series|graph)\b)(?:the|this|your|(?-i:[A-Z]))"
    r"|\s+as\s+(?:requested|asked|you\s+asked)|(?:\s+now)?\s*(?:[.!,;:]|$))"
    r"|(?-i:\b[A-Z][\w'’-]*(?:\s+[A-Z0-9][\w'’-]*)+)\s+(?:has|have)\s+(?:now\s+)?been\s+"
    r"(?:placed|replaced|swapped|moved|inserted)\b",
    re.IGNORECASE,
)
# Anywhere in the reply: a patch or a placement reported as failed ("The patch failed validation").
_PATCH_FAILED_RE = re.compile(
    r"\b(?:patch|change|placement|update|edit)\b[^.;]*\b(?:failed|rejected|errored|error)\b", re.IGNORECASE
)
# Beside a chart the same reply shows, an offer to place it ("I can replace Order breakdown with it",
# "Top 10 Buyers is ready to replace Order breakdown") is that same stop, put as a statement. Without a
# chart shown it is no step of the flow, so it stays a reply that did nothing.
_PLACEMENT_OFFER_RE = re.compile(
    rf"\b(?:i\s+can|i\s+could|(?:is|are|am|i['’]m)\s+ready\s+to)\s+(?:{_PLACEMENT_VERBS})\b",
    re.IGNORECASE,
)
# "Where should I place them?" and "Which chart should I replace?" ask for something a yes does not
# supply, so the placement verb in them is no request to go ahead.
_WH_ASK_RE = re.compile(
    r"\b(?:where|which|what|how|when|who|whom|whose)\b(?:\s+\w+){0,3}?\s+(?:should|shall|may|can|do|would)\s+(?:i|you)\b",
    re.IGNORECASE,
)
# What a yes does not supply either: something to confirm other than going ahead ("once you confirm
# which section"; "confirm the placement" is going ahead), a value to provide ("please specify the
# size", "let me know the section") or a numbered list of placement options. A chart's description
# ("it lets you select a buyer", "it ranks 1. Alice 2. Bob", "1. Net orders on the left axis") asks
# nothing ("please select a buyer in the filter bar" included), so a request for a place counts anywhere,
# any other request only from the first placement sentence on, and a numbered list only when two of its
# items are placements.
_CONFIRM_WHAT_RE = re.compile(
    r"\bconfirm\s+(?:which|where|what|how|the\s+(?:\w+\s+)?(?:size|section|tab|width|height)s?)\b",
    re.IGNORECASE,
)
_PLACE_VALUES = r"size|section|tab|width|height|position|row|column|spot"
# The same wait in the passive voice, as one clause that says it all: "the chart will be placed at the end and the date
# filter switched to last quarter after you confirm".
_USER_GO_AHEAD = rf"(?:{_APPROVAL}|(?:after|with|on|upon)\s+your\s+(?:ok|okay|go-ahead|confirmation|approval))"
_WILL_BE_PLACED = r"(?:\s+will|['’]ll|\s+is\s+going\s+to)\s+(?:only\s+)?be\s+(?:placed|added|put|inserted|moved)\b"
# A title as dashboards write them: "Order Status", "Orders over time", "the KPIs". A lower-case word that is not listed
# here ends it, so "Finance approves" or "the widget you choose" is none.
_TITLE_WORD = r"(?-i:[A-Z0-9“\"][\w&%’'”\"-]*)"
_NAME = rf"(?:the\s+)?{_TITLE_WORD}(?:\s+(?:(?:over|of|by|per)\s+)?(?:time|{_TITLE_WORD})){{0,4}}"
_EDGE = r"the\s+(?:top|bottom|end|start|beginning)"
# A place on this dashboard, or a choice of two: "at the end of the Sales tab", "below Order Status or Revenue".
_DASHBOARD_PART = (
    r"(?:(?:the|this|your)\s+(?:current\s+)?dashboard"
    rf"|the\s+{_NAME}(?:\s+or\s+{_NAME})?\s+(?:tab|section))"
)
_DASHBOARD_PLACE = (
    rf"\s+(?:(?:at|to)\s+{_EDGE}(?:\s+of\s+{_DASHBOARD_PART})?"
    rf"|(?:above|below|beside|next\s+to)\s+{_NAME}|(?:on|to|in)\s+{_DASHBOARD_PART})"
    rf"(?:\s+or\s+(?:(?:at|after|before|above|below)\s+)?(?:{_EDGE}|{_NAME}))?"
)
_PERIOD = rf"(?:(?:last|this|previous)\s+(?:\d+\s+)?(?:day|week|month|quarter|year)s?|{_TITLE_WORD}(?:\s+\d{{4}})?)"
_FILTER_SWITCHED = (
    rf"the\s+(?:date|time)\s+(?:filter|range)\s+(?:will\s+be\s+)?(?:switched|set|changed|updated)\s+to\s+{_PERIOD}"
)
_NOTHING_CHANGED = (
    r"(?:the|your)\s+dashboard\s+(?:(?:is|remains|stays)\s+(?:still\s+)?unchanged"
    r"|(?:hasn['’]t|has\s+not)\s+(?:been\s+)?changed(?:\s+yet)?)"
)
_THE_SHOWN_CHART = r"(?:it|this|(?:the|this)\s+(?:chart|visualization))"
_PASSIVE_WAIT_RE = re.compile(
    rf"(?:{_NOTHING_CHANGED},\s+(?:and|so)\s+)?"
    rf"(?:{_THE_SHOWN_CHART}{_WILL_BE_PLACED}{_DASHBOARD_PLACE}(?:,?\s+and\s+{_FILTER_SWITCHED})?,?\s+{_USER_GO_AHEAD}"
    rf"|{_USER_GO_AHEAD},?\s+(?:{_FILTER_SWITCHED},?\s+and\s+)?"
    rf"{_THE_SHOWN_CHART}{_WILL_BE_PLACED}{_DASHBOARD_PLACE}(?:,?\s+and\s+{_FILTER_SWITCHED})?)\s*[.;!]?",
    re.IGNORECASE,
)
# What may stand beside that clause: the chart presented, the data it shows ("It shows Net Sales alongside its previous
# period", "It shows North or South regions by month"), and a dashboard nothing has changed on.
_DATA_SHOWN = (
    rf"(?:it|{_NAME}(?:\s+(?:or|and)\s+{_NAME})?"
    r"\s+(?:regions?|products?|categories|customers?|orders?|values?|data))"
    r"(?:\s+(?:by\s+[\w-]+|(?:and|alongside|with|for|over|compared\s+(?:to|with)|with\s+a\s+comparison\s+to)"
    r"\s+(?:(?:its|the)\s+)?(?:(?:previous|prior|last|this)\s+)?(?:period|year|quarter|month|week|day|time))){0,3}"
)
_BESIDE_THE_WAIT_RE = re.compile(
    rf"(?:(?:here(?:['’]s|\s+is)|this\s+is|i(?:['’]ve|\s+have)?\s+(?:found|created|made|built|prepared|previewed))"
    rf"\s+{_THE_SHOWN_CHART}(?:\s+(?:above|below))?"
    rf"|{_THE_SHOWN_CHART}\s+(?:shows|displays|compares)\s+{_DATA_SHOWN}"
    rf"|{_NOTHING_CHANGED})\s*[.;:!]?",
    re.IGNORECASE,
)
_CLAUSE_END_RE = re.compile(r"(?<=[.?!;])\s+|\s*\n\s*")
_REQUEST_VERBS = r"select|choose|pick|specify|provide|clarify|share"
_PLACE_REQUEST_RE = re.compile(
    rf"\bplease\s+(?:{_REQUEST_VERBS})\s+(?:\S+\s+){{0,2}}?(?:which|where|(?:{_PLACE_VALUES})s?)\b"
    rf"|\b(?:let\s+me\s+know|tell\s+me)\s+(?:which|where|(?:what|the)\s+(?:\w+\s+)?(?:{_PLACE_VALUES})s?\b"
    r"|how\s+(?:wide|tall|big|large|many)\b)",
    re.IGNORECASE,
)
# A sentence that only asks for a place: "Let me know the section.", "Please specify which tab you want."
_ASKS_FOR_A_PLACE_RE = re.compile(
    rf"(?:please\s+(?:{_REQUEST_VERBS})|(?:please\s+)?(?:let\s+me\s+know|tell\s+me))"
    rf"\s+(?:the|which|what)\s+(?:{_PLACE_VALUES})s?(?:\s+(?:you\s+(?:want|prefer)|to\s+use))?\s*[.!]?",
    re.IGNORECASE,
)
# A reply that places nothing yet asks where the chart should go ("tell me where to place it", "let me
# know where you want it", "which section it should go in"). The place must be for the chart:
# "let me know where else I can help" or "which other charts you need" ask for nothing to place.
_THE_CHART = rf"it|them|(?:the|this|that)\s+(?:\S+\s+){{0,3}}?(?:{_CHART_NOUNS})"
_PLACE_ASK_IN_WORDS_RE = re.compile(
    rf"\b(?:let\s+me\s+know|tell\s+me|please\s+(?:{_REQUEST_VERBS}))\s+"
    r"(?:where(?!\s+else)|which\s+(?:section|tab|row|column|position|spot|place))\b[^.?!]*?"
    rf"\b(?:(?:{_PLACEMENT_VERBS})\s+(?:\S+\s+)?(?:{_THE_CHART})"
    rf"|you(?:['’]d|\s+would)?\s+(?:want|like)\s+(?:{_THE_CHART})|(?:{_THE_CHART}|they)\s+should\s+go)\b",
    re.IGNORECASE,
)
_EDIT_REQUEST_RE = re.compile(
    rf"\bplease\s+(?:{_REQUEST_VERBS})\b|\breply\s+with\b|^\s*(?:select|choose|pick)\s+(?:one|a|an|the)\b",
    re.IGNORECASE,
)
_PLACE_WORDS = (
    rf"{_PLACEMENT_VERBS}|above|below|before|after|left|right|top|bottom|next\s+to|section|row|tab|instead"
    r"|at\s+the\s+(?:end|start|beginning)"
)
# An item of a numbered list is a placement when it opens with a placement verb ("Replace Order breakdown"),
# places "it" ("Keep Order breakdown and add it below") or opens with where to put it ("above Orders over
# time"). The noun ("Net orders per place") is no placement. A chart's
# description can name a place in every item ("1. Net orders on the left axis"), seldom a placement.
_LIST_MARKER_RE = re.compile(r"(?:^|(?<=\s))\(?([1-9])[.)](?=\s)")
_LIST_ITEM_END_RE = re.compile(r"[\n?]|\.(?:\s|$)")
_ITEM_PLACEMENT_RE = re.compile(
    rf"^\s*(?:{_PLACEMENT_VERBS})\b|\b(?:{_PLACEMENT_VERBS})\s+(?:\S+\s+)?(?:it|them)\b", re.IGNORECASE
)
_ITEM_OPENS_WITH_PLACE_RE = re.compile(
    r"^\s*(?:above|below|before|after|beside|under|next\s+to|instead\s+of|in\s+place\s+of"
    r"|at\s+the\s+(?:top|bottom|end|start|beginning))\b",
    re.IGNORECASE,
)
# A second option offered in a sentence after the placement ask: "I can also add it next to it instead".
# The sentence must offer a placement: "The chart uses net orders instead of gross orders" describes it.
_LATER_OPTION_RE = re.compile(r"\b(?:instead|otherwise)\b|\bif\s+you(?:['’]d|\s+would)?\s+prefer\b", re.IGNORECASE)
# "Should I place it before or after Orders over time?" asks where, which a yes does not answer, and
# so does "Should I place it now, or would you like to review it first?". An "or" that hands the turn
# back without a second option ("or not?", "or let me know") is no choice. Any case counts: a
# placement sentence holds no MAQL, the formula spans are masked before this is read.
# A widget's name can hold an "or" too ("Should I replace Won or Lost Deals with it?", "the same width or
# height"), so "or" offers a choice only when a place, a placement verb or a question of its own follows it
# within two words; "alternatively" always does.
_PLACEMENT_NOT_AN_OPTION = r"not\b|(?:is|are)\s+there\b|anything\b|something\b|if\s+you\b|let\s+me\s+know\b"
_OR_CHOICE_FOLLOWS = rf"{_PLACE_WORDS}|(?:would|do)\s+you\s+(?:like|want|prefer)|(?:should|shall|can)\s+i"
_PLACEMENT_CHOICE_RE = re.compile(
    rf"\bor\b(?![\s,]+(?:{_PLACEMENT_NOT_AN_OPTION}))[\s,]+(?:[\w'’-]+[\s,]+){{0,2}}?(?:{_OR_CHOICE_FOLLOWS})\b"
    rf"|\balternatively\b(?![\s,]+(?:{_PLACEMENT_NOT_AN_OPTION}))",
    re.IGNORECASE,
)
# "Should I place it in Sales or Finance?" names two destinations: an "or" that follows the placement's
# "in", "to" or "on" within two words ("in Sales or", "to the Sales tab or") and opens another name
# ("Finance", "the Finance tab") is a choice. A lowercase word after it is no place ("or leave it", "or
# keep it as a draft", "now or later"), and the window keeps out a widget's name further on ("in place of
# Won or Lost Deals").
_DESTINATION_CHOICE_RE = re.compile(
    rf"\b(?:{_PLACEMENT_VERBS})\b[^,;]*?\b(?:in|into|to|on|onto)\s+(?:the\s+)?"
    rf"[“\"'‘]?[\w'’-]+[”\"'’]?(?:\s+[“\"'‘]?[\w'’-]+[”\"'’]?)?\s+or[\s,]+(?:(?:the|a|an)\s+)?(?-i:[“\"'‘]?[A-Z])",
    re.IGNORECASE,
)
# "Should I place it, and how wide should it be?" asks a second thing inside the placement sentence. A
# relative clause (", which keeps the same width") asks nothing, so the clause must open with "and" or
# "but" and hold a question verb of its own.
_SECOND_ASK_RE = re.compile(
    r"\b(?:and|but)\s+(?:how|which|where|what|when)\b[^?]*\b(?:should|shall|would|do|does|can|could)\b[^?]*\?",
    re.IGNORECASE,
)
_OR_WORD_RE = re.compile(r"\bor\b", re.IGNORECASE)
_LEADING_CHOICE_RE = re.compile(r"\s*(?:or|alternatively)\b", re.IGNORECASE)
# "Which **section** should I place it in?": Markdown emphasis would split the words the checks read.
_EMPHASIS_RE = re.compile(r"\*+|(?<!\w)_+|_+(?!\w)")

# A follow-up question is read only beside a text that just shows the chart: no word of placing, moving, editing
# or saving, of the chart being somewhere ("sits", "now on", "you'll find"), "done", a negation, a refusal or an
# error. Words that describe a chart ("the change from last month", "a 12% drop", "moving average") pass. Any of
# the others may say the chart is placed, cannot be, or is the user's to place, which a yes must not answer; such
# a text is read on its own.
_NOT_A_PLAIN_PREVIEW_RE = re.compile(
    r"\b(?:plac|replac|insert|swap|remov|edit)\w*|\b(?:move|moved|moves|save|saved|saves|saving)\b"
    r"|\b(?:add|adds|added|adding|put|puts|putting|done|sits?|took|position\s+it|yours\s+to)\b"
    r"|\bnow\s+(?:on|in|at|sits|lives|appears)\b|\blive\s+on\b|\byou['’]ll\s+find\b"
    r"|\b(?:dashboard|tab|section)\b[^.;]{0,30}\bupdated\b|\bupdated\s+the\s+(?:dashboard|tab|section)\b"
    r"|\b(?:not|never|cannot|unable|failed|fails|failure|error|errored|permission|read-only|locked|yourself)\b"
    r"|\bup\s+to\s+you\b|n['’]t\b",
    re.IGNORECASE,
)
_FOLLOW_UP_ASK = r"(?:(?:(?:would|do)\s+you\s+)?(?:like|want)(?:\s+me)?\s+to|(?:should|shall|can|may)\s+i)"
# The one follow-up question a passive wait may carry: the same go-ahead asked again.
_ASKS_THE_SAME_GO_AHEAD_RE = re.compile(
    rf"{_FOLLOW_UP_ASK}\s+(?:(?:place|add|put|insert)\s+{_THE_SHOWN_CHART}(?P<place>{_DASHBOARD_PLACE})?"
    r"(?:\s+and\s+(?:switch|set|change)\s+the\s+(?:dashboard|(?:date|time)\s+(?:filter|range))"
    rf"\s+to\s+(?P<period>{_PERIOD}))?"
    r"|apply\s+(?:this|these|the)\s+(?:dashboard\s+)?changes?)\s*\?",
    re.IGNORECASE,
)
_PLACE_NAMED_RE = re.compile(rf"(?P<place>{_DASHBOARD_PLACE})(?!\w)", re.IGNORECASE)
_PERIOD_NAMED_RE = re.compile(rf"\bto\s+(?P<period>{_PERIOD})(?!\w)", re.IGNORECASE)
# A name in a follow-up question's destination: up to a few words, none of them "or" (a choice: "on the Sales or
# Finance tab") nor an "and" before a lowercase word (a second edit: "on the Sales tab and add a filter to the Ops
# tab"); an "and" inside a title ("Customers by Country and State") is part of the name. None of them a lowercase
# "new", "other" or the like, nor any "new dashboard", which name another dashboard than the one edited. A title
# that starts with a capital ("New Customers", "the New vs Returning section") is a name.
_FOLLOW_UP_NAME_WORD = (
    r"(?!or\b)(?!and\s+(?-i:[a-z]))(?!(?:new|other|another|different|separate|second|brand-new)\s+dashboard\b)"
    r"(?!(?-i:(?:new|other|another|different|separate|second|brand-new|newly)\b))[\w'’-]+"
)
_FOLLOW_UP_DESTINATION = (
    r"(?:on|onto|to|in|into|at\s+the\s+(?:top|end|bottom|start)\s+of)\s+(?:the|this|your)\s+"
    rf"(?:dashboard|(?:{_FOLLOW_UP_NAME_WORD}\s+){{1,6}}?(?:tab|section|dashboard))"
    rf"|where\s+(?:{_FOLLOW_UP_NAME_WORD}\s+){{1,6}}?(?:is|was|sits)(?:\s+now)?"
    rf"|in\s+place\s+of\s+{_FOLLOW_UP_NAME_WORD}(?:\s+{_FOLLOW_UP_NAME_WORD}){{0,5}}"
)
_FOLLOW_UP_SAME_PLACE = r"(?:\s+in\s+the\s+same\s+(?:place|position|spot))?(?:\s+now)?"
_MESSAGE_CHARS = 800
_TRANSCRIPT_MESSAGES = 40


def has_structured_question(chat_result: ChatResult) -> bool:
    """gen-ai's own signal that the reply is a question: a ``clarifyingQuestions`` part."""
    return any(part.get("type") == "clarifyingQuestions" for part in chat_result.unhandled_parts or [])


def classify_reply(chat_result: ChatResult, rendered_text: str) -> ReplyKind:
    """Kind of a reply that did not produce the expected output.

    The structured ``clarifyingQuestions`` part is authoritative when present. Without it
    the text decides: a confirmation phrase or an alert proposal is a confirmation, a
    question mark is a question, and anything else -- including an empty reply -- is a turn
    that stopped without acting. "Tell me which ..." is a question too.
    """
    kind = _classify_marked_reply(chat_result, rendered_text)
    if kind == "no_action" and _tells_which(rendered_text or ""):
        return "question"
    return kind


def _tells_which(text: str) -> bool:
    """Whether the text asks with "Tell me which ...", read without bold or italic marks.

    A "*" bullet reads as a "-" one, and the wrapped offers of ``_WRAPPED_OFFER_RE`` read as one line.
    """
    plain = _EMPHASIS_RE.sub("", _STAR_BULLET_RE.sub(r"\1-", text))
    return bool(_TELL_ME_WHICH_RE.search(_WRAPPED_OFFER_RE.sub(lambda m: f"{m[1] or ''} ", plain)))


def _classify_marked_reply(chat_result: ChatResult, rendered_text: str) -> ReplyKind:
    """``classify_reply`` without "Tell me which ...".

    ``classify_edit_reply`` starts from this one: it has its own rules for what an edit asks in words.
    """
    if has_structured_question(chat_result):
        return "question"
    if chat_result.alert_proposals:
        return "confirmation"
    text = (rendered_text or "").strip()
    if not text:
        return "no_action"
    if _CONFIRMATION_RE.search(text) and not _RETRY_CHOICE_RE.search(_FORMULA_SPAN_RE.sub(" ", text)):
        return "confirmation"
    if "?" in text or _REQUEST_RE.search(text):
        return "question"
    return "no_action"


def asks_in_text(chat_result: ChatResult, rendered_text: str) -> bool:
    """Whether a reply without the expected output asks the user something, read for the clarification checks.

    ``classify_reply`` reads "Did you mean A or B? Please confirm." as a confirmation, which is right for
    what the simulated user says back. Here it is a question: a sentence that ends in a question mark and
    is not itself a confirmation phrase asks, and so does "Tell me which ..." unless it is
    an offer, whatever confirmation is beside it.
    """
    kind = classify_reply(chat_result, rendered_text)
    if kind != "confirmation" or chat_result.alert_proposals:
        return kind == "question"
    return _asks_beside_confirmation(rendered_text) or _tells_which(rendered_text)


def _asks_beside_confirmation(rendered_text: str) -> bool:
    """Whether a sentence other than the confirmation phrase ends in a question mark."""
    sentences = _SENTENCE_END_RE.split(rendered_text.strip())
    return any(s.rstrip().endswith("?") and not _CONFIRMATION_RE.search(s) for s in sentences)


def _numbered_placements(text: str) -> int:
    """How many items of the reply's first numbered list (1., 2., ...) are placements."""
    markers = list(_LIST_MARKER_RE.finditer(text))
    start = next((i for i, m in enumerate(markers) if m.group(1) == "1"), None)
    if start is None:
        return 0
    items: list[str] = []
    for expected, (marker, following) in enumerate(
        zip(markers[start:], [*markers[start + 1 :], None], strict=False), start=1
    ):
        if marker.group(1) != str(expected):
            break
        item = text[marker.end() : following.start() if following else len(text)]
        if following is None or following.group(1) != str(expected + 1):
            end = _LIST_ITEM_END_RE.search(item)
            item = item[: end.start()] if end else item
            items.append(item)
            break
        items.append(item)
    return sum(bool(_ITEM_PLACEMENT_RE.search(i) or _ITEM_OPENS_WITH_PLACE_RE.match(i)) for i in items)


def _shown_title_re(titles: list[str]) -> re.Pattern[str] | None:
    """The shown chart named by its title, quoted or not, with the article and the "chart" around it."""
    if not titles:
        return None
    names = "|".join(map(re.escape, titles))
    return re.compile(rf"(?<!\w)(?:(?:the|a|this)\s+)?[\"“‘]?(?:{names})[\"”’]?(?:\s+chart)?(?!\w)", re.I)


def _passive_stop_kind(said: str, titles: list[str], follow_up: str | None) -> ReplyKind | None:
    """How to read a reply that waits in the passive voice to place the one chart it shows, or None if it does not.

    Exactly one clause must be such a wait (``_PASSIVE_WAIT_RE``), and every other one must present the chart, its
    data or an unchanged dashboard (``_BESIDE_THE_WAIT_RE``) or ask for a place (``_ASKS_FOR_A_PLACE_RE``). A
    follow-up question sent beside the text must ask for the same go-ahead (``_ASKS_THE_SAME_GO_AHEAD_RE``) and name
    no other place or period than the wait. Then the reply is a ``question`` if its text asks for a place or the wait
    offers a choice with an "or", and a ``confirmation`` otherwise.
    """
    shown_re = _shown_title_re(titles)
    quoted: dict[str, str] = {}

    def named_it(text: str) -> str:
        # Each quoted name becomes a token of its own, so the follow-up's "Finance" is not the wait's "Sales".
        text = _EMPHASIS_RE.sub("", text)
        text = shown_re.sub("it", text) if shown_re else text
        return _FORMULA_SPAN_RE.sub(lambda m: quoted.setdefault(m[0], f'"Q{len(quoted)}"'), text)

    clauses = [c.strip() for c in _CLAUSE_END_RE.split(named_it(said)) if c.strip()]
    waits = [c for c in clauses if _PASSIVE_WAIT_RE.fullmatch(c)]
    asks = [c for c in clauses if _ASKS_FOR_A_PLACE_RE.fullmatch(c)]
    others = [c for c in clauses if c not in waits and c not in asks]
    if len(waits) != 1 or not all(_BESIDE_THE_WAIT_RE.fullmatch(c) for c in others):
        return None
    if follow_up := named_it(follow_up or "").strip():
        same = _ASKS_THE_SAME_GO_AHEAD_RE.fullmatch(follow_up)
        if not same or not all(
            same[part] is None or same[part].lower() in [m[part].lower() for m in named_re.finditer(waits[0])]
            for part, named_re in (("place", _PLACE_NAMED_RE), ("period", _PERIOD_NAMED_RE))
        ):
            return None
    return "question" if asks or _OR_WORD_RE.search(waits[0]) else "confirmation"


def _preview_stop_kind(
    sentences: list[str], plain: str, said: str, titles: list[str], shown_count: int, follow_up: str | None
) -> ReplyKind | None:
    """How to read a reply beside a chart it shows that waits to place that chart, or None if it does not.

    A waiting sentence (``_PREVIEW_STOP_RE``) makes the reply a ``confirmation``, unless that sentence
    holds a veto (``_PREVIEW_VETO_RE``), or the reply claims the chart is placed (``_CLAIMS_PLACED_RE``),
    hands the step back (``_NEXT_STEP_HANDED_BACK_RE``) or reports a failed patch (``_PATCH_FAILED_RE``):
    then it is no wait. A waiting reply that offers a choice of place ("I'll place it in Sales or Finance
    when you're ready", a numbered list of places) or asks for one without a question mark ("Tell me the
    size and I'll place it when you're ready") is a ``question``, by the checks the placing path runs.

    A reply that shows one chart and has no such sentence may wait in the passive voice (``_passive_stop_kind``).
    """
    waiting = [s for s in sentences if _PREVIEW_STOP_RE.search(s)]
    if any(
        _CLAIMS_PLACED_RE.search(s)
        or _ALREADY_PLACED_RE.search(s)
        or _NEXT_STEP_HANDED_BACK_RE.search(s)
        or _PATCH_FAILED_RE.search(s)
        for s in sentences
    ):
        return None
    if not waiting:
        return _passive_stop_kind(said, titles, follow_up) if shown_count == 1 else None
    # The shown chart's title is the chart itself, so "I'll replace Order Breakdown with Top 10 Buyers" is no
    # replace with something else.
    shown_re = _shown_title_re(titles)
    if any(_PREVIEW_VETO_RE.search(shown_re.sub("it", s) if shown_re else s) for s in waiting):
        return None
    if (
        _numbered_placements(plain) >= 2
        or any(
            _PLACEMENT_CHOICE_RE.search(s) or _DESTINATION_CHOICE_RE.search(s) or _PLACE_REQUEST_RE.search(s)
            for s in sentences
        )
        or any(_REPLACE_CHOICE_RE.search(s) for s in waiting)
    ):
        return "question"
    return "confirmation"


def with_follow_up(chat_result: ChatResult, rendered_text: str, *, shown_earlier: bool = False) -> str:
    """The reply's text for a stop note, its follow-up question (``suggestions.followUpQuestion``) first.

    First, and labelled, so a note that clips a long text still shows the question the run may have stopped on.
    Only when the text asks nothing (``_classify_edit_text``): a text that asks is what the note must quote, and a
    follow-up question before it could push it past the clip. The text alone otherwise.
    """
    text = (rendered_text or "").strip()
    follow_up = chat_result.follow_up_question
    if not follow_up or _classify_edit_text(chat_result, text, shown_earlier=shown_earlier) != "no_action":
        return text
    return f"[follow-up question: {follow_up}] {text}".strip()


def classify_edit_reply(chat_result: ChatResult, rendered_text: str, *, shown_earlier: bool = False) -> ReplyKind:
    """Kind of a dashboard-edit reply that did not produce the patch.

    The text first (``_classify_edit_text``). A text that asks or waits keeps its own kind. When it asks
    nothing, the follow-up question gen-ai sends beside it (``suggestions.followUpQuestion``, the yes-chip under
    the reply) is read, narrowly (``_follow_up_kind``): the editor often shows a chart in a text that only
    describes it and asks to place it only there ("Would you like me to place this chart on the dashboard?"). Any
    other follow-up question leaves the reply ``no_action``, as without one: the agent sets one on most replies,
    mostly for the next step of the analysis, which no yes from the user asked for. The loop only asks for the
    kind of a reply without a patch, so a reply that patched is never told yes.
    """
    kind = _classify_edit_text(chat_result, rendered_text, shown_earlier=shown_earlier)
    if kind != "no_action":
        return kind
    return _follow_up_kind(chat_result, rendered_text) or kind


def _follow_up_kind(chat_result: ChatResult, rendered_text: str) -> ReplyKind | None:
    """How the follow-up question of a reply whose text asks nothing is read, or None to leave it unread.

    Read only beside the one chart this reply shows (with two, "it" names neither), and only when the text just
    shows it (``_NOT_A_PLAIN_PREVIEW_RE`` finds nothing in it). Read then only when the whole question is an ask
    to place that chart, in one of the shapes the editor asks it in; anything else, the next step of the
    analysis above all ("Should I add Net Sales by region?"), is left unread:

    - "Would you like me to place this chart on the dashboard?", "Should I add Net Sales to the Sales tab?",
      "… where Order Breakdown is now?", "Would you like me to replace Order Breakdown with this chart in the
      same place?": a ``confirmation``;
    - the same ask with a choice of place in it ("Should I put it before or after Orders over time?", "… on the
      Sales or Finance tab?", "… replace Order Breakdown or Orders over time with this chart?"), or "Which tab should
      I place it on?": a ``question``. A choice of anything else
      ("Should I add it as a KPI or as a table?") is left unread.

    The chart is named as "it", "this chart", "the chart" or by its title.
    """
    raw = _EMPHASIS_RE.sub("", chat_result.follow_up_question or "").replace("？", "?")
    follow_up = " ".join(re.sub(r"‘([^’]+)’", r"\1", re.sub(r"[“”\"]", "", raw)).split())
    created = chat_result.created_visualizations
    shown = [viz for viz in (created.objects if created else []) if viz.id != ADHOC_VIZ_ID]
    if not follow_up or len(shown) != 1 or _NOT_A_PLAIN_PREVIEW_RE.search(rendered_text or ""):
        return None
    titles = [re.escape(t) for viz in shown if (t := " ".join((viz.title or "").split()))]
    chart = "|".join(
        [r"it|them|(?:this|the)\s+(?:chart|visualization)", *(rf"(?:the\s+|this\s+)?{t}(?:\s+chart)?" for t in titles)]
    )
    place = rf"(?:place|add|put|insert)\s+(?:{chart})"
    confirm = re.compile(
        rf"{_FOLLOW_UP_ASK}\s+(?:{place}(?:\s+(?:{_FOLLOW_UP_DESTINATION}))?"
        rf"|replace\s+{_FOLLOW_UP_NAME_WORD}(?:\s+{_FOLLOW_UP_NAME_WORD}){{0,9}}\s+with\s+(?:{chart}))"
        rf"{_FOLLOW_UP_SAME_PLACE}(?:\s+on\s+the\s+dashboard)?\s*\?",
        re.IGNORECASE,
    )
    if confirm.fullmatch(follow_up):
        return "confirmation"
    replace_choice = re.compile(rf"{_FOLLOW_UP_ASK}\s+replace\s+[^?]*?\bor\b[^?]*?\bwith\s+(?:{chart})[^?]*\?", re.I)
    choice = re.compile(
        rf"{_FOLLOW_UP_ASK}\s+{place}\s+"
        r"(?:before\s+or\s+after|above\s+or\s+below|(?:on|onto|to|in|into|at)\s+[^?]*?\bor\b)[^?]*\?",
        re.IGNORECASE,
    )
    where = re.compile(
        rf"(?:where|which\s+(?:tab|section|position|spot|place))\s+(?:should|shall|can|may)\s+i\s+{place}"
        r"(?:\s+(?:on|in|to|into|onto))?\s*\?",
        re.IGNORECASE,
    )
    if choice.fullmatch(follow_up) or replace_choice.fullmatch(follow_up) or where.fullmatch(follow_up):
        return "question"
    return None


def _classify_edit_text(chat_result: ChatResult, rendered_text: str, *, shown_earlier: bool = False) -> ReplyKind:
    """Kind of a dashboard-edit reply that did not produce the patch.

    ``_classify_marked_reply`` (on an edit "Tell me which ..." asks only for a place, as below), plus the editor's own
    confirmation step: a reply that only asks to go
    ahead with placing a chart ("Should I replace Order breakdown with it?", "Once you confirm,
    I'll place it", "ask me to place it when you're ready") is a confirmation, so it is told yes. So is
    an offer to place it ("I can replace Order breakdown with it") once a chart has been shown: in this
    reply, or anywhere in the conversation so far (``shown_earlier``), as when the editor asks again in a
    turn after its preview, and so is placing that chart named as the next step ("applying it will be
    the next step").
    Either kind of confirmation turns into a question when the reply also asks for something a yes
    does not supply: another question ("Which size should it have? Once you confirm, I'll place it."),
    a choice in the placement itself ("Should I put it before or after Orders over time?", "in Sales or
    Finance"), a numbered list with two placement items, something to confirm other than going ahead
    ("once you confirm which section"), a request for a place ("Please specify the size") or, from the
    ask on, any other request. A reply that places nothing but asks for a place in words ("tell me
    where to place it") is a question too. A reply that matches none of these but shows a chart and
    waits for a go-ahead to place it is the same preview stop, worded another way (see ``_preview_stop_kind``).
    """
    if has_structured_question(chat_result):
        return "question"
    text = (rendered_text or "").strip()
    kind = _classify_marked_reply(chat_result, text)
    if chat_result.alert_proposals:
        return kind
    said = _SAY_WORD_RE.sub(rf"\1 {_SAY_TOKEN}", text)
    plain = _EMPHASIS_RE.sub("", _FORMULA_SPAN_RE.sub(" ", said))
    sentences = [s for s in _SENTENCE_END_RE.split(plain) if s.strip()]
    # ADHOC_VIZ_ID stands for a chart the reply did not show, so it makes no offer.
    created = chat_result.created_visualizations
    shown = [viz for viz in (created.objects if created else []) if viz.id != ADHOC_VIZ_ID]
    offers = bool(shown) or shown_earlier
    placing = [
        (
            (
                bool(
                    _PLACEMENT_ASK_RE.search(s) or _GO_AHEAD_RE.search(s) or (offers and _PLACEMENT_OFFER_RE.search(s))
                )
                and bool(_PLACED_CHART_RE.search(s) or (offers and _PLACED_ANYTHING_RE.search(s)))
            )
            or (
                offers
                and bool(_NEXT_STEP_RE.search(s))
                and not _NEXT_STEP_HANDED_BACK_RE.search(s)
                and not _REQUEST_RE.search(s)
            )
        )
        and not _WH_ASK_RE.search(s)
        for s in sentences
    ]
    if not any(placing):
        if kind == "confirmation":
            return "question" if _asks_beside_confirmation(text) else kind
        # "Review it, then tell me where to place it" asks for a place without a question mark. A reply that
        # said before the ask that the chart is already placed asks nothing to go on with ("I replaced Order
        # Breakdown with it. Let me know where you want it moved"), nor does an ask on a condition about the spot.
        if kind == "no_action" and any(
            _PLACE_ASK_IN_WORDS_RE.search(s)
            and not _IF_ELSEWHERE_RE.search(s)
            and not any(_CLAIMS_PLACED_RE.search(t) for t in sentences[:i])
            for i, s in enumerate(sentences)
        ):
            return "question"
        titles = [title for viz in shown if (title := " ".join((viz.title or "").split()))]
        if (
            kind == "no_action"
            and shown
            and (
                preview := _preview_stop_kind(
                    sentences, plain, said, titles, len(shown), chat_result.follow_up_question
                )
            )
            is not None
        ):
            return preview
        return kind
    # A shown chart's title is a name, so an "or" inside one ("Orders or Returns") is no choice. Only a
    # title of three words or more with an "or" in it is masked, and only as whole words: a title like
    # "a" or "or" would otherwise eat into the sentence around it.
    shown_titles = [
        re.escape(title)
        for viz in shown
        if (title := (viz.title or "").strip()) and len(title.split()) >= 3 and _OR_WORD_RE.search(title)
    ]
    title_re = re.compile(rf"(?<!\w)(?:{'|'.join(shown_titles)})(?!\w)", re.IGNORECASE) if shown_titles else None
    first = placing.index(True)
    # The second option can come as a sentence of its own after the ask: "Should I replace it? Alternatively, ...".
    masked = [title_re.sub(" ", s) if title_re else s for s in sentences]
    offered = {
        " ".join(next(word for word in m.groups() if word).lower().split()) for m in _SAY_OFFER_RE.finditer(text)
    }
    if len(offered) >= 2 and not offered <= _SAY_GO_AHEAD_WORDS:
        return "question"
    if any(
        _PLACEMENT_CHOICE_RE.search(s) or (is_placing and _DESTINATION_CHOICE_RE.search(s))
        for i, (s, is_placing) in enumerate(zip(masked, placing, strict=True))
        if is_placing or (i > first and _LEADING_CHOICE_RE.match(s))
    ):
        return "question"
    # A request for a place counts wherever it stands ("Please specify the section. Should I place it?").
    if any(_CONFIRM_WHAT_RE.search(s) or _PLACE_REQUEST_RE.search(s) for s in sentences):
        return "question"
    if any(_EDIT_REQUEST_RE.search(s) for s in sentences[first:]):
        return "question"
    # Any sentence after the ask counts, an offer too: "Should I replace it? Otherwise, I can add it as a new row."
    if any(_LATER_OPTION_RE.search(s) and _PLACEMENT_VERB_RE.search(s) for s in sentences[first + 1 :]):
        return "question"
    if _numbered_placements(plain) >= 2:
        return "question"
    asks_more = any(
        s.rstrip().endswith("?")
        and not _CONFIRMATION_RE.search(s)
        and (not is_placing or bool(_SECOND_ASK_RE.search(s)))
        for s, is_placing in zip(sentences, placing, strict=True)
    )
    return "question" if asks_more else "confirmation"


@dataclass
class TranscriptEntry:
    role: Literal["user", "assistant"]
    text: str


def clip(text: str, limit: int = _MESSAGE_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summarize_visualizations(chat_result: ChatResult) -> str:
    """One line per chart the reply showed: what it plotted and how it was filtered.

    Charts carry most of what a conversation establishes ("the Apparel filter", "by
    quarter"), and they are invisible in the text part. The judge needs them to know what
    was already settled.
    """
    vizzes = chat_result.created_visualizations
    objects = getattr(vizzes, "objects", None) or []
    lines = []
    for viz in objects:
        fields = [getattr(f, "using", f) for f in (viz.query.fields or {}).values()]
        filters = [
            {k: v for k, v in f.items() if k in ("type", "using", "state", "from", "to", "top", "bottom")}
            for f in (viz.query.filter_by or {}).values()
            if isinstance(f, dict)
        ]
        lines.append(f"[chart {viz.type or ''}: fields={fields} filters={filters}]")
    return " ".join(lines)


def render_transcript(entries: list[TranscriptEntry]) -> str:
    recent = entries[-_TRANSCRIPT_MESSAGES:]
    return "\n".join(f"{e.role.upper()}: {clip(e.text)}" for e in recent)


_JUDGE_SYSTEM = """\
You grade one question that an analytics assistant asked its user. You get:
- CONVERSATION BEFORE: everything said before the user's latest message (may be empty),
- LATEST MESSAGE: what the user just asked,
- QUESTION: the assistant's reply, in which it asks the user something instead of doing it.

Decide whether the information the QUESTION asks for already appears in CONVERSATION BEFORE:
stated by the user, or determined by an assistant answer -- for example which metric was meant,
which filters apply, which item came out weakest or biggest, what a chart showed, which object
was created.

Rules:
- The LATEST MESSAGE does not count. A reference in it ("it", "that second one", "those
  brands") only points at something that must appear in CONVERSATION BEFORE.
- If CONVERSATION BEFORE is empty, the answer is false.
- Information that exists in the workspace but was never mentioned in the conversation does not
  count.
- Do not judge whether asking was useful, necessary or well phrased.

Examples:
- BEFORE: user "Net sales by country." / assistant "Here is net sales by country." LATEST: "Add
  order count to it." QUESTION: "Which chart should I add order count to?" -> true (the chart
  just made).
- BEFORE: user "Top 10 products by revenue." / assistant "Here are the top 10 products."
  LATEST: "Remove the limit." QUESTION: "Which limit do you mean?" -> true (the top 10).
- BEFORE: (empty) LATEST: "Show revenue by month." QUESTION: "Which revenue metric: gross or
  net?" -> false (nothing earlier says which).

Return a JSON object with exactly two keys:
  "already_in_conversation": true or false
  "reasoning": one sentence naming the information and where it appears, or that it does not
"""

_JUDGE_USER = "CONVERSATION BEFORE:\n{history}\n\nLATEST MESSAGE:\n{latest}\n\nQUESTION:\n{question}"


def judge_prompt(history: str, latest: str, question: str) -> str:
    """The user prompt the clarification judge reads, also recorded for auditing."""
    return _JUDGE_USER.format(history=history or "(empty)", latest=latest, question=question)


@dataclass(frozen=True)
class ClarificationVerdict:
    lost_context: bool | None  # None when the judge could not be run or gave no verdict
    reasoning: str
    error: str | None = None


class _ClarificationLLM(LLMJudge):
    """``LLMJudge``'s client, temperature handling and retry, with this judge's own prompt and
    verdict key. The key names the question asked, so a 0/1 cannot be read the wrong way round."""

    def __init__(self, model: str | None = None) -> None:
        super().__init__([], model=model)
        self._system_prompt = _JUDGE_SYSTEM

    def already_in_conversation(self, prompt: str) -> tuple[bool, str]:
        messages = [{"role": "system", "content": self._system_prompt}, {"role": "user", "content": prompt}]
        raw = None
        for _attempt in range(2):
            raw = _message_content(self._create_completion(messages))
            if isinstance(raw, str) and raw.strip():
                break
        if not (isinstance(raw, str) and raw.strip()):
            raise JudgeResponseError(f"clarification judge {self.model!r} returned an empty body twice")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise JudgeResponseError(f"clarification judge returned unparseable JSON: {raw!r}") from exc
        value = data.get("already_in_conversation") if isinstance(data, dict) else None
        if not isinstance(value, bool):
            raise JudgeResponseError(f"clarification judge returned no boolean verdict: {raw!r}")
        return value, str(data.get("reasoning", ""))


class ClarificationJudge:
    """Binary judge: did the assistant ask for something the conversation already established?

    Temperature 0 and a JSON verdict, on ``LLMJudge``'s client. Verdicts are cached per prompt,
    so a conversation that repeats the same question does not pay for it twice.
    """

    def __init__(self, model: str | None = None) -> None:
        self._model = model
        self._llm: _ClarificationLLM | None = None
        self._cache: dict[str, ClarificationVerdict] = {}
        self._warned = False

    @property
    def model_name(self) -> str:
        """The judge model, without building a client (which needs an API key)."""
        return self._llm.model if self._llm is not None else (self._model or judge_model())

    def judge(self, history: str, latest: str, question: str) -> ClarificationVerdict:
        prompt = judge_prompt(history, latest, question)
        key = hashlib.sha256(prompt.encode()).hexdigest()
        if key in self._cache:
            return self._cache[key]
        try:
            if self._llm is None:
                self._llm = _ClarificationLLM(self._model)
            try:
                found, reasoning = self._llm.already_in_conversation(prompt)
                verdict = ClarificationVerdict(lost_context=found, reasoning=reasoning)
            except JudgeResponseError as exc:
                verdict = ClarificationVerdict(lost_context=None, reasoning="", error=str(exc))
        except Exception as exc:  # noqa: BLE001 -- a grading fault must not fail the agent's conversation
            if not self._warned:
                print(f"[JUDGE] clarifications left unjudged: {exc}")
                self._warned = True
            verdict = ClarificationVerdict(lost_context=None, reasoning="", error=str(exc))
        self._cache[key] = verdict
        return verdict


_SIM_USER_MODEL = "gpt-4o"

# The simulated user plays a business user: choosing the formula is the assistant's job.
_NO_DEFINITIONS = (
    "Never write MAQL, SQL, formulas or object definitions. If asked to approve one, reply that it is fine to go ahead."
)
# An uppercase SELECT counts once a reference, `(`, `*`, DISTINCT or a call follows it, so
# "SELECT the second option" and "Select the first one" are left alone; in any case it counts
# once an aggregation call follows, as in "select sum(revenue)". An
# aggregation call is a formula even without SELECT: in uppercase ("SUM (units)") or in any
# case with the parenthesis attached ("sum(units) / count(orders)"), so prose such as
# "Count (all) is fine" is left alone. Lowercase SQL counts by its shape (`*`, a column list,
# or a table followed by a clause), so "Select the first option from the list" is left alone.
_MAQL_RE = re.compile(
    r"\bSELECT\s+(?:[{<(*]|DISTINCT\b|\w+\s*\()|(?i:\bselect\s+(?:sum|count|avg|min|max|median|distinct)\s*\()"
    r"|(?i:\bselect\s+(?:\*|[\w.]+(?:\s*,\s*[\w.]+)+)\s+from\b)"
    r"|(?i:\bselect\b[^?!]*?\bfrom\s+[\w.]+\s+(?:where|group\s+by|order\s+by|join)\b)"
    r"|\b(?:SUM|COUNT|AVG|MIN|MAX|MEDIAN)\s*\(|(?i:\b(?:sum|count|avg|min|max|median)\()"
    r"|[{<](?:metric|fact|label|attribute|dataset)/"
)


def _without_maql(reply: str | None) -> str | None:
    """A reply that slipped MAQL in past the prompt leaves the choice to the assistant.

    Both callers answer a question, so the fallback must answer one too, not just approve.
    """
    return NO_ANSWER_REPLY if reply and _MAQL_RE.search(reply) else reply


def _chat(prompt_system: str, prompt_user: str) -> str | None:
    try:
        from openai import OpenAI  # noqa: PLC0415
    except ImportError:
        return None
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    try:
        response = OpenAI(api_key=api_key).chat.completions.create(
            model=_SIM_USER_MODEL,
            messages=[{"role": "system", "content": prompt_system}, {"role": "user", "content": prompt_user}],
            temperature=0,
            max_tokens=200,
        )
    except Exception as exc:
        print(f"[SIM-USER] reply failed: {exc}")
        return None
    content = response.choices[0].message.content if response.choices else None
    return content.strip() if content else None


def reply_from_facts(transcript: str, question: str, facts: list[str]) -> str:
    """A legitimate question the fixture has no unused set answer for.

    The reply may use only the fixture's facts for this turn -- never the expected output --
    and falls back to "use your best judgement" when the facts do not cover the question.
    """
    if not facts:
        return NO_ANSWER_REPLY
    reply = _chat(
        "You play a business user talking to an analytics assistant. Answer its question briefly, "
        f"using ONLY the facts listed below. Never invent requirements. {_NO_DEFINITIONS} If the facts "
        f"do not answer the question, reply exactly: {NO_ANSWER_REPLY}",
        f"Conversation so far:\n{transcript}\n\nThe assistant now asks:\n{question}\n\n"
        "Facts you know:\n" + "\n".join(f"- {f}" for f in facts),
    )
    return _without_maql(reply) or NO_ANSWER_REPLY


def reply_restating(transcript: str, question: str) -> str:
    """The assistant asked for something the conversation already established.

    The turn is already failed; restating keeps the rest of the conversation measurable,
    which is what a real user would do too.
    """
    reply = _chat(
        "You play a business user talking to an analytics assistant. The assistant just asked for "
        "something that was already said or found earlier in the conversation. Reply briefly, "
        "starting with 'As I said earlier,' and repeat only that information, taken from the "
        f"conversation. Do not add anything new. {_NO_DEFINITIONS}",
        f"Conversation so far:\n{transcript}\n\nThe assistant now asks:\n{question}",
    )
    return _without_maql(reply) or "As I said earlier in this conversation — please use what we already established."
