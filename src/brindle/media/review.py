"""Project the morning batch and apply decisions to the revisions it showed."""

import json
from datetime import datetime

from brindle.media import batch, calendar, drafts, files, networks, queue, voice
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Draft, DraftKind, DraftState, Media, MediaKind


_REPLIES = (DraftKind.REPLY, DraftKind.DM)
_REVIEWABLE = (DraftState.AWAITING_APPROVAL, DraftState.EMBARGOED, DraftState.HELD)


def _reply(draft: Draft) -> dict:
    target = draft.target or ""
    # Targets can also be handles or adapter IDs. Only a web URL can be opened.
    url = target if target.startswith("https://") else None
    return {
        "id": draft.id, "revision": draft.revision, "platform": draft.platform.value,
        "kind": {DraftKind.DM: "Message", DraftKind.THREAD: "Thread"}.get(draft.kind, "Reply"),
        "name": "Recipient" if url or not target else target, "handle": "", "tone": 1,
        "when": "", "text": "", "url": url,
        "copy" if draft.state is DraftState.YOU_SEND else "draft": draft.text,
    }


_plan = batch.draft_plan


def _omissions(store: MediaStore, now: datetime) -> list[dict]:
    rows = store.conn.execute(
        f"""SELECT i.*, o.id AS omission_id, o.reason, o.topic_suggestion_id, a.platform
            FROM media_draft_omissions o
            JOIN ({drafts._SOURCE_ITEMS}) i ON i.id = o.source_item_id AND i.fetched_at = o.fetched_at
            JOIN media_accounts a ON a.id = o.account_id
            WHERE o.day = ? AND a.disconnected = 0 AND a.paused = 0
              AND NOT EXISTS (SELECT 1 FROM media_drafts d WHERE d.id = o.id)
            ORDER BY i.id, a.platform, o.id""",
        (now.date().isoformat(),),
    ).fetchall()
    events = drafts._events(store) if rows else []
    omissions = []
    for row in rows:
        source = drafts._evidence(row, events, now).quotable()
        story_id = f"{row['id']}:topic:{row['topic_suggestion_id']}" if row["topic_suggestion_id"] else row["id"]
        omissions.append({"id": row["omission_id"], "storyId": story_id,
                          "title": (source.title[:160] if source else "") or "Story",
                          "reason": row["reason"], "platform": row["platform"]})
    return omissions


def _version(store: MediaStore, draft: Draft, handles: dict[str, str]) -> dict:
    plan = _plan(store, draft.id)
    return {"draftId": draft.id, "revision": draft.revision, "text": draft.text,
            "platform": draft.platform.value, "limit": drafts.platform_limit(draft.platform),
            "handle": handles.get(draft.account_id), "accountId": draft.account_id, "time": "",
            **({"plan": plan} if plan else {}),
            "media": [{"kind": m.kind.value, "url": m.url, "width": m.width, "height": m.height,
                       "seconds": m.seconds, **({"alt": m.alt} if m.alt else {})} for m in draft.media],
            **({"title": draft.title} if draft.title else {}),
            **({"own": True} if draft.own else {})}


def review_data(store: MediaStore, clock: Clock) -> dict:
    data: dict[str, list] = {"stories": [], "replies": [], "held": [], "accounts": [], "emails": [], "omissions": []}
    if not store.switched_on() or not store.exists():
        return data
    now = clock.now()
    data["omissions"] = _omissions(store, now)
    data["accounts"] = [dict(row) for row in store.conn.execute(
        "SELECT id, platform, handle FROM media_accounts WHERE disconnected = 0 ORDER BY rowid"
    )]
    handles = {row["id"]: row["handle"] for row in store.conn.execute("SELECT id, handle FROM media_accounts")}
    day = store.conn.execute("SELECT id FROM media_batches WHERE day = ?", (now.date().isoformat(),)).fetchone()
    batch_id = day["id"] if day else None
    pending = [drafts.from_row(row) for row in store.conn.execute(
        """SELECT d.* FROM media_drafts d WHERE d.state = ? AND (
               d.batch_id = ? OR EXISTS (
                   SELECT 1 FROM media_deliveries q WHERE q.draft_id = d.id AND q.revision < d.revision
                     AND q.state = 'cancelled' AND q.hosted_scope IS NOT NULL
               )
           ) ORDER BY d.created_at, d.id""",
        (DraftState.AWAITING_APPROVAL.value, batch_id),
    )]
    # a draft held only for its picture or title is reviewed with its story, where that can be put right
    for row in store.conn.execute(
        "SELECT * FROM media_drafts WHERE state IN (?, ?) AND kind NOT IN (?, ?) ORDER BY created_at, id",
        (DraftState.EMBARGOED.value, DraftState.HELD.value, *(kind.value for kind in _REPLIES)),
    ).fetchall():
        draft = drafts.from_row(row)
        problems = drafts.review(draft.text, draft.platform, voice.load(store), drafts.draft_evidence(store, draft, now),
                                 media=draft.media, title=draft.title, own=draft.own)
        if batch.only_media_problems(draft, problems):
            pending.append(draft)
    visible = set()
    group_voice = voice.load(store)
    for group in batch._groups(store, pending, now, repairable=True):
        versions = []
        sources: dict[str, dict] = {}
        link, checked = "", True
        for draft in group.drafts:
            visible.add(draft.id)
            if draft.kind in _REPLIES:
                data["replies"].append(_reply(draft))
                continue
            versions.append(_version(store, draft, handles))
            evidence = drafts.draft_evidence(store, draft, now)
            for source in evidence:
                if item := source.quotable():
                    sources[source.id] = {"kind": "file", "title": item.title, "detail": ""}
                    link = link or (item.link if source is evidence[0] else "") or ""
            # words the person saved may state what no source does, so they are checked again as a draft would be
            checked = checked and not drafts.review_content(draft.text, group_voice, evidence)
        if versions:
            notes = list(sources.values())
            if checked:
                notes.append({"kind": "check", "title": "Facts checked", "detail": "Against the source"})
            data["stories"].append({"id": group.story_id, "title": group.title, "link": link,
                                    "versions": versions, "sources": notes})

    current_voice = group_voice
    for row in store.conn.execute(
        "SELECT * FROM media_drafts WHERE state IN (?, ?, ?) ORDER BY created_at, id",
        (DraftState.EMBARGOED.value, DraftState.HELD.value, DraftState.YOU_SEND.value),
    ):
        draft = drafts.from_row(row)
        if draft.state is DraftState.YOU_SEND:
            # a thread is copied out by hand, so this is where its source's rule is last applied
            if draft.kind in _REPLIES or draft.kind is DraftKind.THREAD and not queue.source_problems(
                    store, draft, now, released_rule=queue.released_rule(store.conn, draft.id, draft.revision)):
                data["replies"].append(_reply(draft))
        else:
            pending.append(draft)
    for draft in pending:
        if draft.id in visible:
            continue
        evidence = drafts.draft_evidence(store, draft, now)
        problems = drafts.review(draft.text, draft.platform, current_voice, evidence, media=draft.media, title=draft.title,
                                 own=draft.own)
        data["held"].append({"id": draft.id, "title": draft.kind.value.capitalize(),
                             "revision": draft.revision, "text": draft.text,
                             "platform": draft.platform.value, "limit": drafts.platform_limit(draft.platform),
                             "handle": handles.get(draft.account_id),
                             "reasons": problems or ("This draft is held for review.",),
                             **({"own": True} if draft.own else {})})
    from brindle.media.email import views as email_views

    data["emails"] = email_views.review_emails(store, data["stories"])
    return data


def _draft(store: MediaStore, draft_id: str, revision: int | None = None) -> Draft:
    row = store.conn.execute("SELECT * FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None or (revision is not None and row["revision"] != revision):
        raise batch.DraftConflict("This draft has changed. Open the latest review.")
    return drafts.from_row(row)


def _result(draft: Draft, delivery_id: str | None = None) -> dict:
    return {"draftId": draft.id, "revision": draft.revision,
            "state": draft.state.value, "deliveryId": delivery_id}


def _media_of(draft: Draft, raw: object) -> tuple[Media, ...]:
    rules = networks.RULES[draft.platform]
    if not raw:
        return ()
    if rules.need is networks.MediaNeed.NONE:
        raise batch.DraftConflict(f"{rules.name} does not take a picture or video.")
    try:
        checked = calendar._media(raw)
    except ValueError as failure:
        raise batch.DraftConflict(str(failure).capitalize() + ".") from None
    return tuple(Media(MediaKind(m["kind"]), m["url"], m["width"], m["height"], float(m["seconds"]), m.get("alt", ""))
                 for m in checked)


def _plan_change(store: MediaStore, draft: Draft, body: dict, now: datetime) -> None:
    """Keep what Change decided for this version: when it goes, whether it goes, the account it posts from, and the
    picture, video and title it goes with. It is a new revision, so an approval or another save made from a window that
    showed the version before this is refused instead of acting on the old plan."""
    plan = {key: body[key] for key in ("at", "off") if body.get(key)}
    changes: dict[str, object] = {"plan_json": json.dumps(plan) if plan else None}
    account = body.get("accountId")
    if account is not None and account != draft.account_id:
        row = store.conn.execute("SELECT platform FROM media_accounts WHERE id = ? AND disconnected = 0",
                                 (account,)).fetchone()
        if row is None or row["platform"] != draft.platform.value:
            raise batch.DraftConflict("Choose one of your accounts on this network.")
        changes["account_id"] = account
    if "media" in body:
        media = _media_of(draft, body["media"])
        problems = files.refusal(draft.platform, media) + networks.alt_text_problems(draft.platform, media)
        if problems:
            raise batch.DraftConflict(" ".join(problems))
        changes["media_json"] = drafts._media_json(media)
    if "title" in body:
        rules = networks.RULES[draft.platform]
        if not rules.title_max:
            raise batch.DraftConflict(f"{rules.name} has no title.")
        changes["title"] = " ".join(str(body["title"]).split()) or None
    columns = ", ".join(f"{name} = ?" for name in changes)
    updated = store.conn.execute(
        f"UPDATE media_drafts SET {columns}, revision = revision + 1, updated_at = ? WHERE id = ? AND revision = ?",
        (*changes.values(), now.isoformat(), draft.id, draft.revision),
    )
    if not updated.rowcount:
        raise batch.DraftConflict("This draft has changed. Open the latest review.")
    if draft.state is DraftState.EMBARGOED:
        _release_if_repaired(store, draft.id, now)


def _release_if_repaired(store: MediaStore, draft_id: str, now: datetime) -> None:
    """A draft the engine held only for its picture or title joins today's reviewable batch once the repair makes it
    pass every check, evidence included, so it stays in the review the person is in rather than turning up as held."""
    draft = _draft(store, draft_id)
    if drafts.review(draft.text, draft.platform, voice.load(store), drafts.draft_evidence(store, draft, now),
                     media=draft.media, title=draft.title, own=draft.own):
        return
    day = now.date().isoformat()
    row = store.conn.execute("SELECT id FROM media_batches WHERE day = ?", (day,)).fetchone()
    if row is None:
        store.conn.execute("INSERT INTO media_batches (id, day, created_at) VALUES (?, ?, ?)", (day, day, now.isoformat()))
    store.conn.execute(
        "UPDATE media_drafts SET batch_id = ?, state = ?, reasons_json = '[]', updated_at = ? WHERE id = ? AND state = ?",
        (row["id"] if row else day, DraftState.AWAITING_APPROVAL.value, now.isoformat(), draft_id, DraftState.EMBARGOED.value),
    )


def _apply(store: MediaStore, draft: Draft, body: dict, clock: Clock, now: datetime) -> None:
    action = body["action"]
    if action == "approve" and draft.state in (DraftState.APPROVED, DraftState.SCHEDULED,
                                                DraftState.SENT, DraftState.YOU_SEND):
        return  # queue.schedule returns the existing delivery for this revision
    if draft.state not in _REVIEWABLE:
        raise batch.DraftConflict("This draft has already been decided.")
    if action == "plan":
        _plan_change(store, draft, body, now)
    elif action == "edit":
        batch.edit_revision(store, draft, body["text"], clock, now)
    elif action == "approve":
        if _plan(store, draft.id).get("off"):
            raise batch.DraftConflict("This network is switched off for this post.")
        evidence = drafts.draft_evidence(store, draft, now)
        problems = drafts.review(draft.text, draft.platform, voice.load(store), evidence, media=draft.media, title=draft.title,
                                 own=draft.own)
        if problems:
            raise batch.DraftConflict(" ".join(problems))
        batch._transition(store, draft, DraftState.APPROVED, now)
    elif action == "skip":
        batch._transition(store, draft, DraftState.SKIPPED, now)
    elif action == "hold":
        if draft.state is not DraftState.HELD:
            batch._transition(store, draft, DraftState.HELD, now)
            # Invalidate approvals from another window that showed it before the hold.
            store.conn.execute("UPDATE media_drafts SET revision = revision + 1 WHERE id = ?", (draft.id,))
    else:
        raise ValueError("Unknown review action")


def decide(store: MediaStore, draft_id: str, body: dict, clock: Clock) -> dict:
    if not store.switched_on() or not store.exists():
        raise batch.DraftConflict("This Media draft is unavailable.")
    with queue._transaction(store) as conn:
        draft = _draft(store, draft_id, body["revision"])
        action = body["action"]
        now = clock.now()
        withdrawing = None
        if draft.state is DraftState.SCHEDULED and action in ("unapprove", "edit", "plan", "skip", "hold"):
            delivery = conn.execute(
                "SELECT * FROM media_deliveries WHERE draft_id = ? AND revision = ?", (draft.id, draft.revision),
            ).fetchone()
            if delivery is not None and (delivery["state"] in ("hosted", "hosted_pending")
                                         or delivery["hosted_problem"]):
                withdrawing = delivery
                conn.execute(
                    "DELETE FROM media_deliveries WHERE id = ? AND state = 'hosted_pending' AND hosted_scope IS NULL",
                    (delivery["id"],),
                )
                conn.execute(
                    "UPDATE media_drafts SET state = 'awaiting_approval', revision = revision + 1, updated_at = ? "
                    "WHERE id = ? AND revision = ?", (now.isoformat(), draft.id, draft.revision),
                )
                draft = _draft(store, draft.id)
        if action != "unapprove":
            _apply(store, draft, body, clock, now)
        elif draft.state is not DraftState.AWAITING_APPROVAL:
            raise batch.DraftConflict("This draft no longer has an approval that can be withdrawn.")
        # approving can name a time (or use the one planned in Change): the engine's own slot is the earliest it
        # will use, never before the chosen one
        chosen = body.get("at") or _plan(store, draft_id).get("at")
        earliest = datetime.fromisoformat(chosen) if chosen else None
        delivery = queue.schedule(store, draft_id, clock, connection=conn, earliest=earliest) if action == "approve" else None
        if withdrawing is not None:
            from brindle.media import hosted

            hosted.cancel_deliveries(store, (withdrawing,), clock)
        return _result(_draft(store, draft_id), delivery.id if delivery else None)


def decide_story(store: MediaStore, decisions: list[dict], email: dict, clock: Clock) -> list[dict]:
    """Approve the email and decide the social versions in one queue transaction."""
    from brindle.media.email import delivery as email_delivery

    if not store.switched_on() or not store.exists():
        raise batch.DraftConflict("This Media story is unavailable.")
    now = clock.now()
    with queue._transaction(store) as conn:
        version = email_delivery._locked(store, email["id"], email["revision"])
        if not version.story_id:
            raise batch.DraftConflict("This email does not belong to a review story.")
        results = []
        for body in decisions:
            draft = _draft(store, body["id"], body["revision"])
            evidence = drafts.draft_evidence(store, draft, now)
            if not evidence or batch.story_key(store, draft.id, evidence[0].id) != version.story_id:
                raise batch.DraftConflict("These versions belong to different stories.")
            action = body["action"]
            if action != "skip" or draft.state is not DraftState.SKIPPED:
                _apply(store, draft, body, clock, now)
            chosen = body.get("at") or _plan(store, draft.id).get("at")
            earliest = datetime.fromisoformat(chosen) if chosen else None
            sent = queue.schedule(store, draft.id, clock, connection=conn, earliest=earliest) if action == "approve" else None
            results.append(_result(_draft(store, draft.id), sent.id if sent else None))
        email_delivery.queue_version(store, version, now)
        return results
