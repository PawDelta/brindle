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

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from brindle.media.types import SourceItem, Visibility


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
    unlock: UnlockEvent | None = None           # set exactly when mode is AFTER_EVENT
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
    raise NotImplementedError("rules.parse_rule: worker 1")


def decide(rule: QuoteRule, item: SourceItem, *, events: list[Happened],
           now: datetime) -> QuoteDecision:
    """May ``item`` be quoted under ``rule`` given what has happened by ``now``?"""
    raise NotImplementedError("rules.decide: worker 1")


def redact(text: str, exclusions: frozenset[Exclusion]) -> str:
    """``text`` with everything the exclusions forbid removed (code spans and
    blocks, secret-looking strings, file paths, internal or signed URLs, names
    where excluded). The drafts reviewer also blocks a draft that still
    carries any; this is the first line, not the only one."""
    raise NotImplementedError("rules.redact: worker 1")
