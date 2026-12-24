"""Email drafts as the Calendar and the morning review show them, beside the posts."""

from __future__ import annotations

from datetime import datetime

from brindle.media.email import delivery
from brindle.media.email.model import EmailDraft, list_drafts
from brindle.media.store import MediaStore
from brindle.media.types import DraftState

_STATUS = {
    DraftState.SENT: "sent", DraftState.SCHEDULED: "scheduled", DraftState.APPROVED: "scheduled",
    DraftState.AWAITING_APPROVAL: "held", DraftState.EMBARGOED: "held",
}


def _when(draft: EmailDraft) -> datetime:
    return datetime.fromisoformat(draft.sent_at or draft.due_at or draft.at or draft.created_at).astimezone()


def _stat(draft: EmailDraft) -> str | None:
    if not draft.stats or not draft.stats.get("delivered"):
        return None
    return f"{round(draft.stats['openRate'] * 100)}% opened"


def calendar_posts(store: MediaStore) -> list[dict]:
    """One Calendar entry for each email the person has not skipped."""
    approved_posts = {row["post_id"] for row in store.conn.execute(
        "SELECT DISTINCT post_id FROM media_calendar_slots WHERE draft_id IS NOT NULL")}
    posts = []
    for draft in list_drafts(store):
        status = _STATUS.get(draft.state)
        if status is None or (status == "held" and not draft.delivery_note
                              and (draft.story_id or (draft.post_id and draft.post_id not in approved_posts))):
            continue
        when = _when(draft)
        posts.append({
            "id": draft.id, "revision": draft.revision, "title": draft.subject, "summary": draft.preview_text,
            "text": "", "status": status, "date": when.date().isoformat(), "kind": "email", "locked": True,
            "slots": [{"platform": "email", "time": when.strftime("%H:%M"), "date": when.date().isoformat(),
                       **({"flagged": True} if draft.state is DraftState.EMBARGOED else {})}],
            **({"stat": stat} if (stat := _stat(draft)) else {}),
            **({"note": draft.delivery_note} if draft.delivery_note else {}),
        })
    return posts


def review_emails(store: MediaStore, stories: list[dict]) -> list[dict]:
    """The emails that wait for the person: ready ones to approve, held ones with why."""
    by_id = {story["id"]: story for story in stories}
    standalone = []
    for draft in list_drafts(store, states=(DraftState.AWAITING_APPROVAL, DraftState.EMBARGOED)):
        if draft.story_id in by_id:
            by_id[draft.story_id]["email"] = delivery.project(store, draft)
        elif not draft.post_id or draft.delivery_note:
            standalone.append(delivery.project(store, draft))
    return standalone
