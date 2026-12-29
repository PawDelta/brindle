"""Project stored embargoes and move manually released drafts into the queue."""

from datetime import date, datetime, timedelta, timezone
import json
from sqlite3 import Row

from brindle.media import calendar, drafts, queue, rules, voice
from brindle.media.clock import Clock
from brindle.media.results import post_url
from brindle.media.sources import iso_time
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Platform, SourceItem, Visibility

_CHECK_EVERY = timedelta(minutes=10)
_POSTS = """
    SELECT DISTINCT d.*, a.handle, q.due_at, q.state AS delivery_state, q.permalink, q.dry_run
    FROM media_source_items i
    JOIN media_drafts d ON EXISTS (SELECT 1 FROM json_each(d.source_item_ids_json) WHERE value = i.id)
    JOIN media_accounts a ON a.id = d.account_id
    LEFT JOIN media_deliveries q ON q.draft_id = d.id AND q.revision = d.revision
    WHERE i.source_id = ? AND d.kind IN ('post', 'thread')
      AND NOT EXISTS (SELECT 1 FROM media_calendar_slots s WHERE s.draft_id = d.id)
"""


def _posts(store: MediaStore, source_id: str, upcoming_after: datetime | None) -> list[Row]:
    query, params = _POSTS, (source_id,)
    if upcoming_after is not None:
        query += " AND i.published_at > ?"
        params += (upcoming_after.astimezone(timezone.utc).isoformat(),)
    return store.conn.execute(query + " ORDER BY d.created_at, d.id", params).fetchall()


def _rule(row: Row) -> rules.QuoteRule | None:
    try:
        parsed = drafts._rule(row["rule_json"], Visibility(row["visibility"]))
    except (KeyError, TypeError, ValueError):
        return None
    return parsed if parsed.mode is rules.QuoteMode.AFTER_EVENT else None


def _date_info(store: MediaStore, source: Row, now: datetime) -> tuple[datetime, str] | None:
    row = store.conn.execute(
        """SELECT published_at, title, visibility FROM media_source_items
           WHERE source_id = ? AND published_at > ? ORDER BY published_at, id LIMIT 1""",
        (source["id"], now.astimezone(timezone.utc).isoformat()),
    ).fetchone()
    if row is not None and (at := iso_time(row["published_at"])) is not None:
        public = row["visibility"] == source["visibility"] == Visibility.PUBLIC.value
        return at, row["title"] if public else ""
    return None


def can_add_slots(store: MediaStore, source: Row, now: datetime) -> bool:
    return _rule(source) is not None or _date_info(store, source, now) is not None


def _rule_date(rule: rules.QuoteRule | None) -> date | None:
    if rule and rule.unlock and rule.unlock.kind is rules.EventKind.DATE:
        return rules._date(rule.unlock.ref)
    return None


def _compositions(store: MediaStore, source_id: str) -> list[Row]:
    return store.conn.execute(
        "SELECT * FROM media_calendar_posts WHERE launch_id = ? ORDER BY day, id", (source_id,),
    ).fetchall()


def _is_listed(now: datetime, rule: rules.QuoteRule | None, dated: tuple[datetime, str] | None,
               rows: list[Row], compositions: list[Row]) -> bool:
    # A story that only carries a future date is an offer on Today (made_launches.offers) until the person sets it
    # up; it is listed here once a source rule holds it or something has been written for it.
    day = _rule_date(rule)
    return bool(((rule or dated) and (rows or compositions)) or (day and day >= now.astimezone(timezone.utc).date()))


def _launch(store: MediaStore, source: Row, rows: list[Row], compositions: list[Row], rule: rules.QuoteRule | None,
            dated: tuple[datetime, str] | None, now: datetime, events: list[rules.Happened]) -> dict:
    source_id = source["id"]
    check = store.conn.execute(
        "SELECT * FROM media_launch_checks WHERE source_id = ?", (source_id,),
    ).fetchone()
    manual = rule is not None and check is not None and check["released_rule_json"] == source["rule_json"]
    item = SourceItem(source_id, "", "", "", None, None)
    unlock = rule.unlock if rule else None
    out = manual or (unlock is not None and rules._unlocked(unlock, item, events, now))
    day = _rule_date(rule) or (dated[0].astimezone().date() if dated else None)
    checked = datetime.fromisoformat(check["checked_at"]) if check else None
    next_check = datetime.fromisoformat(check["next_check_at"]) if check and check["next_check_at"] else now
    handles = {row["platform"]: row["handle"] for row in rows}
    posts = [_post(row, source["name"]) for row in rows]
    for composition in compositions:
        slots = store.conn.execute(calendar._SLOT_ROWS + " WHERE s.post_id = ? ORDER BY s.rowid",
                                   (composition["id"],)).fetchall()
        handles.update((slot["platform"], slot["handle"]) for slot in slots)
        posts.append(_composition_post(composition, slots, source["name"]))
    return {
        "id": source_id, "title": (dated[1] if dated else "") or source["name"],
        "dateLabel": f"{day:%A} {day.day} {day:%B}" if day else "",
        "pinnedBy": "", "pinnedOn": "", "rule": rule.text if rule else "",
        "handles": handles,
        "release": {
            "repo": source["name"], "tag": unlock.ref if unlock else "",
            "state": "out" if out else "waiting",
            "checkedAt": int(checked.timestamp() * 1000) if checked else None,
            "nextCheckAt": int(next_check.timestamp() * 1000),
        },
        "posts": posts,
    }


def _post(row: Row, name: str) -> dict:
    draft = drafts.from_row(row)
    status = {
        DraftState.EMBARGOED: "held", DraftState.SCHEDULED: "scheduled", DraftState.SENT: "sent",
    }.get(draft.state, "draft")
    if status == "sent" and row["dry_run"]:
        status = "previewed"
    when = datetime.fromisoformat(row["due_at"]).astimezone().strftime("%H:%M") if row["due_at"] else ""
    url = post_url(row["permalink"], row["dry_run"]) if row["delivery_state"] == "sent" else None
    return {
        "id": draft.id, "time": when, "title": draft.text.splitlines()[0] if draft.text else "",
        "body": draft.text, "kind": "thread" if draft.kind.value == "thread" else "text",
        "status": status, "from": name,
        "slots": [{"platform": row["platform"], "summary": row["handle"],
                   "length": drafts._length(draft.text, draft.platform), "limit": drafts.platform_limit(draft.platform),
                   **({"url": url} if url else {})}],
        "previews": [{"platform": row["platform"], "posts": [draft.text]}],
    }


def _composition_post(row: Row, slots: list[Row], name: str) -> dict:
    post = calendar._composition(row, slots)
    status = post["status"]
    if status == "sent" and calendar.previewed_only(slot.get("state") for slot in post["slots"]):
        status = "previewed"
    details = json.loads(row["details_json"])
    previews = []
    summaries = []
    for slot, shown in zip(slots, post["slots"]):
        platform = Platform(slot["platform"])
        text = calendar._platform_text(row["text"], details, row["opening"], platform.value)
        previews.append({"platform": platform.value, "posts": [text, *details.get("thread", [])]})
        summaries.append({"platform": platform.value, "summary": slot["handle"],
                          "length": drafts._length(text, platform), "limit": drafts.platform_limit(platform),
                          **({"url": shown["url"]} if "url" in shown else {})})
    return {
        "id": post["id"], "title": post["title"], "body": post["text"], "kind": post["kind"],
        **({"parts": post["parts"]} if "parts" in post else {}),
        "status": "draft" if status == "held" else status,
        "from": name, "slots": summaries, "previews": previews,
        "time": next((slot["time"] for slot in post["slots"] if slot["time"]), ""),
    }


def list_launches(store: MediaStore, clock: Clock) -> dict:
    if not store.switched_on() or not store.exists():
        return {"launches": []}
    now = clock.now()
    events = drafts._events(store)
    launches = []
    for source in store.conn.execute("SELECT * FROM media_sources WHERE paused = 0 ORDER BY created_at, id"):
        rule = _rule(source)
        dated = _date_info(store, source, now)
        if rule is None and dated is None:
            continue
        rows = _posts(store, source["id"], now if rule is None else None)
        compositions = _compositions(store, source["id"])
        if _is_listed(now, rule, dated, rows, compositions):
            launches.append(_launch(store, source, rows, compositions, rule, dated, now, events))
    return {"launches": launches}


def update(store: MediaStore, source_id: str, clock: Clock, *, release: bool = False) -> dict:
    if not store.switched_on():
        raise PermissionError("Media is off")
    if not store.exists():
        raise LookupError("No such launch")
    now = clock.now().astimezone(timezone.utc)
    with store.transaction() as conn:
        source = conn.execute("SELECT * FROM media_sources WHERE id = ? AND paused = 0", (source_id,)).fetchone()
        if source is None:
            raise LookupError("No such launch")
        rule = _rule(source)
        dated = _date_info(store, source, now)
        rows = _posts(store, source_id, now if rule is None else None)
        compositions = _compositions(store, source_id)
        if not _is_listed(now, rule, dated, rows, compositions):
            raise LookupError("No such launch")
        conn.execute(
            """INSERT INTO media_launch_checks (source_id, checked_at, next_check_at, released_rule_json)
               VALUES (?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET
               checked_at = excluded.checked_at, next_check_at = excluded.next_check_at,
               released_rule_json = COALESCE(excluded.released_rule_json, media_launch_checks.released_rule_json)""",
            (source_id, now.isoformat(), (now + _CHECK_EVERY).isoformat(), source["rule_json"] if release and rule else None),
        )
        if release and rule is not None:
            current_voice = voice.load(store)
            released_rule = (source_id, source["rule_json"])
            for row in rows:
                draft = drafts.from_row(row)
                if draft.state is not DraftState.EMBARGOED:
                    continue
                evidence = drafts.draft_evidence(store, draft, now, released_rule=released_rule)
                if len(evidence) != len(draft.source_item_ids) or any(
                    source.decision.outcome is not rules.Outcome.QUOTE for source in evidence
                ) or drafts.review(draft.text, draft.platform, current_voice, evidence, media=draft.media, title=draft.title,
                                   own=draft.own):
                    continue
                queue._set_draft_state(conn, draft.id, draft.revision, DraftState.APPROVED, now,
                                       expected=DraftState.EMBARGOED)
                drafts.record_approval(store, draft.id, draft.revision, draft.text, released_rule=released_rule)
                queue.enqueue(store, draft.id, clock.now())
            rows = _posts(store, source_id, None)
        return _launch(store, source, rows, compositions, rule, dated, now, drafts._events(store))
