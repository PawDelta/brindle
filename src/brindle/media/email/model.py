"""An email draft as Media keeps it, beside the post drafts (``media_email_drafts``), and the plain reads of it."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass

from brindle.media.email.blocks import Block, parse_blocks
from brindle.media.email.providers.base import CampaignRef
from brindle.media.store import MediaStore
from brindle.media.types import DraftState


@dataclass
class EmailDraft:
    id: str
    account_id: str
    subject: str
    preview_text: str
    blocks: tuple[Block, ...]
    state: DraftState
    revision: int
    source_item_ids: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    audience_id: str | None = None
    audience_name: str | None = None
    segment_id: str | None = None
    segment_name: str | None = None
    at: str | None = None                       # when the person chose it to go (ISO, with its offset)
    campaign: CampaignRef | None = None
    delivery_state: str | None = None           # sending, previewed, scheduled, sent
    delivery_note: str | None = None
    due_at: str | None = None
    sent_at: str | None = None
    stats: dict | None = None
    stats_at: str | None = None
    attempt: str | None = None                  # who owns the current approval (see delivery)
    created_at: str = ""
    updated_at: str = ""
    own: bool = False                           # what the person last saved, so it is theirs to state
    post_id: str | None = None
    story_id: str | None = None
    post_context: dict | None = None


def content_hash(subject: str, preview_text: str, blocks: tuple[Block, ...]) -> str:
    payload = json.dumps([subject, preview_text, [b.to_json() for b in blocks]], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def from_row(row: sqlite3.Row) -> EmailDraft:
    plan = json.loads(row["plan_json"]) if row["plan_json"] else {}
    return EmailDraft(
        id=row["id"], account_id=row["account_id"], subject=row["subject"], preview_text=row["preview_text"],
        blocks=parse_blocks(json.loads(row["blocks_json"])), state=DraftState(row["state"]),
        revision=row["revision"], source_item_ids=tuple(json.loads(row["source_item_ids_json"])),
        reasons=tuple(json.loads(row["reasons_json"])),
        audience_id=row["audience_id"], audience_name=row["audience_name"],
        segment_id=row["segment_id"], segment_name=row["segment_name"], at=plan.get("at"),
        campaign=CampaignRef.from_json(row["campaign_json"]), delivery_state=row["delivery_state"],
        delivery_note=row["delivery_note"], due_at=row["due_at"], sent_at=row["sent_at"],
        stats=json.loads(row["stats_json"]) if row["stats_json"] else None, stats_at=row["stats_at"],
        attempt=row["attempt"], created_at=row["created_at"], updated_at=row["updated_at"],
        own=row["person_hash"] == row["content_hash"],
        post_id=row["post_id"], story_id=row["story_id"],
        post_context=json.loads(row["post_context_json"]) if row["post_context_json"] else None,
    )


def get(store: MediaStore, draft_id: str) -> EmailDraft | None:
    if not store.switched_on() or not store.exists():
        return None
    row = store.conn.execute("SELECT * FROM media_email_drafts WHERE id = ?", (draft_id,)).fetchone()
    return from_row(row) if row else None


def list_drafts(store: MediaStore, *, states: tuple[DraftState, ...] | None = None) -> list[EmailDraft]:
    if not store.switched_on() or not store.exists():
        return []
    query, params = "SELECT * FROM media_email_drafts", ()
    if states:
        query += f" WHERE state IN ({', '.join('?' * len(states))})"
        params = tuple(s.value for s in states)
    return [from_row(row) for row in store.conn.execute(query + " ORDER BY created_at, id", params)]
