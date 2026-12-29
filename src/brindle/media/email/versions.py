"""Draft an email as a version of one Calendar post or one story in review."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

from brindle import airgap
from brindle.media import calendar, drafts, review, voice
from brindle.media.batch import DraftConflict
from brindle.media.clock import Clock
from brindle.media.email import accounts, delivery, drafting
from brindle.media.email.model import content_hash, get
from brindle.media.store import MediaStore
from brindle.media.types import DraftState


def _calendar_story(store: MediaStore, post_id: str, revision: int, now: datetime):
    row = store.conn.execute("SELECT * FROM media_calendar_posts WHERE id = ?", (post_id,)).fetchone()
    if row is None or row["revision"] != revision:
        raise DraftConflict("This post has changed. Open the latest version.")
    context = calendar.composition_context(row)
    source_ids = tuple(item["id"] for item in store.conn.execute(
        drafts._SOURCE_ITEMS + " AND i.link = ? ORDER BY i.fetched_at DESC, i.rowid DESC LIMIT 1", (context["link"],)
    )) if context["link"] else ()
    written = drafts.composition_evidence(post_id, context["text"], context["link"], now)
    drafted = tuple(json.loads(row["details_json"]).get("sourceItemIds", ()))
    source_rules = json.loads(row["details_json"]).get("sourceRules", {})
    source_ids = tuple(key for key in source_ids if key not in drafted)
    evidence = (written, *drafts.source_evidence(store, source_ids, now),
                *drafts.required_evidence(store, drafted, now, rule_snapshots=source_rules))
    return context, evidence, source_ids + drafted, date.fromisoformat(row["day"])


def _review_story(store: MediaStore, anchor: str, revision: int, clock: Clock):
    story = next((story for story in review.review_data(store, clock)["stories"]
                  if any(v["draftId"] == anchor and v["revision"] == revision for v in story["versions"])), None)
    if story is None:
        raise DraftConflict("This story has changed. Open the latest version.")
    draft = review._draft(store, anchor, revision)
    evidence = drafts.draft_evidence(store, draft, clock.now())
    context = None
    # evidence that is not one of the draft's sources is its calendar composition
    if evidence and evidence[0].id not in draft.source_item_ids:
        context = {"text": evidence[0].item.text, "link": evidence[0].item.link}
        row = store.conn.execute(
            "SELECT p.details_json FROM media_calendar_posts p JOIN media_calendar_slots s ON s.post_id = p.id "
            "WHERE s.draft_id = ? LIMIT 1", (anchor,),
        ).fetchone()
        if row:
            context["sourceRules"] = json.loads(row["details_json"]).get("sourceRules", {})
    return story["id"], draft.text, evidence, context, draft.source_item_ids


def create(store: MediaStore, clock: Clock, writer: drafting.NewsletterWriter, *, account_id: str,
           parent_id: str, revision: int, in_review: bool) -> dict:
    if not store.switched_on() or not store.exists() or airgap.enabled():
        raise DraftConflict("Media drafting is unavailable.")
    account = accounts.provider_for(store, account_id)
    if account is None or account[1]["paused"]:
        raise DraftConflict("Connect an email tool in Accounts.")
    now = clock.now()
    current_voice = voice.load(store)
    day, context = now.astimezone().date(), None
    if in_review:
        story_id, words, evidence, context, _ = _review_story(store, parent_id, revision, clock)
        post_id = None
        if drafts.review_content(words, current_voice, evidence):
            words = ""
    else:
        post_id, story_id = parent_id, None
        context, evidence, _, day = _calendar_story(store, post_id, revision, now)
        words = evidence[0].quotable().text

    draft_id = "email-" + drafts.content_hash(json.dumps(["story" if in_review else "post", story_id or post_id]))[:24]
    existing = get(store, draft_id)
    if existing and existing.state is not DraftState.SKIPPED:
        return delivery.project(store, existing)
    if any(source.must_quote and not source.can_quote() for source in evidence):
        raise DraftConflict("The source changed or no longer allows quoting. Draft this post again.")
    quotes = tuple(item for source in evidence if (item := source.quotable()) is not None and item.text.strip())
    output = writer.write(drafting.NewsletterRequest(current_voice, quotes, account[1]["sender_name"], words)) if quotes else None
    if output is None or not output.blocks:
        raise DraftConflict("Media could not write an email from this post.")
    subject, preview = " ".join(output.subject.split()), " ".join(output.preview_text.split())
    at = datetime.combine(max(day, now.astimezone().date() + timedelta(days=1)), time(9)).astimezone()
    with store.transaction() as conn:
        if in_review:
            _, _, evidence, context, source_ids = _review_story(store, parent_id, revision, clock)
        else:
            _, evidence, source_ids, _ = _calendar_story(store, post_id, revision, now)
        account = accounts.provider_for(store, account_id)
        if account is None or account[1]["paused"]:
            raise DraftConflict("Connect an email tool in Accounts.")
        found = drafting.problems(subject, preview, output.blocks, voice.load(store), evidence)
        state = DraftState.EMBARGOED if found else DraftState.AWAITING_APPROVAL
        conn.execute(
            """INSERT INTO media_email_drafts (id, account_id, subject, preview_text, blocks_json, source_item_ids_json,
                  state, revision, content_hash, reasons_json, created_at, updated_at, plan_json, post_id, story_id,
                  post_context_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET account_id=excluded.account_id, subject=excluded.subject,
                  preview_text=excluded.preview_text, blocks_json=excluded.blocks_json, state=excluded.state,
                  revision=media_email_drafts.revision + 1, content_hash=excluded.content_hash, person_hash=NULL,
                  reasons_json=excluded.reasons_json, updated_at=excluded.updated_at, plan_json=excluded.plan_json,
                  source_item_ids_json=excluded.source_item_ids_json, post_context_json=excluded.post_context_json,
                  audience_id=NULL, audience_name=NULL, segment_id=NULL, segment_name=NULL,
                  delivery_state=NULL, delivery_note=NULL, due_at=NULL
               WHERE media_email_drafts.state = ? AND media_email_drafts.revision = ?""",
            (draft_id, account_id, subject, preview, json.dumps([b.to_json() for b in output.blocks]),
             json.dumps(source_ids), state.value,
             content_hash(subject, preview, output.blocks), json.dumps(found), now.isoformat(), now.isoformat(),
             json.dumps({"at": at.isoformat()}), post_id, story_id, json.dumps(context) if context else None,
             DraftState.SKIPPED.value, existing.revision if existing else None),
        )
        return delivery.project(store, get(store, draft_id))
