# (C) 2026 GoodData Corporation
"""Find a measure's figures put under a label that names another measure.

A chart titled "Total Sales Over Time" may plot Gross Profit only. A summary that takes its words
from the title writes "**Sales momentum weakened:** Gross Profit fell from $2.6 M to $2.4 M", and
the reader takes a Gross Profit drop for a sales drop, although every value is right. A judge
misses this often (it reads the measure name right after the label and calls the figures named),
so the text is checked in code for the two forms summaries were seen to use:

- a heading (a markdown `#` line, or bold opening its line or table cell and ending its clause: with
  a colon or dash, with its cell, on a line of its own, or before a new sentence) that names a label,
  not the measure,
  with the measure in the first sentence after it, on the same line or, for a headline on a line of
  its own, the next one: "**Sales momentum weakened:** Gross Profit fell ...";
- a clause whose subject is a label, then a colon or a spaced dash, then the measure opening the
  next clause: "Revenue fell each month: Gross Profit declined ...".

Bold inside a sentence ("The quarter saw stable **sales** and Gross Profit fell") is no heading, and
a label after a word that makes it no subject ("Cost efficiency versus sales:", "The chart does not
plot sales:", "Profitability softened alongside sales:", "Profitabilität folgt dem Umsatz:", "Dem Umsatz
folgte die Marge:") does not count. After "followed", "folgt" or "folgte" it counts when a listed adverb opens
its clause ("Then followed sales weakness:") or, in German, a listed opener does: a time adverb, month or
time phrase ("Zuletzt", "Ende September folgte der Umsatzrückgang:", "Zwei Monate später"), "dem" / "den" /
"diesem", or a phrase starting with a listed preposition ("Im September folgte der Umsatzrückgang:").

Only those two forms are read. Text that names a label and never the measure ("Sales improved each
month, reaching $250.2 K") is not seen, and neither is a measure written in another language than
its name here ("Bruttogewinn" for "Gross Profit"): list each form the text may use as its own measure.

A label matches as a whole word ("sales" does not find "Salesperson"); one ending with `*` matches
at the start of a word ("Umsatz*" finds "Umsatzverlauf"). A label right after a capitalized word
other than an article or an opener ("Monthly", "Declining", a month name) starting the heading or
sentence, or right before a capitalized word, is part of a name ("Net Sales", "Sales
Over Time", "Sales KPI Dashboard") and does not count: a summary may name another measure or the
chart. That also skips a Title Case heading ("**Weakening Sales Momentum:**", "**Sales Momentum
Weakened:**", "**Rückläufiger Umsatzverlauf:**"), a miss kept over flagging "**Net Sales fell 2.1%:**
Gross Profit ..." or "The Sales Over Time chart shows: Gross Profit ...". A clause or heading holding
its own figure ("net sales slipped 2%: Gross Profit fell", "15.8 million") is about that figure and
does not count either, and neither does a clause with a figure or a semicolon between it and the
measure's ("Revenue: $15.8 M, costs: Gross Profit fell"), a miss kept for a mislabel written that way.
A grouped count reads as such a figure too ("Sales weakened across 1,200 stores: Gross Profit fell"),
a miss kept so "net sales reached 15,800,000: Gross Profit fell" passes.
"""

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from gooddata_eval.core.evaluators._text_utils import SCALE_ABBREVIATIONS, SCALE_NAMES, split_sentences

_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)[\s#]*$")
# A colon, or a dash with a space on each side: "July–September" and "$15.8 M—down 2.1%—" are no break.
_CLAUSE_BREAK = re.compile(r"[:：]|\s(?:[–—]|-{1,2})\s")
_WORD_BEFORE = re.compile(r"([^\W\d_][\w&-]*)\s+$")
_WORD_AFTER = re.compile(r"\w*\s+([^\W\d_])")
# A list marker opening the line a clause ending with a colon goes on: "- ", "* ", "1. ".
_LIST_MARKER = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
# "$15.8 M", "USD 15.8 m", "2.1%", "2,1 Prozent", "250,2 K", "15,8 Mio.", "15.8 bn", "15,800,000":
# a figure the clause states for its own label.
_FIGURE = re.compile(
    r"(?:[$€£¥]|\b(?i:usd|eur|gbp|chf|czk)\b)\s?\d"
    r"|(?<![^\W\d_])\d{1,3}(?:[.,]\d{3})+(?!\d|[.,]\d)"
    rf"|(?<![^\W\d_])\d[\d.,]*\s?(?:%|[$€£¥]|[KkMmBT]\b|(?i:{SCALE_ABBREVIATIONS})\b\.?"
    rf"|(?i:usd|eur|gbp|chf|czk|pct|percent|per cent|prozent|{SCALE_NAMES})\b)"
)
# Opening "The Sales trend" or "Der Umsatz", an article is no part of a name.
_ARTICLES = frozenset({"the", "a", "an", "der", "die", "das", "den", "dem", "des"})
# Capitalized only because they start the heading or sentence, before a lowercase label: "**Monthly sales
# weakened:**" is no name like "Net Sales" or "Annual Revenue".
_OPENERS = frozenset(
    {
        *("monthly", "quarterly", "weekly", "daily", "yearly", "annual", "overall", "recent", "continued"),
        *("declining", "falling", "rising", "growing", "slowing", "softening", "weakening", "improving"),
        *("weak", "weaker", "strong", "stronger", "steady", "stable", "flat", "lower", "higher", "soft"),
        *("softer", "slower", "sluggish", "sustained", "mixed", "solid", "modest", "sharp", "q1", "q2", "q3"),
        *("q4", "january", "february", "march", "april", "may", "june", "july", "august", "september"),
        *("october", "november", "december", "januar", "februar", "märz", "mai", "juni", "juli", "oktober"),
        "dezember",
    }
)
# One linking word that may stand between such a word and the label.
_LINKING = r"(?:\s+(?i:with|to|the|a|plot|plots|show|shows|include|includes|mit|zu|zum|zur|den|dem|der|die|das))?"
# Right before a label, or one linking word before it, a word that makes the label no subject: "Cost
# efficiency versus sales:", "The chart does not plot sales:", "Profitability relative to sales:", "Marge
# im Verhältnis zum Umsatz:", "Profitability softened alongside sales:". Further back it does not count:
# "**Lower than expected sales:**" and "No improvement in sales:" are mislabels. Only "vs." takes a dot:
# "margins did not. Sales weakened." is two sentences.
_NOT_SUBJECT = re.compile(
    r"\b(?i:versus|vs\.?|than|despite|unlike|against|compared|not|no|without|excluding|besides|rather|instead"
    r"|relative\s+to|gegenüber|trotz|als|nicht|kein\w*|ohne|statt|anstatt|verglichen|verhältnis|alongside)"
    rf"{_LINKING}\s*[\"“'‘]?$"
)
# A German label right after "dem", "den" or "diesem" in a clause with "folgt" / "folgte" is what is followed, no
# subject: "Im September folgte die Marge dem Umsatz:", "Dem Umsatz folgte die Marge:". Without that verb in its own
# sentence it may be the topic: "Druck auf den Umsatz:", "Druck auf den Umsatz. Danach folgte eine Erholung" name sales.
# After a preposition the label is in a phrase of the noun right before it: "Im September folgte Druck auf den Umsatz:"
# and "Druck auf den Umsatz folgte im Oktober:" name sales. A preposition after the verb's adverbs, time words or
# other phrases, or opening the clause, belongs to the verb: "Die Marge folgte im September auf den Umsatz:", "Die Marge
# folgte nach wie vor dem Umsatz:", "Auf den Umsatz folgte die Marge:".
_DATIVE = re.compile(r"(?:\b(?P<preposition>[^\W\d_]+)\s+)?\b(?i:dem|den|diesem|diesen)\s*[\"“'‘]?$")
_FOLGT = re.compile(r"\b(?i:folgte?)\b")
# The same for "followed" and "folgt" / "folgte" when a subject comes before the verb: "Profitability
# followed the sales decline:", "Profitabilität folgt dem Umsatz:", "Die Marge folgt der Umsatzentwicklung:".
_FOLLOWS = re.compile(rf"\b(?i:followed|(?P<german>folgte?)){_LINKING}\s*[\"“'‘]?$")
# An adverb that opens the clause puts the verb before its subject, so the label after it is the subject:
# "Then followed sales weakness:", "Danach folgte Umsatzschwäche:". An adverb not listed here reads as a
# subject, and its label does not count.
_ADVERBS = (
    r"then|next|afterwards|thereafter|subsequently|later|soon|there|finally|dann|danach|anschließend|darauf"
    r"|daraufhin|später|schließlich|nun|daraus|hieraus|somit|damit|es"
)
_VERB_FIRST = re.compile(rf"(?i:{_ADVERBS})")
_NOMINATIVE_ARTICLE = re.compile(r"\b(?i:der|die|das)\s*[\"“'‘]?$")
# German puts the verb second after any part but the subject; the parts read as one here: a listed time adverb, month
# or time phrase, "dem", "den" or "diesem", alone or opening a phrase, or a phrase starting with a listed preposition or
# "bereits" / "erst" / "schon" / "noch": "Zuletzt folgte Umsatzschwäche:", "Ende September folgte Umsatzschwäche:",
# "Letzten Monat folgte Umsatzschwäche:", "Dem folgte Umsatzschwäche:", "Im September folgte Umsatzschwäche:", "Dem
# Höchststand folgte Umsatzschwäche:". English keeps its subject there: "In Q3 margins followed sales:".
_GERMAN_TIME_ADVERBS = (
    r"zuletzt|zunächst|anfangs|seitdem|seither|kürzlich|inzwischen|mittlerweile|gestern|heute|zuvor|vorher|damals"
    r"|kurz\s+(?:darauf|danach)"
)
_GERMAN_MONTHS = r"januar|februar|märz|april|mai|juni|juli|august|september|oktober|november|dezember"
_GERMAN_TIME_NOUNS = (
    r"woche|monat|quartal|halbjahr|jahr|sommer|winter|frühling|frühjahr|herbst|monatsende|quartalsende|jahresende"
)
_GERMAN_PREPOSITIONS = (
    r"ende|anfang|mitte|im|am|um|in|an|nach|vor|ab|seit|bis|zum|zur|bei|auf|mit|während|für|aus|unter|über|gegen"
    r"|durch|wegen|trotz|innerhalb|zwischen|binnen|dank"
)
# Prepositions before "dem" / "den" / "diesem", and the noun a preposition after it may belong to: a capitalized word
# that is no month, time noun, "Ende" / "Anfang" / "Mitte", quarter or listed adverb, an article before it or not ("der
# Druck für den Umsatz"). "Im September folgte die Marge auf den Umsatz" reads the same way, as on master.
_DATIVE_PREPOSITION = re.compile(rf"(?i:{_GERMAN_PREPOSITIONS}|von|zu|hinter|neben)")
_TIME_WORD = (
    rf"(?:{_GERMAN_MONTHS}|jan|feb|mär|apr|jun|jul|aug|sept?|okt|nov|dez)\b"
    rf"|[\wäöüß]*(?:{_GERMAN_TIME_NOUNS}|tag|kalenderwoche)(?:es|s|en|n|e)?\b|kw\b"
)
_NOT_A_NOUN = (
    rf"(?:{_TIME_WORD}|(?:ende|anfang|mitte|q[1-4]|{_ADVERBS}|{_GERMAN_TIME_ADVERBS}|unmittelbar|direkt|gleich|sofort"
    rf"|kurz|dicht|knapp|erst|nur|auch|wieder|erneut)\b)"
)
_ARTICLE = r"(?:der|die|das|den|dem|des|ein|eine|einer|einem|einen)\s+"
_NOUN = rf"(?!(?i:{_NOT_A_NOUN}))[A-ZÄÖÜ][\w-]*"
_NOUN_BEFORE = re.compile(rf"(?:(?i:{_ARTICLE}))?{_NOUN}")
_TIME_START = re.compile(rf"[\W_]*(?i:{_TIME_WORD})")
_VERB_SECOND = re.compile(
    rf"(?i:{_ADVERBS}|{_GERMAN_TIME_ADVERBS}|dem|den|diesem|(?:{_GERMAN_MONTHS})(?:\s+\d{{4}})?"
    rf"|(?:letzte[nms]?|vorletzte[nms]?|vorige[nms]?|vergangene[nms]?|diese[nms]?)\s+(?:{_GERMAN_TIME_NOUNS})\b"
    rf"|(?:\w+\s+)?(?:tage?n?|wochen?|monate?n?|quartale?n?|jahre?n?)\s+(?:später|danach|darauf)"
    rf"|(?:bereits|erst|schon|noch)\s.*|(?:{_GERMAN_PREPOSITIONS}|dem|den|diesem)\s.*)"
)
# Where the clause before such a verb starts: after its last clause mark or table cell bar (a list marker and
# bold are stripped). Nothing left means the subject stands before an aside: "Profitability, too, followed",
# "Profitability – in Q3 – followed", unless an opener stands before the comma: "Then, followed".
_CLAUSE_START = re.compile(r".*(?:[,;:：–—(|]|\s-{1,2}\s)", re.DOTALL)
# The same but past commas: where the run of comma-separated parts before such a verb starts.
_ASIDES_START = re.compile(r".*(?:[;:：–—(|]|\s-{1,2}\s)", re.DOTALL)
# Where the part holding a label ends: its next comma, clause mark, bracket or table cell bar.
_CLAUSE_END = re.compile(r"[,;:：–—()|]|\s-{1,2}\s")
# Asides that commas set off after an opener without being a subject: "Then, as usual, followed sales weakness:".
# Any other part there reads as a subject: "Then, margins, too, followed sales:".
_ASIDE = re.compile(
    r"(?i:too|also|again|once\s+more|in\s+turn|predictably|as\s+usual|as\s+expected|as\s+before|auch|ebenfalls"
    r"|erneut|wieder|wie\s+erwartet|wie\s+üblich|wie\s+gewohnt)"
)
# The same asides set off by dashes right before the verb: "Then – as expected – followed sales weakness:" reads as
# "Then followed", "Profitability – as usual – followed sales:" as "Profitability followed".
_DASH = r"(?:\s*[–—]\s*|\s-{1,2}\s)"
_DASHED_ASIDE_END = re.compile(rf"{_DASH}(?:{_ASIDE.pattern}{_DASH})+$")
# The same asides right after a label, set off by dashes or brackets: "Dem Umsatz (wie erwartet) folgte die Marge".
# The same asides anywhere before a label: "Die Marge folgte – wie erwartet – auf den Umsatz".
_ASIDE_BEFORE = re.compile(rf"{_DASH}(?:{_ASIDE.pattern}){_DASH}|\s*\(\s*(?:{_ASIDE.pattern})\s*\)")
_ASIDE_AFTER = re.compile(rf"^(?:{_DASH}(?:{_ASIDE.pattern}){_DASH}|\s*\(\s*(?:{_ASIDE.pattern})\s*\))")
# A label a text quotes as a name, after "says", "mentions", "refers to" or "titled", then punctuation or
# a joining word: "The title says “sales” –", "The title says sales, but". Followed by its own verb, quoted
# or not, it is the subject: "The title says sales weakened:", "said “sales” weakened:", "said sales,
# despite demand, fell:", "refers to sales, which fell:".
_QUOTING = re.compile(
    r"\b(?i:says|said|reads|mentions|mentioned|refers\s+to|referred\s+to|references|referenced|cites|cited|called"
    r"|named|titled|labell?ed)\s*[\"“'‘]?$"
)
_JOINING = r"(?i:and|or|so|but|yet|while|whereas|although|though|und|oder|aber|doch|während|obwohl)\b"
_QUOTED = re.compile(rf"[\"”'’](?=\s*(?:[,;:.)–—-]|$|{_JOINING}))|\s*,\s*{_JOINING}")
# What may stand before bold that opens its line or table cell: indent, a quote, a list marker.
_LINE_OPENING = re.compile(r"\s*(?:>\s*)*(?:(?:[-*+•]|\d+[.)])\s+)?")
# The row under a table's header row: "|---|:---:|".
_TABLE_DELIMITER = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*")
# How far after a heading the measure may start ("**Sales:** The Gross Profit ..."), how long the
# label's clause may run before its colon or dash ("Revenue fell each month:"), and how far after that
# break the measure may start ("Der im Zeitverlauf gezeigte Gross Profit"). They must still flag
# every captured mislabel and pass every clean captured summary in the tests' fixture.
_AFTER_HEADING = 25
_LABEL_CLAUSE = 60
_AFTER_BREAK = 30


def _label_pattern(label: str) -> re.Pattern[str]:
    stem, end = (label[:-1], "") if label.endswith("*") else (label, r"(?!\w)")
    spaced = r"[\s-]+".join(re.escape(word) for word in re.split(r"[\s-]+", stem))
    return re.compile(rf"(?<![\w-]){spaced}{end}", re.IGNORECASE)


def _measure_pattern(measure: str) -> re.Pattern[str]:
    # German writes the name into compounds: "Gross-Profit-Trend", "September-Gross-Profit".
    spaced = r"[\s-]+".join(re.escape(word) for word in re.split(r"[\s-]+", measure))
    return re.compile(rf"(?<!\w){spaced}(?!\w)", re.IGNORECASE)


# Tokens whose dot ends no sentence, though a capital may follow: German abbreviations ("z. B. dem Umsatz", "ggü.
# Vorjahr", "Q3 vs. Q2").
_NO_SENTENCE_END = frozenset({"z", "b", "z.b", "ca", "ggü", "inkl", "exkl", "zzgl", "abzgl", "bzw", "vgl", "vs"})
# A dot that ends no sentence only before some words: a German ordinal (after "am", "im", "zum" ...) before a month
# or time noun ("am 31. März", "am 3. Okt.", "im 3. Quartal"), a scale before a currency or unit ("in Mio. Euro"). "They peaked in week 12. Gross Profit fell." and
# "bei 2,4 Mio. Dem Umsatz fehlte Schwung" are two sentences each.
_ORDINAL_END = re.compile(
    r"\b(?i:am|im|zum|vom|bis|ab|seit|des|der|dem|den|beim|zur|ende|anfang|mitte)\s+0?(?:[1-9]|[12]\d|3[01])\.\s*$"
)
_SCALE_END = re.compile(r"\b(?i:mio|mrd|tsd)\.\s*$")
_CURRENCY_START = re.compile(
    r"[\W_]*(?i:euro|eur|usd|us-dollar|dollar|chf|franken|gbp|pfund|czk|kč|kronen?|jpy|yen|pln|zloty|sek|nok|dkk|huf"
    r"|forint|cny|yuan|stück|einheiten)\b"
)


def _abbreviations_of(measure: str) -> set[str]:
    """Words of the measure name that end with a dot ("Avg. Order Value"), so its name splits no sentence, and the
    abbreviations of ``_NO_SENTENCE_END``."""
    return {word[:-1].lower() for word in measure.split() if word.endswith(".")} | _NO_SENTENCE_END


def _sentences(text: str, abbreviations: Collection[str]) -> list[str]:
    """`text` cut into sentences as ``split_sentences`` cuts it, with a German ordinal before a month or time noun and a
    scale before a currency kept in their sentence."""
    pieces = split_sentences(text, abbreviations)
    joined = pieces[:1]
    for piece in pieces[1:]:
        if (_ORDINAL_END.search(joined[-1]) and _TIME_START.match(piece)) or (
            _SCALE_END.search(joined[-1]) and _CURRENCY_START.match(piece)
        ):
            joined[-1] += piece
        else:
            joined.append(piece)
    return joined


def _labels_in(text: str, patterns: Sequence[re.Pattern[str]]) -> list[re.Match[str]]:
    """Label matches in `text` that are not part of a name, one per position ("sales", "sales momentum")."""
    found: dict[int, re.Match[str]] = {}
    for pattern in patterns:
        for match in pattern.finditer(text):
            before = _WORD_BEFORE.search(text[: match.start()])
            if (
                before is not None
                and before.group(1)[0].isupper()
                and before.group(1).lower() not in _ARTICLES
                # "Monthly sales" opens a sentence; "Annual Revenue" stays a measure's name
                and not (
                    match.group(0)[0].islower()
                    and before.group(1).lower() in _OPENERS
                    and not re.search(r"[^\W_]", text[: before.start(1)])
                )
            ):
                continue
            after = _WORD_AFTER.match(text, match.end())
            if after is not None and after.group(1).isupper():
                continue
            found.setdefault(match.start(), match)
    return [found[start] for start in sorted(found)]


def _after_its_subject(before: str, abbreviations: Collection[str]) -> bool:
    """Whether "followed", "folgt" or "folgte" ends `before` with a subject ahead of it ("Profitability followed the").

    Only the verb's own sentence is read: "Margins stabilized. Then followed sales weakness" opens with "Then".
    """
    sentence = _sentences(before, abbreviations)[-1]
    verb = _FOLLOWS.search(sentence)
    if verb is None:
        return False
    before_verb = sentence[: verb.start()]
    if verb.group("german") and not _bare(before_verb) and _NOMINATIVE_ARTICLE.search(verb.group(0)):
        # a German question opens with its verb, and "der", "die" or "das" after it opens the subject: "Folgte der
        # Umsatzrückgang?"; after "dem" or "den" the label stays an object: "Folgte dem Umsatzrückgang ein Gewinnrückgang?"
        return False
    if aside := _DASHED_ASIDE_END.search(before_verb):
        before_verb = before_verb[: aside.start()] + " "
    opened = _CLAUSE_START.match(before_verb)
    clause = _bare(before_verb[opened.end() :] if opened else before_verb)
    if not clause:
        # the first part may be an opener when only listed asides follow it: "Then, followed sales weakness:",
        # "Then, as usual, followed sales weakness:", "Danach, folgte"; else a subject comes first
        asides = _ASIDES_START.match(before_verb)
        first, *rest = _bare((before_verb[asides.end() :] if asides else before_verb).rstrip(" ,")).split(",")
        clause = first.strip() if all(_ASIDE.fullmatch(part.strip()) for part in rest) else ""
    verb_first = _VERB_SECOND if verb.group("german") else _VERB_FIRST
    return not verb_first.fullmatch(clause)


def _clause_of(text: str, label: re.Match[str], abbreviations: Collection[str]) -> tuple[str, str]:
    """The clause holding `label`, before and after it, listed asides on either side skipped: "Profitabilität folgt,
    wie üblich, dem Umsatz", "Dem Umsatz – wie erwartet – folgte die Marge", but not "Die Marge folgte, Druck auf den
    Umsatz". Only the label's own sentence is read: not "Druck auf den Umsatz. Danach folgte eine Erholung" nor "Die
    Marge folgte. Druck auf den Umsatz".
    """
    before = _ASIDE_BEFORE.sub(" ", _sentences(text[: label.start()], abbreviations)[-1])
    sentence_end = label.end() + len(_sentences(text[label.end() :], abbreviations)[0])
    opened = _ASIDES_START.match(before)
    parts = before[opened.end() if opened else 0 :].split(",")
    first = len(parts) - 1
    while first > 1 and _ASIDE.fullmatch(_bare(parts[first - 1])):
        first -= 1
    if first < len(parts) - 1:
        # the part before the asides holds the verb
        first -= 1
    after = _ASIDE_AFTER.sub(" ", text[label.end() : sentence_end], count=1)
    closed = _CLAUSE_END.search(after)
    return ",".join(parts[first:]), after[: closed.start() if closed else len(after)]


def _followed_object(text: str, label: re.Match[str], abbreviations: Collection[str]) -> bool:
    """Whether `label` is what "folgt" / "folgte" of its clause follows: right after "dem", "den", "diesem" or "diesen",
    with no noun of its own before the preposition holding it."""
    dative = _DATIVE.search(text[: label.start()])
    if dative is None:
        return False
    head, tail = _clause_of(text, label, abbreviations)
    if not _FOLGT.search(head + label.group(0) + tail):
        return False
    preposition = dative.group("preposition")
    if preposition is None or not _DATIVE_PREPOSITION.fullmatch(preposition):
        return True
    before = head.removesuffix(dative.group(0))
    verbs = list(_FOLGT.finditer(before))
    # the words after the verb, or those opening the clause when the verb comes later
    words = _bare(before[verbs[-1].end() :] if verbs else before)
    return not _NOUN_BEFORE.fullmatch(words)


def _bare(clause: str) -> str:
    """The clause without the list marker, bold, heading or quote marks around it."""
    return _LIST_MARKER.sub("", clause).strip(" \t*_#>\"“”'‘’")


def _subjects_in(text: str, patterns: Sequence[re.Pattern[str]], abbreviations: Collection[str]) -> list[re.Match[str]]:
    """The labels that can be their clause's subject: none after "versus", "than", "not" ..., or quoted."""
    return [
        label
        for label in _labels_in(text, patterns)
        if not _NOT_SUBJECT.search(text[: label.start()])
        and not _followed_object(text, label, abbreviations)
        and not _after_its_subject(text[: label.start()], abbreviations)
        and not (_QUOTING.search(text[: label.start()]) and _QUOTED.match(text, label.end()))
    ]


def _mentions(text: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    """A label in `text`, in a measure's name or not ("Net Sales and"), but not opening a title ("Sales Over Time")."""
    for pattern in patterns:
        for match in pattern.finditer(text):
            after = _WORD_AFTER.match(text, match.end())
            if after is None or not after.group(1).isupper():
                return True
    return False


def _plain(text: str) -> str:
    return _BOLD.sub(lambda m: m.group(1) or m.group(2), text)


def _headed(line: str) -> str:
    """The line with a markdown heading written as bold, so both read as headings."""
    heading = _MARKDOWN_HEADING.match(line)
    return f"**{heading.group(1)}**" if heading else line


def _is_heading(line: str, bold: re.Match[str]) -> bool:
    """Bold that opens its line or table cell and ends its clause: "**Sales momentum weakened:** Gross Profit".

    It ends the clause with a colon or dash, inside the bold or right after it, with its table cell, by
    standing on its line alone, or before a new sentence ("**Sales momentum weakened** Gross Profit fell").
    Bold inside a sentence ("stable **sales** and Gross Profit", "**Sales** exceeded Gross Profit") is none.
    A figure after a heading ("**Sales momentum weakened:** At $2.4 M, Gross Profit") is the measure's.
    """
    # the text after the last bar on the line, a table cell's: "| Region | **Sales momentum weakened** |"
    if not _LINE_OPENING.fullmatch(line[: bold.start()].rsplit("|", 1)[-1]):
        return False
    heading, after = bold.group(1) or bold.group(2), line[bold.end() :]
    return (
        heading.rstrip().endswith((":", "：", "–", "—", "-"))
        or not after.strip()
        or after.lstrip().startswith((":", "：", "–", "—", "-", "|"))
        or after.lstrip()[:1].isupper()
    )


def _mislabels_of(text: str, measure: str, labels: Sequence[str]) -> list[str]:
    named = _measure_pattern(measure)
    patterns = [_label_pattern(label) for label in labels]
    abbreviations = _abbreviations_of(measure)

    def breaks_sentence(span: str) -> bool:
        return len(_sentences(span, abbreviations)) > 1

    found: list[str] = []
    lines = [_headed(line) for line in text.splitlines()]
    for index, line in enumerate(lines):
        unflagged = line
        following = next((later for later in lines[index + 1 :] if later.strip()), "")
        for bold in _BOLD.finditer(line):
            heading = bold.group(1) or bold.group(2)
            if (
                not _is_heading(line, bold)
                or named.search(heading)
                or _FIGURE.search(heading)
                or not _subjects_in(heading, patterns, abbreviations)
            ):
                continue
            # a headline on a line of its own, its colon outside the bold or not, is read with the line under it
            after = line[bold.end() :]
            rest = after if after.strip(" :：–—-") else after.rstrip() + " " + following.strip()
            figures = named.search(rest)
            if (
                figures
                and figures.start() <= _AFTER_HEADING
                # another label on the way, in a name or not ("Net sales were lower, and Gross Profit")
                and not _mentions(rest[: figures.start()], patterns)
                # "**Sales:** weakened 2.1%; Gross Profit fell" puts the measure in a clause of its own
                and ";" not in rest[: figures.start()]
                # across a table cell: not a header row, no cell before the measure's with the label's own
                # figure, and more than a lone label ("| July | **Revenue** | Gross Profit $2.6 M |" names its
                # columns); a figure in the measure's cell is the measure's ("| **Sales momentum weakened:** | At $2.4 M")
                and not (
                    "|" in rest[: figures.start()]
                    and (
                        _TABLE_DELIMITER.fullmatch(following)
                        or _FIGURE.search(rest[: figures.start()].rsplit("|", 1)[0])
                        or len(heading.split()) < 2
                    )
                )
                # the measure's first letter in view, so a break before it counts as one
                and not breaks_sentence(rest[: figures.start() + 1].replace("**", "").replace("__", ""))
            ):
                found.append(f"**{heading}**{rest[: figures.end()]}")
                # blanked, so the clause check below does not report the same heading again
                unflagged = unflagged[: bold.start()] + " " * len(bold.group(0)) + unflagged[bold.end() :]
        plain = _plain(unflagged).rstrip()
        own = len(plain)
        if plain.endswith((":", "：")):
            # "Sales momentum weakened:" over "- Gross Profit fell." reads as one clause
            plain += " " + _LIST_MARKER.sub("", _plain(following)).strip()
        offset = 0
        for sentence in _sentences(plain, abbreviations):
            start, offset = offset, offset + len(sentence)
            for label in _subjects_in(sentence, patterns, abbreviations):
                if start + label.start() >= own:
                    # the next line's own label: its line reports it
                    break
                after = sentence[label.end() :]
                figures = named.search(after)
                if not figures:
                    continue
                between = after[: figures.start()]
                breaks = list(_CLAUSE_BREAK.finditer(between))
                if (
                    breaks
                    and breaks[0].start() <= _LABEL_CLAUSE
                    and figures.start() - breaks[-1].end() <= _AFTER_BREAK
                    # no figure on the way: the label's clause states none of its own, and no other clause
                    # ("Revenue: $15.8 M, costs: Gross Profit"), or semicolon after the colon, comes first
                    and not _FIGURE.search(between)
                    and ";" not in between[breaks[0].start() :]
                    and not _mentions(between, patterns)
                ):
                    found.append(sentence[label.start() : label.end() + figures.end()])
    return found


def measure_mislabels(text: str, measure_labels: Mapping[str, Sequence[str]]) -> list[str]:
    """Each place in `text` where a measure's figures sit under one of its forbidden labels.

    Args:
        text: The summary.
        measure_labels: Measure name as the text writes it -> labels that must not stand for it,
            e.g. `{"Gross Profit": ["sales", "revenue", "Umsatz*"]}`.

    Returns:
        The quoted heading or clause per hit, per measure, in line order; empty when none.
    """
    return [hit for measure, labels in measure_labels.items() for hit in _mislabels_of(text, measure, labels)]


# A label the patterns can find: a letter or digit at each end, so not "sales:" or " sales". A measure
# name may have others ("# of Orders", "Margin %").
_WORD_EDGES = re.compile(r"[^\W_](?:.*[^\W_])?", re.DOTALL)


def _words(name: str) -> str:
    """The name as the patterns read it: "Gross-Profit" and "gross  profit" are "gross profit"."""
    return " ".join(re.split(r"[\s-]+", name.lower()))


def validate_measure_labels(prefix: str, measure_labels: Any) -> None:
    """Reject a `measure_labels` value the check cannot read.

    Raises:
        ValueError: not an object of distinct measure names to non-empty lists of distinct labels, a name
            with blanks around it, a label that does not start and end with a letter or digit ("sales:",
            " sales"), a `*` anywhere but at the end of a label, or a label that is part of its own measure
            name ("sales" for "Net Sales" cannot tell the measure's own name from a label standing for it).
    """
    shape = (
        f"{prefix}: measure_labels must map distinct measure names to lists of distinct labels, "
        "names without blanks around them, labels starting and ending with a letter or digit and with `*` "
        "only at their end"
    )
    if not isinstance(measure_labels, dict) or not measure_labels:
        raise ValueError(shape)
    if len({_words(measure) for measure in measure_labels}) < len(measure_labels):
        raise ValueError(shape)
    for measure, labels in measure_labels.items():
        if (
            not measure.strip()
            or measure != measure.strip()
            or not isinstance(labels, list)
            or not labels
            or any(
                not isinstance(label, str)
                or not _WORD_EDGES.fullmatch(label.removesuffix("*"))
                or "*" in label.removesuffix("*")
                for label in labels
            )
            or len({_words(label) for label in labels}) < len(labels)
        ):
            raise ValueError(shape)
        # matched as the check matches it: "sales" is in "Net Sales" and "Net-Sales", not in "Presales Revenue"
        if inside := [label for label in labels if _label_pattern(label).search(_words(measure))]:
            raise ValueError(f"{prefix}: measure_labels {inside} are part of the measure name '{measure}'")
