"""Catch-up report for the most recent interruption of the local Media pass."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from sqlite3 import Row

from brindle.media import batch, calendar, drafts, settings, voice
from brindle.media.agent import active_accounts
from brindle.media.clock import Clock
from brindle.media.sources import iso_time
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind, Platform, SourceItem
from brindle.service.errors import ServiceError

HEARTBEAT_EVERY = timedelta(minutes=5)
_HEARTBEAT = "missed_last_alive"
_GAP = "missed_gap"
_DISMISSED = "missed_dismissed_gap"
_INTEREST = "hosted_drafting_interest"
_HOUR = timedelta(hours=1)
_RELEASE_CLOCK = timedelta(hours=2)


@dataclass(frozen=True)
class Gap:
    start: datetime
    end: datetime

    @property
    def id(self) -> str:
        return self.end.isoformat()

    def missed(self, at: datetime, window: timedelta = timedelta()) -> bool:
        return self.end - self.start > window and self.start < at + window <= self.end


@dataclass(frozen=True)
class Event:
    kind: str
    at: datetime
    line: str
    row: Row
    needs_draft: bool


def heartbeat(store: MediaStore, clock: Clock) -> bool:
    """Use the existing pass cadence, allowing one missed tick before recording a gap."""
    if not store.switched_on() or not store.exists():
        return False
    now = clock.now().astimezone(timezone.utc)
    with store.transaction():
        last = iso_time(store.read_setting(_HEARTBEAT))
        store.write_setting(_HEARTBEAT, now.isoformat())
        if last is None or now - last <= 2 * HEARTBEAT_EVERY:
            return False
        store.write_setting(_GAP, json.dumps([last.isoformat(), now.isoformat()]))
        return True


def _gap(store: MediaStore) -> Gap | None:
    if not store.switched_on() or not store.exists():
        return None
    raw = store.read_setting(_GAP)
    if raw is None:
        return None
    gap = Gap(*(datetime.fromisoformat(value) for value in json.loads(raw)))
    return gap if gap.id != store.read_setting(_DISMISSED) else None


def _clock(at: datetime) -> str:
    return at.astimezone().strftime("%H:%M")


def _slots(store: MediaStore, gap: Gap) -> list[Event]:
    rows = store.conn.execute(
        """SELECT p.*, s.account_id, s.requested_at, s.draft_id, a.platform, a.paused, launch.name AS launch_name
           FROM media_calendar_slots s JOIN media_calendar_posts p ON p.id = s.post_id
           JOIN media_accounts a ON a.id = s.account_id
           JOIN media_sources launch ON launch.id = p.launch_id AND launch.paused = 0
           WHERE julianday(s.requested_at) > julianday(?) AND julianday(s.requested_at) <= julianday(?)
           AND julianday(p.updated_at) <= julianday(s.requested_at)
           AND NOT EXISTS (SELECT 1 FROM media_deliveries q WHERE q.draft_id = s.draft_id
                           AND julianday(q.created_at) <= julianday(s.requested_at))""",
        (gap.start.isoformat(), gap.id),
    )
    return [Event("launch", at, f"{row['launch_name']}'s {_clock(at)} launch slot went by with nothing queued", row,
                  row["draft_id"] is None and not row["paused"])
            for row in rows if (at := iso_time(row["requested_at"])) and gap.missed(at)]


def _replies(store: MediaStore, gap: Gap) -> list[Event]:
    events = []
    threshold = settings.load(store).large_account_followers
    for row in store.conn.execute(
        """SELECT t.*, a.platform, a.paused, d.state AS draft_state, d.updated_at AS draft_updated
           FROM media_outreach_targets t JOIN media_accounts a ON a.id = t.account_id
           LEFT JOIN media_drafts d ON d.id = t.draft_id AND d.account_id = t.account_id
           WHERE EXISTS (SELECT 1 FROM json_each(t.channels_json) WHERE value = 'replies')"""
    ):
        details = json.loads(row["details_json"])
        # A listener can supply the platform timestamp and its classification in target details.
        published = details.get("publishedAt")
        at = (iso_time(published) if isinstance(published, str) else None) or iso_time(row["discovered_at"])
        if not at or not gap.missed(at, _HOUR):
            continue
        resolved = iso_time(row["resolved_at"])
        draft_updated = iso_time(row["draft_updated"])
        if ((resolved and resolved <= at + _HOUR and row["disposition"] in ("sent", "skipped"))
                or (draft_updated and draft_updated <= at + _HOUR and row["draft_state"] in ("sent", "skipped"))):
            continue
        name = details.get("name") or row["handle"]
        needs_draft = row["draft_id"] is None and not row["disposition"] and not row["paused"]
        followers = details.get("followers")
        if details.get("kind") in ("question", "complaint") or "?" in row["text"]:
            events.append(Event("question", at, f"{name} asked at {_clock(at)} and waited over an hour", row, needs_draft))
        elif type(followers) is int and followers >= threshold:
            events.append(Event("mention", at, f"{name} mentioned you at {_clock(at)} and waited over an hour", row, needs_draft))
    return events


def _releases(store: MediaStore, gap: Gap) -> list[Event]:
    if gap.end - gap.start <= _RELEASE_CLOCK:
        return []
    rows = store.conn.execute(
        """SELECT i.*, s.name AS source_name,
                  EXISTS (SELECT 1 FROM media_drafts d JOIN json_each(d.source_item_ids_json) j
                          WHERE j.value = i.id AND d.kind IN ('post', 'thread') AND d.state != 'skipped') AS has_draft
           FROM media_source_items i JOIN media_sources s ON s.id = i.source_id
           WHERE i.kind = 'release' AND i.visibility = 'public' AND s.visibility = 'public' AND s.paused = 0
           AND julianday(i.published_at) > julianday(?) AND julianday(i.published_at) <= julianday(?)
           AND NOT EXISTS (
               SELECT 1 FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id
               JOIN json_each(d.source_item_ids_json) j ON j.value = i.id
               WHERE q.kind IN ('post', 'thread') AND q.state = 'sent' AND q.dry_run = 0
               AND julianday(q.sent_at) <= julianday(i.published_at, ?))""",
        ((gap.start - _RELEASE_CLOCK).isoformat(), (gap.end - _RELEASE_CLOCK).isoformat(),
         f"+{int(_RELEASE_CLOCK.total_seconds())} seconds"),
    )
    return [Event("release", at, f"{row['source_name']} {row['external_id']} shipped at {_clock(at)} with no post within two hours",
                  row, not row["has_draft"])
            for row in rows if (at := iso_time(row["published_at"])) and gap.missed(at, _RELEASE_CLOCK)]


def _events(store: MediaStore, gap: Gap) -> list[Event]:
    replies = _replies(store, gap)
    groups = (_slots(store, gap), [e for e in replies if e.kind == "question"],
              _releases(store, gap), [e for e in replies if e.kind == "mention"])
    return [event for group in groups for event in sorted(group, key=lambda e: (e.at, e.row["id"]))]


def report(store: MediaStore) -> dict:
    gap = _gap(store)
    if not gap or not (events := _events(store, gap)):
        return {"report": None}
    return {"report": {
        "id": gap.id, "start": gap.start.isoformat(), "end": gap.id,
        "events": [{"kind": e.kind, "time": e.at.isoformat(), "line": e.line} for e in events],
        "canDraft": any(e.needs_draft for e in events),
        "interested": store.read_setting(_INTEREST) is not None,
    }}


def dismiss(store: MediaStore, gap_id: str) -> None:
    if store.switched_on() and store.exists():
        with store.transaction():
            if (gap := _gap(store)) and gap.id == gap_id:
                store.write_setting(_DISMISSED, gap_id)


def notify_interest(store: MediaStore, clock: Clock) -> None:
    if not store.switched_on() or not store.exists():
        raise ServiceError("conflict", "Media is unavailable", 409)
    store.conn.execute("INSERT OR IGNORE INTO media_settings (key, value) VALUES (?, ?)",
                       (_INTEREST, clock.now().isoformat()))


def hosted_interest(store: MediaStore) -> str | None:
    if store.switched_on() and store.exists():
        return store.read_setting(_INTEREST)
    return None


def draft_now(store: MediaStore, gap_id: str, clock: Clock, writer: drafts.DraftWriter) -> dict:
    gap = _gap(store)
    if gap is None or gap.id != gap_id:
        raise ServiceError("conflict", "The Media report has changed", 409)
    accounts = active_accounts(store)
    by_id = {account.id: account for account in accounts}
    current_voice = voice.load(store)
    count = 0
    for event in _events(store, gap):
        if not event.needs_draft or not store.switched_on():
            continue
        row = event.row
        if event.kind == "release":
            item = SourceItem(row["source_id"], row["external_id"], row["title"], row["text"],
                              row["link"], event.at, kind="release")
            count += len(drafts.write_drafts(store, items=[item], accounts=accounts,
                                            voice=current_voice, writer=writer, clock=clock))
        elif (account := by_id.get(row["account_id"])) is not None:
            if event.kind == "launch":
                text = calendar._platform_text(row["text"], json.loads(row["details_json"]), row["opening"], row["platform"])
                text = calendar._outgoing_text(account.platform, text, row["link"])
            else:
                context = SourceItem("", "", "", row["text"], None, event.at)
                output = writer.write(drafts.WriterInput(account, DraftKind.REPLY, current_voice, (), (context,),
                                                        drafts.platform_limit(account.platform)))
                text = output.text if output else ""
            if drafts.fits_platform(text, account.platform):
                count += _save_draft(store, event, text, clock.now())
    if count:
        batch.build_daily_batch(store, clock)
    return {"drafted": count, **report(store)}


def _save_draft(store: MediaStore, event: Event, text: str, now: datetime) -> int:
    row = event.row
    launch = event.kind == "launch"
    kind = DraftKind.POST if launch else DraftKind.REPLY
    platform = Platform(row["platform"])
    draft_id = drafts.content_hash(json.dumps((event.kind, row["id"], row["account_id"])))
    if drafts.networks.media_problems(platform, text):
        return 0
    with store.transaction() as conn:
        if not store.switched_on():
            return 0
        stamp = now.isoformat()
        sources = json.loads(row["details_json"]).get("sourceItemIds", []) if launch else []
        changed = conn.execute(
            """INSERT INTO media_drafts (id, account_id, platform, kind, text, stakes, state,
                   content_hash, target, created_at, updated_at, source_item_ids_json, person_hash)
               SELECT ?, id, platform, ?, ?, 'high', 'awaiting_approval', ?, ?, ?, ?, ?, ?
               FROM media_accounts WHERE id = ? AND paused = 0 ON CONFLICT(id) DO NOTHING""",
            (draft_id, kind.value, text, drafts.content_hash(text), None if launch else row["external_id"],
             stamp, stamp, json.dumps(sources), drafts.content_hash(text) if sources else None, row["account_id"]),
        ).rowcount
        if not changed:
            return 0
        if launch:
            attached = conn.execute(
                """UPDATE media_calendar_slots SET draft_id = ? WHERE post_id = ? AND account_id = ?
                   AND draft_id IS NULL AND EXISTS (SELECT 1 FROM media_calendar_posts WHERE id = ? AND revision = ?)""",
                (draft_id, row["id"], row["account_id"], row["id"], row["revision"]),
            ).rowcount
        else:
            attached = conn.execute(
                """UPDATE media_outreach_targets SET draft_id = ? WHERE id = ? AND account_id = ?
                   AND draft_id IS NULL AND disposition IS NULL AND text = ?""",
                (draft_id, row["id"], row["account_id"], row["text"]),
            ).rowcount
        if not attached:
            conn.execute("DELETE FROM media_drafts WHERE id = ?", (draft_id,))
        return attached
