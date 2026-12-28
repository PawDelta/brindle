"""Draft a newsletter from the same sources, rules and voice as the social posts.

The writer is passed in (a fake in tests). Around it everything is deterministic, as for posts: the writer is handed
only what each source's rule lets be quoted, and what it writes is checked here. Every claim in the body (headings,
paragraphs, quotes) must be a sentence of a quotable source, every button's address must be a quotable source's link,
and no banned phrase or excluded material may appear anywhere, subject and preview text included. A subject line is a
hook, not a claim, so it is not matched against the sources. An email goes to a whole list and cannot be taken back,
so its stakes are always high: it always waits for the person.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from brindle.media import drafts
from brindle.media.clock import Clock
from brindle.media.email import blocks as blk
from brindle.media.email.model import EmailDraft, content_hash, from_row, get
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, SourceItem
from brindle.media.voice import Voice

_MAX_STORIES = 8


@dataclass(frozen=True)
class NewsletterRequest:
    voice: Voice
    quotable: tuple[SourceItem, ...]      # may be quoted (already redacted)
    from_name: str = ""
    post_text: str = ""


@dataclass(frozen=True)
class NewsletterOutput:
    subject: str
    preview_text: str
    blocks: tuple[blk.Block, ...]
    reasons: tuple[str, ...] = ()


class NewsletterWriter(Protocol):
    def write(self, request: NewsletterRequest) -> NewsletterOutput | None:
        """One newsletter for ``request``, or None when there is nothing worth sending."""


def problems(subject: str, preview_text: str, blocks: tuple[blk.Block, ...], voice: Voice,
             evidence: tuple[drafts.Evidence, ...], *, own: bool = False) -> tuple[str, ...]:
    """Why this email may not go out as it stands, in the same words posts use. ``own`` is an email the person saved."""
    found: list[str] = []
    if not subject.strip() or len(subject) > blk.SUBJECT_MAX or len(preview_text) > blk.PREVIEW_MAX:
        found.append("The subject is empty or too long, or the preview text is too long.")
    found.extend(drafts.review_content(blk.body_text(subject, preview_text, blocks), voice, evidence, claims=False))
    story = "\n".join(b.words() for b in blocks if b.words())
    if story:
        for reason in drafts.review_content(story, voice, evidence, links=frozenset(blk.links_in(blocks)), own=own):
            if reason not in found:
                found.append(reason)
    else:
        found.append("A claim could not be verified against quotable sources.")
    return tuple(found)


def unused_items(store: MediaStore, account_id: str) -> list[sqlite3.Row]:
    """The source items that are not yet in an email for this tool (a skipped email gives its stories back). Each tool
    has its own list of readers, so one tool's email never takes the stories from another's."""
    used: set[str] = set()
    for row in store.conn.execute("SELECT source_item_ids_json FROM media_email_drafts WHERE state != ? "
                                  "AND account_id = ?", (DraftState.SKIPPED.value, account_id)):
        used.update(json.loads(row["source_item_ids_json"]))
    rows = store.conn.execute(drafts._SOURCE_ITEMS + " ORDER BY i.fetched_at DESC, i.rowid DESC").fetchall()
    return [row for row in rows if row["id"] not in used]


def draft_newsletter(store: MediaStore, *, account_id: str, voice: Voice, writer: NewsletterWriter, clock: Clock,
                     item_ids: tuple[str, ...] | None = None, from_name: str = "") -> EmailDraft | None:
    """One newsletter from the stories not yet in an email (or from ``item_ids``), saved for the person's review."""
    if not store.switched_on() or not store.exists():
        return None
    if store.conn.execute("SELECT 1 FROM media_email_accounts WHERE id = ? AND connected = 1 AND paused = 0",
                          (account_id,)).fetchone() is None:
        return None
    now = clock.now()
    events = drafts._events(store)
    if item_ids is None:
        rows = unused_items(store, account_id)[:_MAX_STORIES]
    else:
        rows = [row for key in item_ids
                if (row := store.conn.execute(drafts._SOURCE_ITEMS + " AND i.id = ?", (key,)).fetchone())]
    evidence = tuple(drafts._evidence(row, events, now) for row in rows)
    quotes = tuple(item for source in evidence if (item := source.quotable()) is not None)
    if not quotes:
        return None
    ids = tuple(source.id for source in evidence)
    draft_id = "email-" + drafts.content_hash(json.dumps((account_id, sorted(ids))))[:24]
    if store.conn.execute("SELECT 1 FROM media_email_drafts WHERE id = ?", (draft_id,)).fetchone():
        return get(store, draft_id)
    output = writer.write(NewsletterRequest(voice, quotes, from_name))
    if output is None or not output.blocks:
        return None
    subject, preview = " ".join(output.subject.split()), " ".join(output.preview_text.split())
    found = problems(subject, preview, output.blocks, voice, evidence)
    state = DraftState.EMBARGOED if found else DraftState.AWAITING_APPROVAL
    store.conn.execute(
        "INSERT INTO media_email_drafts (id, account_id, subject, preview_text, blocks_json, source_item_ids_json, "
        "state, revision, content_hash, reasons_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
        (draft_id, account_id, subject, preview, json.dumps([b.to_json() for b in output.blocks]), json.dumps(ids),
         state.value, content_hash(subject, preview, output.blocks), json.dumps(found),
         now.isoformat(), now.isoformat()),
    )
    return get(store, draft_id)


def draft_evidence(store: MediaStore, draft: EmailDraft, now: datetime) -> tuple[drafts.Evidence, ...]:
    # What the email's post was drafted from must still allow quoting. The email keeps those sources and their rules
    # itself, since its post can be deleted while it is on its way. An email made from a review story of calendar copy
    # has no post: all of its sources are the copy's.
    required = draft.source_item_ids if draft.post_context else ()
    rule_snapshots = draft.post_context.get("sourceRules", {}) if draft.post_context else {}
    if draft.post_id and draft.post_context and "sourceRules" in draft.post_context:
        required = tuple(rule_snapshots)
    elif draft.post_id:
        # Written before emails kept them: ask the post, and with the post gone hold every source.
        row = store.conn.execute("SELECT details_json FROM media_calendar_posts WHERE id = ?",
                                 (draft.post_id,)).fetchone()
        if row:
            details = json.loads(row[0])
            required, rule_snapshots = tuple(details.get("sourceItemIds", ())), details.get("sourceRules", {})
    sources = (*drafts.source_evidence(store, tuple(k for k in draft.source_item_ids if k not in required), now),
               *drafts.required_evidence(store, required, now, rule_snapshots=rule_snapshots))
    if draft.post_context:
        context = draft.post_context
        return (drafts.composition_evidence(draft.post_id or draft.story_id or draft.id,
                                           context["text"], context["link"], now), *sources)
    return sources


def post_changed(store: MediaStore, draft: EmailDraft) -> bool:
    if not draft.post_id or not draft.post_context:
        return False
    from brindle.media.calendar import composition_context

    row = store.conn.execute("SELECT * FROM media_calendar_posts WHERE id = ?", (draft.post_id,)).fetchone()
    if row is None:
        return True
    current = composition_context(row)
    return any(current[key] != value for key, value in draft.post_context.items())


def check(store: MediaStore, draft: EmailDraft, voice: Voice, now: datetime) -> tuple[str, ...]:
    return problems(draft.subject, draft.preview_text, draft.blocks, voice, draft_evidence(store, draft, now),
                    own=draft.own)


def release_held(store: MediaStore, voice: Voice, clock: Clock) -> list[EmailDraft]:
    """Drafts held for a source that could not be quoted yet join the review once every check passes (an embargo
    ended, a source rule changed)."""
    if not store.switched_on() or not store.exists():
        return []
    now = clock.now()
    released = []
    for row in store.conn.execute("SELECT * FROM media_email_drafts WHERE state = ?",
                                  (DraftState.EMBARGOED.value,)).fetchall():
        draft = from_row(row)
        if check(store, draft, voice, now):
            continue
        store.conn.execute(
            "UPDATE media_email_drafts SET state = ?, reasons_json = '[]', updated_at = ? WHERE id = ? AND state = ?",
            (DraftState.AWAITING_APPROVAL.value, now.isoformat(), draft.id, DraftState.EMBARGOED.value))
        released.append(get(store, draft.id))
    return [d for d in released if d]
