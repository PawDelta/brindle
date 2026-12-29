"""Saved compositions and the publishing queue's calendar projection."""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time, timezone
from sqlite3 import Connection, Row
from urllib.parse import urlsplit
from uuid import uuid4

from brindle.media import drafts, files, hosted, queue, settings, voice
from brindle.media.clock import Clock, SystemClock
from brindle.media.results import post_url
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Media, MediaKind, Platform
from brindle.service.errors import ServiceError


class SourceRefused(ServiceError):
    """A save refused because a source's rule no longer allows the post."""


_PLATFORMS = {platform.value for platform in Platform}
_OPENING = re.compile(r"^(.*?[.!?])(?:\s+|$)", re.S)
_THREAD_MAX = 24
_HOSTED = {"hosted_pending", "hosted"}
_LOCKED = {"sending", "pending", "sent", "reconcile_required"}
_PENDING = {"scheduled", "deferred"} | _HOSTED
# what became of a send, for the delivery states that say: nothing else counts as gone out
_OUTCOMES = {"sent": "sent", "blocked": "failed", "cancelled": "failed", "reconcile_required": "unsure"}
_SLOT_ROWS = """SELECT s.*, a.platform, a.handle, d.state AS draft_state, q.state, q.due_at, q.sent_at,
           q.permalink, q.dry_run
    FROM media_calendar_slots s JOIN media_accounts a ON a.id = s.account_id
    LEFT JOIN media_drafts d ON d.id = s.draft_id
    LEFT JOIN media_deliveries q ON q.draft_id = d.id AND q.revision = d.revision"""


def _split(text: str) -> tuple[str, str]:
    text = text.strip()
    first = _OPENING.match(text)
    return (first[1], text[first.end():]) if first else (text, "")


def _display(text: str) -> dict:
    first, rest = _split(text)
    title = first if len(first) <= 60 else first[:57].rstrip() + "…"
    return {"title": title or "Draft", "summary": rest or first}


def _platform_text(text: str, details: dict, opening: int | None, platform: str) -> str:
    openings = details.get("openings", [])
    picked = details.get("customOpening") or (
        openings[opening] if opening is not None and opening < len(openings) else ""
    )
    base = f"{picked} {_split(text)[1]}" if picked else text
    return details.get("edits", {}).get(platform, base).strip()


def composition_context(row: Row) -> dict:
    details = json.loads(row["details_json"])
    text = _platform_text(row["text"], details, row["opening"], "")
    return {"text": text or next((v for v in details.get("edits", {}).values() if v.strip()), ""), "link": row["link"],
            "sourceRules": details.get("sourceRules", {})}


def _outgoing(text: str, details: dict, opening: int | None) -> set[str]:
    """Every wording a post can go out with, on any network."""
    return {words for words in (*(_platform_text(text, details, opening, p) for p in _PLATFORMS),
                                *details.get("thread", ())) if words}


def _source_rules(store: MediaStore, sources: tuple[str, ...], stored: dict, snapshots: object, kept: set[str],
                  now: datetime) -> dict:
    """The rule each source was drafted under. A snapshot that is not the stored one comes from drafting again: it
    must be the rule in force, and it replaces the stored rules of its source unless words ``kept`` from before could
    not be drafted under it."""
    if not isinstance(snapshots, dict):
        raise ValueError("sourceRules must map source item ids to rules")
    drafted = drafts.required_evidence(
        store, tuple(key for key in sources if key not in stored or snapshots.get(key, stored[key]) != stored[key]),
        now, rule_snapshots=snapshots)
    if not all(source.can_quote() for source in drafted):
        raise ValueError("The source changed or no longer allows quoting. Draft this post again.")
    renewed = {source.item.source_id for source in drafted}
    if kept and renewed and drafts.review_content("\n".join(sorted(kept)), voice.load(store), drafted):
        renewed = set()
    return {**stored, **{
        source.id: source.rule_json for source in drafts.required_evidence(store, sources, now)
        if source.id not in stored or (source.item.source_id in renewed and source.can_quote())
    }}


def _local(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).astimezone()


def _calendar_slot(slot: Row, day: str) -> dict:
    stamp = slot["sent_at"] or slot["due_at"] or slot["requested_at"]
    at = _local(stamp) if stamp else None
    url = post_url(slot["permalink"], slot["dry_run"]) if slot["state"] == "sent" else None
    state = send_outcome(slot["state"], slot["dry_run"])
    return {"platform": slot["platform"], "time": at.strftime("%H:%M") if at else "",
            "date": at.date().isoformat() if at else day, **({"url": url} if url else {}),
            # the handle stays with the send, for an account since disconnected
            **({"state": state, "handle": slot["handle"]} if state else {}),
            **({"flagged": True} if state == "failed" else {})}


def send_outcome(state: str | None, dry_run: int | None) -> str | None:
    return "previewed" if state == "sent" and dry_run else _OUTCOMES.get(state)


def previewed_only(outcomes: Iterable[str | None]) -> bool:
    states = set(outcomes)
    return "previewed" in states and "sent" not in states


def _composition(row: Row, slots: list[Row]) -> dict:
    states = {s["state"] for s in slots}
    if states & (_PENDING | {"sending", "pending"}):
        status = "scheduled"
    elif "sent" in states:
        status = "sent"
    elif any(s["draft_id"] for s in slots):
        status = "held"
    else:
        status = "draft"
    details = json.loads(row["details_json"])
    fallback = next((text for s in slots if (text := _platform_text(
        row["text"], details, row["opening"], s["platform"]
    ))), "")
    fallback = fallback or details.get("customOpening") or next(
        (value.strip() for value in details.get("edits", {}).values() if value.strip()), ""
    )
    actual_days = [_local(stamp).date().isoformat() for s in slots if (stamp := s["sent_at"] or s["due_at"])]
    return {
        **_display(row["text"].strip() or fallback), **details,
        "id": row["id"], "revision": row["revision"], "text": row["text"],
        "date": min(actual_days, default=row["day"]), "plannedDate": row["day"],
        "kind": "thread" if details.get("thread") else "link" if row["link"] else "text", "status": status,
        **({"parts": 1 + len(details["thread"])} if details.get("thread") else {}),
        "locked": bool(states & _LOCKED) or any(s["draft_state"] == "sent" for s in slots),
        "slots": [_calendar_slot(s, row["day"]) for s in slots],
        "accountSlots": [{"accountId": s["account_id"], **({"dueAt": s["requested_at"]} if s["requested_at"] else {})}
                         for s in slots],
        **({"link": row["link"]} if row["link"] else {}),
        **({"launchId": row["launch_id"]} if row["launch_id"] else {}),
        **({"opening": row["opening"]} if row["opening"] is not None else {}),
    }


def read(store: MediaStore, clock: Clock) -> dict:
    now = clock.now().astimezone()
    data = {"today": now.date().isoformat(), "now": now.strftime("%H:%M"), "quiet": None, "posts": [], "accounts": []}
    if not store.switched_on() or not store.exists():
        return data
    with store.transaction(write=False) as conn:
        data["accounts"] = [dict(row) for row in conn.execute(
            "SELECT id, platform, handle FROM media_accounts WHERE disconnected = 0 ORDER BY rowid"
        )]
        slots = defaultdict(list)
        for row in conn.execute(_SLOT_ROWS + " ORDER BY s.rowid"):
            slots[row["post_id"]].append(row)
        from brindle.media.email import delivery as email_delivery
        from brindle.media.email import views as email_views
        from brindle.media.email.model import list_drafts as email_drafts

        linked = {d.post_id: d for d in email_drafts(store) if d.post_id and d.state is not DraftState.SKIPPED}
        email_posts = {post["id"]: post for post in email_views.calendar_posts(store)}
        posts = []
        for row in conn.execute("SELECT * FROM media_calendar_posts"):
            post = _composition(row, slots[row["id"]])
            if email := linked.get(row["id"]):
                post["email"] = email_delivery.project(store, email)
                if not post["slots"] and email.state in (DraftState.SCHEDULED, DraftState.APPROVED, DraftState.SENT):
                    if email.state is not DraftState.SCHEDULED or email.delivery_state != "queued":
                        continue
                    # Open the source post while the only send is still in Media's queue.
                    entry = email_posts.pop(email.id)
                    post.update(status=entry["status"], date=entry["date"], slots=entry["slots"])
            posts.append(post)
        for row in conn.execute(
            """SELECT d.*, q.state AS delivery_state, q.due_at, q.sent_at, q.permalink, q.dry_run
               FROM media_drafts d
               LEFT JOIN media_deliveries q ON q.draft_id = d.id AND q.revision = d.revision
               WHERE d.kind IN ('post', 'thread') AND d.state != 'skipped'
                 AND NOT EXISTS (SELECT 1 FROM media_calendar_slots s WHERE s.draft_id = d.id)"""
        ):
            state = row["delivery_state"]
            when = _local(row["sent_at"] or row["due_at"] or row["updated_at"])
            status = ("sent" if state == "sent" or row["state"] == "sent"
                      else "scheduled" if state in _PENDING | {"sending", "pending"} else "held")
            url = post_url(row["permalink"], row["dry_run"]) if state == "sent" else None
            outcome = send_outcome("sent" if status == "sent" else state, row["dry_run"])
            posts.append({
                **_display(row["text"]), "id": row["id"], "text": row["text"], "status": status,
                "date": when.date().isoformat(), "kind": "thread" if row["kind"] == "thread" else "text",
                "slots": [{"platform": row["platform"], "time": when.strftime("%H:%M"),
                           **({"url": url} if url else {}), **({"state": outcome} if outcome else {})}],
                **({"own": True} if row["person_hash"] == row["content_hash"] else {}),
            })
        posts.extend(email_posts.values())
        data["posts"] = sorted(posts, key=lambda post: (post["date"], post["id"]))
    return data


def _details(body: dict) -> dict:
    edits = body.get("edits", {})
    if not isinstance(edits, dict) or any(k not in _PLATFORMS or not isinstance(v, str)
                                         for k, v in edits.items()):
        raise ValueError("edits must map platforms to text")
    custom = body.get("customOpening", "")
    openings = body.get("openings", [])
    if not isinstance(custom, str) or not isinstance(openings, list) or any(not isinstance(v, str) for v in openings):
        raise ValueError("opening lines must be text")
    title = body.get("postTitle", "")
    if not isinstance(title, str):
        raise ValueError("postTitle must be text")
    thread = body.get("thread", [])
    if (not isinstance(thread, list) or len(thread) > _THREAD_MAX
            or any(not isinstance(part, str) or not part.strip() for part in thread)):
        raise ValueError(f"a thread is up to {_THREAD_MAX} posts after the first, each with something in it")
    # the shape a draft was started in, so the editor opens with room for what it still lacks
    wants = body.get("wants")
    if wants not in (None, "image", "video", "link", "thread"):
        raise ValueError("wants must be image, video, link or thread")
    sources = body.get("sourceItemIds", [])
    if not isinstance(sources, list) or any(not isinstance(v, str) or not v for v in sources):
        raise ValueError("sourceItemIds must be a list of ids")
    return {k: v for k, v in {"edits": edits, "customOpening": custom.strip(), "openings": openings,
                              "media": _media(body.get("media", [])), "postTitle": title.strip(),
                              "thread": [part.strip() for part in thread], "wants": wants,
                              "sourceItemIds": sources}.items() if v}


def _thread(details: dict, platform: Platform) -> tuple[str, ...]:
    """The posts that follow the first, for a network that takes a thread."""
    parts = tuple(details.get("thread", ()))
    rules = drafts.networks.RULES[platform]
    if parts and not rules.takes_thread:
        raise ValueError(f"{rules.name} cannot take a thread yet.")
    for number, part in enumerate(parts, 2):
        if drafts._length(part, platform) > drafts.platform_limit(platform):
            raise ValueError(f"Post {number} of the thread is over the {rules.name} limit.")
    return parts


def _media(raw: object) -> list[dict]:
    """The pictures and videos the editor attached: public https addresses, as the networks fetch them."""
    if not isinstance(raw, list):
        raise ValueError("media must be a list")
    out = []
    for item in raw:
        if not isinstance(item, dict) or item.get("kind") not in {kind.value for kind in MediaKind}:
            raise ValueError("each picture or video needs a kind of image or video")
        url = item.get("url")
        if isinstance(url, str) and files.is_local(url):
            files.path_of(url)      # a file added here: it must still be here
            if files.kind_of(url).value != item["kind"]:
                raise ValueError("each picture or video needs a kind of image or video")
        elif not isinstance(url, str) or urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
            raise ValueError("a picture or video needs a public https address")
        sizes = {key: item.get(key, 0) for key in ("width", "height")}
        seconds = item.get("seconds", 0)
        alt = item.get("alt", "")
        if (any(type(v) is not int or v < 0 for v in sizes.values()) or type(seconds) not in (int, float)
                or not math.isfinite(seconds) or seconds < 0 or not isinstance(alt, str)):
            raise ValueError("a picture or video has a bad size, length or description")
        out.append({"kind": item["kind"], "url": url, **sizes, "seconds": seconds, **({"alt": alt} if alt else {})})
    return out


def _attached(details: dict, platform: Platform) -> tuple[tuple[Media, ...], str | None]:
    """The media and title a network gets: none for a text-only network, a title only where it has one."""
    rules = drafts.networks.RULES[platform]
    media = () if rules.need is drafts.networks.MediaNeed.NONE else tuple(
        Media(MediaKind(m["kind"]), m["url"], m["width"], m["height"], float(m["seconds"]), m.get("alt", ""))
        for m in details.get("media", [])
    )
    return media, (details.get("postTitle", "") if rules.title_max else None)


def _requested_slots(conn: Connection, raw: object) -> list[tuple[str, str, datetime | None]]:
    if not isinstance(raw, list):
        raise ValueError("slots must be a list")
    accounts = {row["id"]: row["platform"] for row in conn.execute(
        "SELECT id, platform FROM media_accounts WHERE disconnected = 0"
    )}
    used = set()
    slots = []
    for slot in raw:
        account = slot.get("accountId") if isinstance(slot, dict) else None
        if not isinstance(account, str) or account not in accounts or account in used:
            raise ValueError("each slot needs a distinct connected account")
        due = slot.get("dueAt")
        if due is not None and not isinstance(due, str):
            raise ValueError("dueAt must include a date, time and offset")
        when = datetime.fromisoformat(due) if due is not None else None
        if when is not None and when.utcoffset() is None:
            raise ValueError("dueAt must include a date, time and offset")
        slots.append((account, accounts[account], when))
        used.add(account)
    return slots


def _clear_slots(conn: Connection, post_id: str, revision: object, *,
                 preserve_started: bool = False) -> tuple[int, list[Row], bool]:
    if type(revision) is not int:
        raise ValueError("revision is required")
    row = conn.execute("SELECT revision FROM media_calendar_posts WHERE id = ?", (post_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such composition", 404)
    if row["revision"] != revision:
        raise ServiceError("conflict", "the composition changed since it was read", 409)
    slots = conn.execute(_SLOT_ROWS + " WHERE s.post_id = ?", (post_id,)).fetchall()
    started = {s["account_id"] for s in slots if s["state"] in _LOCKED or s["draft_state"] == "sent"}
    if started and not preserve_started:
        raise ServiceError("conflict", "a delivery has already started or gone out", 409)
    removable = [s for s in slots if s["account_id"] not in started]
    draft_ids = {s["draft_id"] for s in removable}
    deliveries = conn.execute(
        """SELECT q.* FROM media_deliveries q
           JOIN media_calendar_slots s ON s.draft_id = q.draft_id
           WHERE s.post_id = ? ORDER BY s.rowid, q.revision""",
        (post_id,),
    ).fetchall()
    deliveries = [row for row in deliveries if row["draft_id"] in draft_ids]
    for row in deliveries:
        if hosted.can_withdraw(row):
            # Hide the old reservation from enqueue while this edit is staged.
            conn.execute("UPDATE media_deliveries SET state = 'cancelled' WHERE id = ?", (row["id"],))
    for slot in removable:
        conn.execute("DELETE FROM media_calendar_slots WHERE post_id = ? AND account_id = ?", (post_id, slot["account_id"]))
        draft_id = slot["draft_id"]
        if draft_id is None:
            continue
        conn.execute("DELETE FROM media_deliveries WHERE draft_id = ? AND state IN "
                     "('scheduled', 'deferred', 'hosted_pending') AND hosted_scope IS NULL", (draft_id,))
        if conn.execute("SELECT 1 FROM media_deliveries WHERE draft_id = ?", (draft_id,)).fetchone():
            conn.execute("UPDATE media_drafts SET state = 'skipped' WHERE id = ?", (draft_id,))
        else:
            conn.execute("DELETE FROM media_drafts WHERE id = ?", (draft_id,))
    return revision + 1, deliveries, bool(started)


def _outgoing_text(platform: Platform, text: str, link: str | None) -> str:
    return f"{text}\n\n{link}" if text and link and drafts.networks.rules_for(platform).caption_links else text


def save(store: MediaStore, post_id: str | None, body: dict, clock: Clock, *, launch_id: str | None = None) -> dict:
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    text, day, status = (body.get(key) for key in ("text", "date", "status"))
    if not isinstance(text, str) or not isinstance(day, str) or status not in ("draft", "scheduled"):
        raise ValueError("text, date and status are required")
    planned = date.fromisoformat(day)
    if day != planned.isoformat():
        raise ValueError("date must be an ISO calendar day")
    link = body.get("link", "")
    if not isinstance(link, str):
        raise ValueError("link must be text")
    link = link.strip()
    if link:
        url = urlsplit(link)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("link must be an HTTP or HTTPS URL")
    opening = body.get("opening")
    if opening is not None and (type(opening) is not int or opening < 0):
        raise ValueError("opening must be a non-negative index")
    unposted = body.get("unposted", False)
    if type(unposted) is not bool:
        raise ValueError("unposted must be true or false")
    details = _details(body)
    now = clock.now()
    stamp = now.isoformat()
    withdrawing = []
    with hosted.withdrawal_transaction(store, clock) as (conn, withdrawn):
        if launch_id is not None:
            from brindle.media.launches import can_add_slots

            launch = conn.execute("SELECT * FROM media_sources WHERE id = ? AND paused = 0", (launch_id,)).fetchone()
            if launch is None or not can_add_slots(store, launch, now):
                raise ServiceError("not_found", "No such launch", 404)
        slots = _requested_slots(conn, body.get("slots"))
        if not any(_platform_text(text, details, opening, platform.value) for platform in Platform):
            raise ValueError("write a post before saving it")
        scheduling = status == "scheduled"
        if post_id is not None:
            from brindle.media import made_launches

            # A launch's post approved while its hold is on waits, as a draft, until the hold lets it go.
            if made_launches.on_save(conn, post_id, scheduling, now):
                # Approved, and waiting for the hold. Something has to go out once it lets go: a network post or
                # the post's email.
                # (A queued email counts too: a hold switched on later takes it back out of the queue below.)
                if not slots and conn.execute(
                        "SELECT 1 FROM media_email_drafts WHERE post_id = ? AND (state = ? OR (state = ? AND "
                        "delivery_state = 'queued'))",
                        (post_id, DraftState.AWAITING_APPROVAL.value, DraftState.SCHEDULED.value)).fetchone() is None:
                    raise ValueError("connect an account before scheduling")
                status = "draft"
        if post_id is None:
            post_id, revision = uuid4().hex, 1
        else:
            revision, withdrawing, _ = _clear_slots(conn, post_id, body.get("revision"))
        # What a post was drafted from stays with it: a later save can add to it, never drop it.
        previous = conn.execute("SELECT * FROM media_calendar_posts WHERE id = ?", (post_id,)).fetchone()
        before = json.loads(previous["details_json"]) if previous else {}
        sources = tuple(dict.fromkeys((*before.get("sourceItemIds", ()), *details.get("sourceItemIds", ()))))
        # Drafting from an item that waits in Drafts is for one post: another window may have saved it first.
        if previous is None and unposted and any(conn.execute(
                f"SELECT 1 FROM media_source_items i WHERE i.id = ? AND {drafts.ITEM_USED}", (key,)).fetchone()
                for key in sources):
            raise ServiceError("conflict", "There is already a post, draft or email about this.", 409)
        if sources:
            details["sourceItemIds"] = list(sources)
            kept = (_outgoing(previous["text"], before, previous["opening"]) & _outgoing(text, details, opening)
                    if previous else set())
            details["sourceRules"] = _source_rules(store, sources, before.get("sourceRules", {}),
                                                   body.get("sourceRules", {}), kept, now)
        conn.execute(
            """INSERT INTO media_calendar_posts (id, revision, day, text, link, opening, details_json, updated_at, launch_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, day=excluded.day, text=excluded.text,
                 link=excluded.link, opening=excluded.opening, details_json=excluded.details_json, updated_at=excluded.updated_at""",
            (post_id, revision, day, text, link or None, opening, json.dumps(details), stamp, launch_id),
        )
        email = body.get("email")
        if status == "scheduled" and (required := tuple(details.get("sourceItemIds", ()))):
            # before the email or any slot is queued, so every refusal reads as the source's
            if any(source.rule_changed or not source.can_quote() for source in drafts.required_evidence(
                    store, required, now, rule_snapshots=details.get("sourceRules", {}))):
                raise SourceRefused("conflict", "The source this was drafted from no longer allows quoting it.", 409)
        if status == "scheduled" and email is not None:
            from brindle.media.batch import DraftConflict
            from brindle.media.email import delivery as email_delivery

            if not isinstance(email, dict) or not isinstance(email.get("id"), str) or type(email.get("revision")) is not int:
                raise ValueError("Give the email version and its revision")
            try:
                version = email_delivery._locked(store, email["id"], email["revision"])
                if version.post_id != post_id:
                    raise DraftConflict("This email belongs to a different post.")
                email_delivery.queue_version(store, version, now)
            except DraftConflict as exc:
                raise ServiceError("conflict", str(exc), 409) from None
        linked = conn.execute("SELECT * FROM media_email_drafts WHERE post_id = ? AND state != ?",
                              (post_id, DraftState.SKIPPED.value)).fetchone()
        queued_email = linked is not None and linked["state"] == DraftState.SCHEDULED.value and linked["delivery_state"] == "queued"
        if status == "scheduled" and not slots and email is None and not queued_email:
            raise ValueError("connect an account before scheduling")
        hosted_posting = settings.load(store).hosted_posting if scheduling else None
        for account, platform, requested in slots:
            draft_id = None
            target = Platform(platform)
            media, title = _attached(details, target)
            if scheduling:
                version = _platform_text(text, details, opening, platform)
                if not version:
                    raise ValueError("every scheduled account needs post text")
                published = _outgoing_text(target, version, link)
                problems = drafts.networks.media_problems(target, published, media, title)
                problems += drafts.networks.copy_problems(target, published, title)
                # copy drafted from a source is sent from here even with hosted posting on (``queue.local_only``)
                problems += files.refusal(target, media, hosted=hosted_posting and not sources, from_source=bool(sources))
                if problems:
                    # Never schedule what the network would refuse.
                    raise ValueError(" ".join(problems))
                if drafts._length(published, target) > drafts.platform_limit(target):
                    raise ValueError("post text exceeds the platform limit")
                thread = _thread(details, target)
            elif problems := drafts.networks.alt_text_problems(target, media):
                raise ValueError(" ".join(problems))
            if status == "scheduled":
                # A thread is handed to the person to send themselves; the queue does that for the kind.
                kind = "thread" if thread else "post"
                stored = "\n\n".join((published, *thread))
                draft_id = uuid4().hex
                conn.execute(
                    """INSERT INTO media_drafts
                           (id, account_id, platform, kind, text, stakes, state, revision, content_hash, created_at, updated_at,
                            media_json, title, source_item_ids_json, person_hash)
                       VALUES (?, ?, ?, ?, ?, 'low', 'approved', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (draft_id, account, platform, kind, stored, revision, drafts.content_hash(stored), stamp, stamp,
                     drafts._media_json(media), title or None, json.dumps(sources),
                     drafts.content_hash(stored) if sources else None),
                )
            # The slot row marks the draft as calendar copy, so it comes before anything that asks.
            conn.execute(
                "INSERT INTO media_calendar_slots (post_id, account_id, requested_at, draft_id) VALUES (?, ?, ?, ?)",
                (post_id, account, requested.astimezone(timezone.utc).isoformat() if requested else None, draft_id),
            )
            if draft_id:
                earliest = requested or datetime.combine(planned, time.min).astimezone()
                drafts.record_approval(store, draft_id, revision, stored)
                delivery = queue.enqueue(store, draft_id, now, earliest=earliest)
                if delivery is None and not thread:
                    raise ServiceError("conflict", "a matching post is already queued or sent", 409)
                # Refusing rolls the whole save back.
                if problems := queue.source_problems(store, queue._draft(conn, draft_id), now):
                    raise SourceRefused("conflict", " ".join(problems), 409)
        row = conn.execute("SELECT * FROM media_calendar_posts WHERE id = ?", (post_id,)).fetchone()
        result = _composition(row, conn.execute(_SLOT_ROWS + " WHERE s.post_id = ? ORDER BY s.rowid", (post_id,)).fetchall())
        if linked:
            from brindle.media.email import delivery as email_delivery
            from brindle.media.email import drafting as email_drafting
            from brindle.media.email.model import from_row as email_from_row, get as get_email

            version = email_from_row(linked)
            if queued_email:
                note = None
                if status == "draft":
                    note = "The post went back to Drafts, so the email needs approval again."
                elif email_drafting.post_changed(store, version):
                    note = "The post changed, so this email will not go out."
                if note:
                    email_delivery.reopen_queued(store, version, now, note)
                    version = get_email(store, version.id)
            result["email"] = email_delivery.project(store, version)
            if not slots and result["email"]["state"] == "scheduled":
                result["status"] = "scheduled"
        hosted.cancel_deliveries(store, withdrawing, clock, withdrawn=withdrawn)
        return result


def delete(store: MediaStore, post_id: str, revision: object, clock: Clock | None = None, *,
           preserve_started: bool = False) -> dict:
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    clock = clock or SystemClock()
    with hosted.withdrawal_transaction(store, clock) as (conn, withdrawn):
        next_revision, withdrawing, kept = _clear_slots(conn, post_id, revision, preserve_started=preserve_started)
        conn.execute(
            "UPDATE media_email_drafts SET state = ?, delivery_state = NULL, delivery_note = NULL, due_at = NULL, "
            "revision = revision + 1, updated_at = ? WHERE post_id = ? "
            "AND (state IN (?, ?) OR (state = ? AND delivery_state = 'queued'))",
            (DraftState.SKIPPED.value, clock.now().isoformat(), post_id,
             DraftState.AWAITING_APPROVAL.value, DraftState.EMBARGOED.value, DraftState.SCHEDULED.value),
        )
        if kept:
            conn.execute("UPDATE media_calendar_posts SET revision = ?, updated_at = ? WHERE id = ?",
                         (next_revision, clock.now().isoformat(), post_id))
        else:
            conn.execute("DELETE FROM media_calendar_posts WHERE id = ?", (post_id,))
        hosted.cancel_deliveries(store, withdrawing, clock, withdrawn=withdrawn)
    return {"kept" if kept else "removed": post_id}
