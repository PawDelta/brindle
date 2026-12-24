"""Each source's rule: what may be quoted from it, and when.

The person writes the rule in plain words on the Sources screen ("Quote
freely", "Once 2.15 ships", "Numbers only, no names", "Quotes from the deck,
not the memos"), or picks one of four presets. brindle keeps their words
(``QuoteRule.text``) and a structured reading of them:

- a mode: quote freely / quote after an event (a release published, a merge to
  a named branch, a date) / background only / ask each time;
- exclusions on top, such as "no names" or "numbers only";
- item filters ("the deck, not the memos").

``ALWAYS_EXCLUDED`` holds for every source whatever its rule says: code,
secrets, file paths, customer names and internal links are never quoted.

A private source defaults to background only ("context only"); a public one
to quote freely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from html import unescape

from brindle.media.types import SourceItem, Visibility
from brindle.redact import mask


class QuoteMode(str, Enum):
    QUOTE_FREELY = "quote_freely"
    AFTER_EVENT = "after_event"           # embargoed until ``QuoteRule.unlock`` happens
    BACKGROUND_ONLY = "background_only"   # informs drafts, never quoted
    ASK_EACH_TIME = "ask_each_time"       # every draft quoting it goes to the person, HIGH stakes


class EventKind(str, Enum):
    RELEASE_PUBLISHED = "release_published"   # ref: the version, e.g. "2.15"
    BRANCH_MERGED = "branch_merged"           # ref: the branch name
    DATE = "date"                             # ref: an ISO date


class Exclusion(str, Enum):
    CODE = "code"
    SECRETS = "secrets"
    FILE_PATHS = "file_paths"
    CUSTOMER_NAMES = "customer_names"
    INTERNAL_LINKS = "internal_links"
    NAMES = "names"                 # "no names": no people's names at all
    ALL_BUT_NUMBERS = "all_but_numbers"   # "numbers only": counts and figures, no wording


ALWAYS_EXCLUDED: frozenset[Exclusion] = frozenset({
    Exclusion.CODE, Exclusion.SECRETS, Exclusion.FILE_PATHS,
    Exclusion.CUSTOMER_NAMES, Exclusion.INTERNAL_LINKS,
})


@dataclass(frozen=True)
class UnlockEvent:
    kind: EventKind
    ref: str
    source_id: str | None = None    # the source whose event unlocks (a private repo waits on the public one)


@dataclass(frozen=True)
class QuoteRule:
    text: str                                   # the person's own words, kept as written
    mode: QuoteMode
    unlock: UnlockEvent | None = None           # AFTER_EVENT waits until a trigger is configured
    exclusions: frozenset[Exclusion] = field(default_factory=frozenset)
    include: tuple[str, ...] = ()               # only items matching these ("the deck")
    exclude: tuple[str, ...] = ()               # never items matching these ("not the memos")

    @property
    def effective_exclusions(self) -> frozenset[Exclusion]:
        return self.exclusions | ALWAYS_EXCLUDED


@dataclass(frozen=True)
class Happened:
    """An event that took place (``media_events``)."""

    kind: EventKind
    ref: str
    source_id: str | None
    at: datetime


class Outcome(str, Enum):
    QUOTE = "quote"             # may be quoted now (minus the exclusions)
    BACKGROUND = "background"   # may inform a draft, never be quoted
    WAIT = "wait"               # embargoed: a draft quoting it waits for the unlock
    ASK = "ask"                 # quote only after the person says yes for this draft


@dataclass(frozen=True)
class QuoteDecision:
    outcome: Outcome
    exclusions: frozenset[Exclusion]
    reason: str                 # plain words for the Sources screen ("Waits for ... to publish 2.15")


PRESETS: dict[QuoteMode, str] = {
    QuoteMode.QUOTE_FREELY: "Quote freely",
    QuoteMode.AFTER_EVENT: "Once a release ships",
    QuoteMode.BACKGROUND_ONLY: "Background only",
    QuoteMode.ASK_EACH_TIME: "Ask me each time",
}


def default_rule(visibility: Visibility) -> QuoteRule:
    mode = QuoteMode.QUOTE_FREELY if visibility is Visibility.PUBLIC else QuoteMode.BACKGROUND_ONLY
    return QuoteRule(text=PRESETS[mode], mode=mode)


def parse_rule(text: str, *, release_source_id: str | None = None) -> QuoteRule:
    """Read the person's plain words into a rule, keeping ``text`` as written.
    ``release_source_id`` is the source whose release an "once X ships" rule
    waits on (for a private repo, its public repo). Words it can't read give
    ASK_EACH_TIME: an unclear rule never quotes on its own."""
    exclusions = set()
    for pattern, exclusion in (
        (r"\bno names\b", Exclusion.NAMES),
        (r"\bnumbers only\b", Exclusion.ALL_BUT_NUMBERS),
    ):
        if re.search(pattern, text, re.IGNORECASE):
            exclusions.add(exclusion)

    words = " ".join(text.strip().split()).rstrip(".")
    mode = None
    unlock = None
    include = ()
    exclude = ()
    for clause in re.split(r"\s*[,;]\s*|\s+(?:and|with)\s+(?=no names\b|numbers only\b)",
                           words, flags=re.IGNORECASE):
        phrase = clause.casefold()
        if phrase in {"no names", "numbers only"}:
            continue
        if mode is not None and phrase.startswith("not ") and include and not exclude:
            exclude = (re.sub(r"^not (?:the )?", "", clause, flags=re.IGNORECASE),)
            continue
        if mode is not None:
            mode = QuoteMode.ASK_EACH_TIME
            unlock = None
            break
        if phrase in {"quote freely", "quote"}:
            mode = QuoteMode.QUOTE_FREELY
        elif phrase in {"background only", "context only"}:
            mode = QuoteMode.BACKGROUND_ONLY
        elif phrase in {"ask me each time", "ask each time"}:
            mode = QuoteMode.ASK_EACH_TIME
        elif phrase == PRESETS[QuoteMode.AFTER_EVENT].casefold():
            mode = QuoteMode.AFTER_EVENT
        elif match := re.fullmatch(r"quotes? (?:only )?from (?:the )?(.+)", clause, re.IGNORECASE):
            include = (match[1],)
            mode = QuoteMode.QUOTE_FREELY
        else:
            unlock = _parse_unlock(clause, release_source_id)
            mode = QuoteMode.AFTER_EVENT if unlock is not None else QuoteMode.ASK_EACH_TIME
    if mode is None:
        mode = QuoteMode.QUOTE_FREELY if exclusions else QuoteMode.ASK_EACH_TIME
    return QuoteRule(text, mode, unlock, frozenset(exclusions), include, exclude)


def _parse_unlock(clause: str, source_id: str | None) -> UnlockEvent | None:
    clause = re.sub(r"^quote\s+", "", clause, flags=re.IGNORECASE)
    version = r"(v?\d[\w.+-]*)"
    release = re.fullmatch(
        rf"(?:when|once|after) (?:release )?{version} (?:ships|(?:is )?published|is released)"
        rf"|after release {version}", clause, re.IGNORECASE,
    )
    if release:
        return UnlockEvent(EventKind.RELEASE_PUBLISHED, release[1] or release[2], source_id)
    merge = re.fullmatch(
        r"(?:after|once) (?:a )?merge(?:d)? (?:to|into) (?:branch )?([\w./-]+)", clause, re.IGNORECASE,
    )
    if merge:
        return UnlockEvent(EventKind.BRANCH_MERGED, merge[1])
    scheduled = re.fullmatch(r"(?:on|after|from) (\d{4}-\d{2}-\d{2})", clause, re.IGNORECASE)
    if scheduled and _date(scheduled[1]) is not None:
        return UnlockEvent(EventKind.DATE, scheduled[1])
    return None


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def decide(rule: QuoteRule, item: SourceItem, *, events: list[Happened],
           now: datetime) -> QuoteDecision:
    """May ``item`` be quoted under ``rule`` given what has happened by ``now``?"""
    identity = (item.external_id.casefold(), item.title.casefold(), item.kind.casefold())
    if (any(term.casefold() in value for term in rule.exclude for value in identity)
            or (rule.include and not any(term.casefold() in value for term in rule.include for value in identity))):
        return QuoteDecision(Outcome.BACKGROUND, rule.effective_exclusions, "The source rule excludes this item.")
    if rule.mode is QuoteMode.BACKGROUND_ONLY:
        return QuoteDecision(Outcome.BACKGROUND, rule.effective_exclusions, "The source is background only.")
    if rule.mode is QuoteMode.AFTER_EVENT:
        unlock = rule.unlock
        if unlock is None or not _unlocked(unlock, item, events, now):
            return QuoteDecision(Outcome.WAIT, rule.effective_exclusions, "The source is waiting for its unlock event.")
    elif rule.mode is not QuoteMode.QUOTE_FREELY:
        return QuoteDecision(Outcome.ASK, rule.effective_exclusions, "Ask for approval to quote this source.")
    return QuoteDecision(Outcome.QUOTE, rule.effective_exclusions, "The source rule allows quoting.")


def _unlocked(unlock: UnlockEvent, item: SourceItem, events: list[Happened], now: datetime) -> bool:
    if unlock.kind is EventKind.DATE:
        target = _date(unlock.ref)
        return target is not None and now.astimezone(timezone.utc).date() >= target
    source_id = unlock.source_id if unlock.source_id is not None else item.source_id
    return bool(unlock.ref) and any(
        event.kind is unlock.kind and event.source_id == source_id and event.at <= now
        and _event_ref(event.kind, event.ref) == _event_ref(unlock.kind, unlock.ref)
        for event in events
    )


def _event_ref(kind: EventKind, ref: str) -> str:
    if kind is EventKind.RELEASE_PUBLISHED:
        return re.sub(r"^[vV](?=\d)", "", ref)
    return ref


_FENCE = re.compile(r"(?ms)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[`~]*[ \t]*$|\Z)")
_INLINE_CODE = re.compile(r"(`+)[^`\n]+\1|(?is:<\s*(?:pre|code)\b[^>]*>.*?(?:</\s*(?:pre|code)\s*>|\Z))")
_INDENTED_CODE = re.compile(r"(?m)^(?: {4}|\t).+$")
_KEY_BLOCK = re.compile(r"(?s)-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)")
_CREDENTIAL = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[a-z0-9+/_.=-]{8,}"
    r"|\b(?:password|secret|(?:api|access)[_ -]?(?:key|token))\s*[:=]\s*"
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+)"""
)
_LINK = re.compile(
    r"""(?i)(?:\b[a-z][a-z0-9+.-]*://|(?<!:)//|\bwww\.)[^\s<>"'`\])]+"""
    r"""|\b(?:[a-z0-9-]+\.)+(?:corp|internal|local|lan|localhost|home\.arpa)\b[^\s<>"'`\])]*"""
)
_PATH = re.compile(
    r"""(?<![\w/\\])(?:[a-zA-Z]:[\\/]|[~.]?[\\/]|\.\.[\\/]|(?:[\w.-]+[\\/])+)[^\s<>"'`\])]+"""
    r"|\b[\w.-]+\.(?:py|pyi|js|jsx|tsx?|rs|go|java|json|toml|ya?ml|env|pem|sh|sql|md|txt|png|csv)\b"
)
_LABELED_CUSTOMER = re.compile(r"(?im)\b(?:customer|client|account)(?: name)?(?:\s*[:=]\s*|\s+)[^\n;,.!?]+")
_NAME_CANDIDATE = re.compile(r"(?<!\w)@[\w.-]+|(?<!\w)[^\W\d_][\w'-]*")
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:[.,]\d+)*%?(?![\w]|\.\d)")


def redact(text: str, exclusions: frozenset[Exclusion], *, sensitive_values: tuple[str, ...] = ()) -> str:
    """``text`` with everything the exclusions forbid removed (code spans and
    blocks, secret-looking strings, file paths, internal or signed URLs, names
    where excluded). The drafts reviewer also blocks a draft that still
    carries any. Pass known customer names and other protected values in
    `sensitive_values`; their spelling alone does not identify them."""
    text = unescape(text)
    for value in sorted(filter(None, sensitive_values), key=len, reverse=True):
        text = re.sub(re.escape(value), " ", text, flags=re.IGNORECASE)
    # Link destinations are untrusted, even when their host looks public.
    # Keep Markdown labels and drop destinations and bare URLs from quotes.
    text = re.sub(r"!?\[([^\]\n]*)\]\([^\n)]*\)", r"\1", text)
    for pattern in (_KEY_BLOCK, _FENCE, _INLINE_CODE, _INDENTED_CODE, _CREDENTIAL):
        text = pattern.sub(" ", text)
    text = mask(text)
    for pattern in (_LINK, _PATH, _LABELED_CUSTOMER):
        text = pattern.sub(" ", text)
    if Exclusion.NAMES in exclusions:
        text = _NAME_CANDIDATE.sub(
            lambda match: " " if match[0][0].isupper() or match[0].startswith("@") else match[0], text,
        )
    if Exclusion.ALL_BUT_NUMBERS in exclusions:
        return " ".join(_NUMBER.findall(text))
    return re.sub(r"[ \t]{2,}", " ", text).strip()
