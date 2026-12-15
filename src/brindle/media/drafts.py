"""Draft posts about each new story for the connected accounts.

The model call is a ``DraftWriter`` passed in (a fake in tests). Around it,
drafting is deterministic: only what a source's rule lets be quoted is given
to the writer as quotable (``rules.decide``), the never-quoted kinds are
redacted, the platform's limits and banned phrases are checked, and the
stakes are the highest of the story's baseline, risk flags and the writer's
assessment. The store keeps the source items, revision, content hash and
review outcomes. A failed review holds the draft outside the Inbox.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from brindle.media import rules
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Account, Draft, DraftKind, DraftState, Platform, SourceItem, Stakes, Visibility
from brindle.media.voice import Voice


_LIMITS = {Platform.X: 280, Platform.BLUESKY: 300, Platform.LINKEDIN: 3000}
_STAKES = (Stakes.LOW, Stakes.MEDIUM, Stakes.HIGH)
_CLAIM_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")
_URL = re.compile(r"https?://[^\s<>]+", re.I)
_RISK = re.compile(r"\b(?:pricing|price|legal|lawsuit|competitor|security|vulnerability)\b", re.I)


@dataclass(frozen=True)
class WriterInput:
    account: Account
    kind: DraftKind
    voice: Voice
    quotable: tuple[SourceItem, ...]      # may be quoted (already redacted)
    background: tuple[SourceItem, ...]    # may inform, never be quoted
    max_chars: int


@dataclass(frozen=True)
class WriterOutput:
    text: str
    stakes: Stakes                        # the writer's own assessment; never lowers the baseline
    reasons: tuple[str, ...] = ()


class DraftWriter(Protocol):
    def write(self, request: WriterInput) -> WriterOutput | None:
        """One draft for ``request``, or None when there is nothing worth saying."""


@dataclass(frozen=True)
class Evidence:
    id: str
    item: SourceItem
    decision: rules.QuoteDecision

    def quotable(self) -> SourceItem | None:
        if self.decision.outcome not in (rules.Outcome.QUOTE, rules.Outcome.ASK):
            return None
        return replace(
            self.item, source_id="", external_id=self.id, author=None, images=(),
            title=rules.redact(self.item.title, self.decision.exclusions),
            text=rules.redact(self.item.text, self.decision.exclusions),
            link=self.item.link if (
                self.item.visibility is Visibility.PUBLIC
                and self.item.link
                and rules.redact(self.item.link, self.decision.exclusions) == self.item.link
            ) else None,
        )


def _rule(raw: str | None, visibility: Visibility) -> rules.QuoteRule:
    if raw is None:
        return rules.default_rule(visibility)
    data = json.loads(raw)
    unlock = data.get("unlock")
    return rules.QuoteRule(
        text=data["text"], mode=rules.QuoteMode(data["mode"]),
        unlock=rules.UnlockEvent(rules.EventKind(unlock["kind"]), unlock["ref"],
                                 unlock.get("source_id")) if unlock else None,
        exclusions=frozenset(rules.Exclusion(value) for value in data.get("exclusions", ())),
        include=tuple(data.get("include", ())), exclude=tuple(data.get("exclude", ())),
    )


def _evidence(row: sqlite3.Row, events: list[rules.Happened], now: datetime) -> Evidence:
    visibility = (
        Visibility.PUBLIC if row["visibility"] == row["source_visibility"] == Visibility.PUBLIC.value
        else Visibility.PRIVATE
    )
    item = SourceItem(
        row["source_id"], row["external_id"], row["title"], row["text"], row["link"],
        datetime.fromisoformat(row["published_at"]) if row["published_at"] else None,
        row["author"], row["kind"], visibility,
    )
    try:
        rule = _rule(row["rule_json"], visibility)
    except (ValueError, KeyError, TypeError):
        rule = rules.QuoteRule("", rules.QuoteMode.BACKGROUND_ONLY)
    decision = rules.decide(rule, item, events=events, now=now)
    return Evidence(row["id"], item, decision)


_SOURCE_ITEMS = (
    "SELECT i.*, s.visibility AS source_visibility, s.rule_json FROM media_source_items i "
    "JOIN media_sources s ON s.id = i.source_id WHERE s.paused = 0"
)


def _events(store: MediaStore) -> list[rules.Happened]:
    return [
        rules.Happened(rules.EventKind(row["kind"]), row["ref"], row["source_id"],
                       datetime.fromisoformat(row["happened_at"]))
        for row in store.conn.execute("SELECT * FROM media_events")
    ]


def draft_evidence(store: MediaStore, draft: Draft, now: datetime) -> tuple[Evidence, ...]:
    events = _events(store)
    return tuple(
        _evidence(row, events, now)
        for key in draft.source_item_ids
        if (row := store.conn.execute(_SOURCE_ITEMS + " AND i.id = ?", (key,)).fetchone()) is not None
    )


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _claims(text: str) -> set[str]:
    return {_normalize(part).removesuffix(".") for part in _CLAIM_BREAK.split(text) if part.strip()}


def _links(text: str) -> set[str]:
    return {link.rstrip(".,!?;:)") for link in _URL.findall(text)}


def _length(text: str, platform: Platform) -> int:
    if platform is Platform.X:
        # Conservative weighted count. Fullwidth characters and emoji can weigh two.
        return sum(1 if ord(char) <= 0x10FF else 2 for char in unicodedata.normalize("NFC", text))
    return len(text)


def review(text: str, platform: Platform, voice: Voice, evidence: tuple[Evidence, ...]) -> tuple[str, ...]:
    """Check every claim against complete sentences in permitted evidence.

    Keep the first pass extractive so neither a writer nor its citations can
    certify its own paraphrase of a restricted fact.
    """
    reasons = []
    normalized = _normalize(text)
    if not normalized or _length(text, platform) > _LIMITS[platform]:
        reasons.append("The draft is empty or exceeds the platform length limit.")
    normalized_phrases = (_normalize(phrase) for phrase in voice.banned_phrases)
    if any(phrase and re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", normalized)
           for phrase in normalized_phrases):
        reasons.append("The draft uses a banned phrase.")
    if rules.redact(text, rules.ALWAYS_EXCLUDED).strip() != text.strip():
        reasons.append("The draft may disclose excluded material.")
    allowed = set()
    allowed_links = set()
    withheld = set()
    for source in evidence:
        item = source.quotable()
        if item is None:
            withheld.update(_claims(source.item.title) | _claims(source.item.text))
            continue
        allowed.update(_claims(item.title) | _claims(item.text))
        allowed_links.update(_links(item.title) | _links(item.text))
        if item.link:
            allowed.add(_normalize(item.link))
            allowed_links.add(item.link)
    if _links(text) - allowed_links:
        reasons.append("The draft includes a link outside its quotable sources.")
    claims = _claims(text)
    unsupported = claims - allowed
    if unsupported & withheld:
        reasons.append("A claim uses a source that cannot be quoted yet.")
    elif unsupported or not claims:
        reasons.append("A claim could not be verified against quotable sources.")
    return tuple(reasons)


def write_drafts(store: MediaStore, *, items: list[SourceItem] | None = None, accounts: list[Account],
                 voice: Voice, writer: DraftWriter, clock: Clock) -> list[Draft]:
    """Draft from the requested items or all stored items when ``items`` is omitted.

    Reading stored items lets a pass resume after collection and reconsider
    source rules when an embargo ends. Existing drafts keep their revisions.
    """
    if not store.switched_on() or not accounts or items == [] or not store.exists():
        return []
    if items is None:
        rows = store.conn.execute(_SOURCE_ITEMS + " ORDER BY i.fetched_at, i.rowid").fetchall()
    else:
        rows = [store.conn.execute(_SOURCE_ITEMS + " AND i.source_id = ? AND i.external_id = ?",
                                   (item.source_id, item.external_id)).fetchone() for item in items]
    now = clock.now()
    events = _events(store)
    written = []
    for row in rows:
        if row is None:
            continue
        source = _evidence(row, events, now)
        quote = source.quotable()
        for account in accounts:
            if account.paused:
                continue
            snapshot = (source.id, row["fetched_at"], source.item.title, source.item.text)
            draft_id = content_hash(json.dumps((account.id, snapshot, DraftKind.POST.value)))
            if store.conn.execute("SELECT 1 FROM media_drafts WHERE id = ?", (draft_id,)).fetchone():
                continue
            output = writer.write(WriterInput(
                account, DraftKind.POST, voice, (quote,) if quote is not None else (),
                (), _LIMITS[account.platform],
            ))
            if output is None or not output.text.strip():
                continue
            problems = review(output.text, account.platform, voice, (source,))
            restricted = (source.item.visibility is Visibility.PRIVATE
                          or source.decision.outcome is rules.Outcome.ASK
                          or _RISK.search(output.text))
            baseline = Stakes.HIGH if restricted else Stakes.MEDIUM if source.item.kind == "release" else Stakes.LOW
            stakes = max(baseline, output.stakes, key=_STAKES.index)
            draft = Draft(
                id=draft_id, account_id=account.id, platform=account.platform, kind=DraftKind.POST,
                text=output.text, source_item_ids=(source.id,), stakes=stakes, reasons=problems,
                state=DraftState.EMBARGOED if problems else DraftState.AWAITING_APPROVAL,
                created_at=now,
            )
            inserted = store.conn.execute(
                "INSERT INTO media_drafts (id, account_id, platform, kind, text, source_item_ids_json, "
                "stakes, state, revision, content_hash, reasons_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (draft.id, draft.account_id, draft.platform.value, draft.kind.value, draft.text,
                 json.dumps(draft.source_item_ids), draft.stakes.value, draft.state.value,
                 draft.revision, content_hash(draft.text), json.dumps(draft.reasons),
                 now.isoformat(), now.isoformat()),
            )
            if inserted.rowcount:
                written.append(draft)
    return written


def content_hash(text: str) -> str:
    """The hash an approval is bound to: an edit makes a new revision and hash."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def from_row(row: sqlite3.Row) -> Draft:
    return Draft(
        id=row["id"], account_id=row["account_id"], platform=Platform(row["platform"]),
        kind=DraftKind(row["kind"]), text=row["text"],
        source_item_ids=tuple(json.loads(row["source_item_ids_json"])),
        stakes=Stakes(row["stakes"]), state=DraftState(row["state"]), revision=row["revision"],
        reasons=tuple(json.loads(row["reasons_json"])), target=row["target"],
        created_at=datetime.fromisoformat(row["created_at"]), batch_id=row["batch_id"],
    )


def list_drafts(store: MediaStore, *, state: str | None = None) -> list[Draft]:
    if not store.switched_on() or not store.exists():
        return []
    query = "SELECT * FROM media_drafts"
    params = ()
    if state is not None:
        query += " WHERE state = ?"
        params = (state,)
    return [from_row(row) for row in store.conn.execute(query + " ORDER BY created_at, id", params)]
