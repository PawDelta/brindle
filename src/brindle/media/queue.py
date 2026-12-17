"""The publishing queue: approved drafts become deliveries, sent one at a
time per account, spaced out, outside quiet hours and under daily caps.

Caps count sends per account-local day and use the pilot start values.
The queue claims each delivery before the runner calls its adapter.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone
from enum import Enum
from sqlite3 import Connection, Row
from typing import Iterator
from uuid import uuid4
from zoneinfo import ZoneInfo

from brindle.media import settings
from brindle.media.adapters import Adapter, handoff
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Account, Draft, DraftKind, DraftState, Handoff, Platform, Receipt


class DeliveryState(str, Enum):
    SCHEDULED = "scheduled"
    DEFERRED = "deferred"             # over a cap or in quiet hours: due later
    SENDING = "sending"               # claimed; an attempt row exists before any network call
    SENT = "sent"
    BLOCKED = "blocked"               # revoked auth or permission: needs the person
    RECONCILE = "reconcile_required"  # unknown whether it went out: never sent again on its own


@dataclass(frozen=True)
class Cap:
    start: int        # per account-local day, at first
    ceiling: int      # never above this


@dataclass(frozen=True)
class Pacing:
    posts: Cap
    replies: Cap
    dms: Cap
    min_gap: timedelta = timedelta(minutes=45)      # between two sends on one account
    quiet_start: time = time(22, 0)                 # account-local
    quiet_end: time = time(7, 0)


# Pilot values (engineering review). LinkedIn has no DMs; its comments are
# sent one by one by the person.
PILOT: dict[Platform, Pacing] = {
    Platform.X: Pacing(posts=Cap(1, 3), replies=Cap(5, 15), dms=Cap(2, 5)),
    Platform.BLUESKY: Pacing(posts=Cap(1, 3), replies=Cap(10, 30), dms=Cap(3, 10)),
    Platform.LINKEDIN: Pacing(posts=Cap(1, 3), replies=Cap(0, 5), dms=Cap(0, 0)),
}


def cap_for(pacing: Pacing, kind: DraftKind) -> Cap:
    if kind is DraftKind.DM:
        return pacing.dms
    if kind is DraftKind.REPLY:
        return pacing.replies
    return pacing.posts


@dataclass(frozen=True)
class Delivery:
    id: str
    draft_id: str
    revision: int
    account_id: str
    kind: DraftKind
    due_at: datetime
    state: DeliveryState
    dry_run: bool = True
    account: Account | None = field(default=None, repr=False, compare=False)
    draft: Draft | None = field(default=None, repr=False, compare=False)


def schedule(store: MediaStore, draft_id: str, clock: Clock, *,
             pacing: dict[Platform, Pacing] | None = None) -> Delivery | None:
    """Queue an approved revision once. Return None for a handoff, duplicate or disabled Media."""
    if not store.switched_on():
        return None
    with _transaction(store) as conn:
        draft = _draft(conn, draft_id)
        existing = conn.execute(
            "SELECT * FROM media_deliveries WHERE draft_id = ? AND revision = ?",
            (draft.id, draft.revision),
        ).fetchone()
        if existing is not None:
            return _delivery(existing)
        if draft.state is DraftState.YOU_SEND:
            return None
        if draft.state is not DraftState.APPROVED:
            raise ValueError("Only approved drafts can be scheduled")
        account, zone = _account(conn, draft)
        now = clock.now()
        if handoff(draft) is Handoff.YOU_SEND:
            _set_draft_state(conn, draft.id, draft.revision, DraftState.YOU_SEND, now)
            return None
        dry_run = account.dry_run or settings.load(store).dry_run
        if _duplicate(conn, draft, dry_run):
            _set_draft_state(conn, draft.id, draft.revision, DraftState.SKIPPED, now)
            return None
        policy = (pacing or {}).get(account.platform, PILOT[account.platform])
        local_now = now.astimezone(zone) if zone is not None else now
        due_at = _next_slot(conn, draft, policy, local_now, reserve=True)
        state = DeliveryState.SCHEDULED if due_at == now.astimezone(timezone.utc) else DeliveryState.DEFERRED
        delivery = Delivery(uuid4().hex, draft.id, draft.revision, account.id, draft.kind,
                            due_at or now, state, dry_run)
        conn.execute(
            """INSERT INTO media_deliveries
               (id, draft_id, revision, account_id, kind, due_at, state, dry_run, text,
                pacing_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (delivery.id, draft.id, draft.revision, account.id, draft.kind.value,
             _stamp(delivery.due_at), state.value, dry_run, draft.text,
             _encode_pacing(policy), _stamp(now)),
        )
        _set_draft_state(conn, draft.id, draft.revision, DraftState.SCHEDULED, now)
        return delivery


def due(store: MediaStore, clock: Clock) -> list[Delivery]:
    """Claim eligible deliveries oldest first, at most one per unpaused account.

    A claim may have reached the platform if the process stops before recording
    the receipt. Leave it in place for reconciliation.
    """
    return _claim_due(store, clock)


def record(store: MediaStore, delivery_id: str, receipt: Receipt, clock: Clock) -> None:
    """Record the result of a claim, including simulated sends and uncertain writes."""
    if not store.switched_on() or not store.exists():
        return
    with _transaction(store) as conn:
        row = conn.execute(
            """SELECT q.*, a.platform FROM media_deliveries q
               JOIN media_accounts a ON a.id = q.account_id WHERE q.id = ?""",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Unknown delivery")
        if (receipt.platform.value, receipt.draft_id, receipt.revision) != (
            row["platform"], row["draft_id"], row["revision"]
        ) or (row["dry_run"] and not receipt.dry_run):
            raise ValueError("Receipt does not match delivery")
        if row["state"] != DeliveryState.SENDING.value:
            return
        now = clock.now()
        if "blocked" in receipt.problems or "you_send" in receipt.problems:
            state = DeliveryState.BLOCKED
        elif receipt.problems or (not receipt.dry_run and not receipt.remote_id):
            state = DeliveryState.RECONCILE
        else:
            state = DeliveryState.SENT
            _set_draft_state(conn, receipt.draft_id, receipt.revision, DraftState.SENT, now,
                             expected=DraftState.SCHEDULED)
        conn.execute(
            """UPDATE media_deliveries
               SET state = ?, remote_id = ?, permalink = ?, sent_at = ?, dry_run = ? WHERE id = ?""",
            (state.value, receipt.remote_id, receipt.permalink,
             _stamp(receipt.sent_at or now) if state is DeliveryState.SENT else None,
             receipt.dry_run, delivery_id),
        )


def send_due(store: MediaStore, clock: Clock, adapters: Mapping[str, Adapter]) -> list[Receipt]:
    """Dispatch one delivery per configured account using its account-bound adapter."""
    receipts = []
    remaining = set(adapters)
    while remaining:
        claims = _claim_due(store, clock, remaining)
        if not claims:
            break
        delivery = claims[0]
        remaining.remove(delivery.account_id)
        assert delivery.account is not None and delivery.draft is not None
        try:
            receipt = adapters[delivery.account_id].send(delivery.account, delivery.draft, clock)
        except Exception:
            receipt = Receipt(delivery.account.platform, delivery.draft_id, delivery.revision,
                              delivery.dry_run, problems=("reconcile_required",))
        record(store, delivery.id, receipt, clock)
        receipts.append(receipt)
    return receipts


@contextmanager
def _transaction(store: MediaStore) -> Iterator[Connection]:
    with store.queue_lock:
        conn = store.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _draft(conn: Connection, draft_id: str) -> Draft:
    row = conn.execute("SELECT * FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown draft")
    return Draft(row["id"], row["account_id"], Platform(row["platform"]), DraftKind(row["kind"]),
                 row["text"], state=DraftState(row["state"]), revision=row["revision"],
                 target=row["target"], warm=bool(row["warm"]))


def _account(conn: Connection, draft: Draft) -> tuple[Account, ZoneInfo | None]:
    row = conn.execute("SELECT * FROM media_accounts WHERE id = ?", (draft.account_id,)).fetchone()
    if row is None or row["platform"] != draft.platform.value:
        raise ValueError("Draft and account must have the same platform")
    account = Account(row["id"], draft.platform, row["handle"], bool(row["dry_run"]), bool(row["paused"]))
    return account, ZoneInfo(row["timezone"]) if row["timezone"] else None


def _delivery(row: Row) -> Delivery:
    return Delivery(row["id"], row["draft_id"], row["revision"], row["account_id"],
                    DraftKind(row["kind"]), datetime.fromisoformat(row["due_at"]),
                    DeliveryState(row["state"]), bool(row["dry_run"]))


def _set_draft_state(conn: Connection, draft_id: str, revision: int,
                     state: DraftState, now: datetime, *, expected=DraftState.APPROVED) -> None:
    conn.execute(
        "UPDATE media_drafts SET state = ?, updated_at = ? WHERE id = ? AND revision = ? AND state = ?",
        (state.value, _stamp(now), draft_id, revision, expected.value),
    )


def _encode_pacing(policy: Pacing) -> str:
    return json.dumps({
        "posts": vars(policy.posts), "replies": vars(policy.replies), "dms": vars(policy.dms),
        "min_gap": policy.min_gap.total_seconds(), "quiet_start": policy.quiet_start.isoformat(),
        "quiet_end": policy.quiet_end.isoformat(),
    })


def _decode_pacing(value: str | None, platform: Platform) -> Pacing:
    if value is None:
        return PILOT[platform]
    policy = json.loads(value)
    return Pacing(Cap(**policy["posts"]), Cap(**policy["replies"]), Cap(**policy["dms"]),
                  timedelta(seconds=policy["min_gap"]), time.fromisoformat(policy["quiet_start"]),
                  time.fromisoformat(policy["quiet_end"]))


def _duplicate(conn: Connection, draft: Draft, dry_run: bool, *, claimed: bool = False) -> bool:
    return conn.execute(
        """SELECT 1 FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id
           WHERE q.account_id = ? AND q.dry_run = ? AND COALESCE(q.text, d.text) = ?
             AND (q.draft_id != ? OR q.revision != ?)
             AND (q.state IN ('sending', 'sent', 'reconcile_required')
                  OR (? AND q.state IN ('scheduled', 'deferred')
                      AND d.revision = q.revision AND d.state = 'scheduled'))
           LIMIT 1""",
        (draft.account_id, dry_run, draft.text, draft.id, draft.revision, not claimed),
    ).fetchone() is not None


def _outside_quiet(value: datetime, policy: Pacing) -> datetime:
    start, end = policy.quiet_start, policy.quiet_end
    local = value.timetz().replace(tzinfo=None)
    day = value.date()
    if start > end:
        if end <= local < start:
            return value
        if local >= start:
            day += timedelta(days=1)
    elif not start <= local < end:
        return value
    boundary = datetime.combine(day, end, value.tzinfo)
    # Use the later instant for both repeated and skipped local times.
    return max(boundary.astimezone(timezone.utc), boundary.replace(fold=1).astimezone(timezone.utc))


def _next_slot(conn: Connection, draft: Draft, policy: Pacing, now: datetime, *,
               reserve: bool = False) -> datetime | None:
    cap = cap_for(policy, draft.kind)
    limit = min(cap.start, cap.ceiling)
    if limit <= 0:
        return None
    rows = conn.execute(
        """SELECT q.kind, COALESCE(q.sent_at, q.due_at) AS at
           FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id
           WHERE q.account_id = ?
             AND (q.state = 'sent' OR (? AND q.state IN ('sending', 'scheduled', 'deferred')
                 AND d.revision = q.revision AND d.state = 'scheduled'))""",
        (draft.account_id, reserve),
    )
    bucket = _cap_kind(draft.kind)
    timeline = [(_cap_kind(DraftKind(row["kind"])), datetime.fromisoformat(row["at"]))
                for row in rows]
    candidate = now
    while True:
        candidate = _outside_quiet(candidate, policy).astimezone(timezone.utc).astimezone(now.tzinfo)
        day = candidate.date()
        count = sum(1 for kind, at in timeline if kind is bucket and at.astimezone(now.tzinfo).date() == day)
        if count >= limit:
            candidate = datetime.combine(day + timedelta(days=1), time.min, now.tzinfo)
            continue
        instant = candidate.astimezone(timezone.utc)
        conflicts = [at for _, at in timeline if abs(instant - at) < policy.min_gap]
        if not conflicts:
            return instant
        candidate = (max(conflicts) + policy.min_gap).astimezone(now.tzinfo)


def _cap_kind(kind: DraftKind) -> DraftKind:
    return DraftKind.POST if kind is DraftKind.THREAD else kind


def _claim_due(store: MediaStore, clock: Clock, accounts: set[str] | None = None) -> list[Delivery]:
    if not store.switched_on() or not store.exists():
        return []
    now = clock.now()
    claimed = []
    with _transaction(store) as conn:
        global_dry_run = settings.load(store).dry_run
        rows = conn.execute(
            """SELECT q.* FROM media_deliveries q JOIN media_accounts a ON a.id = q.account_id
               WHERE q.state IN ('scheduled', 'deferred') AND julianday(q.due_at) <= julianday(?)
                 AND a.paused = 0 AND NOT EXISTS (
                     SELECT 1 FROM media_deliveries active WHERE active.account_id = q.account_id
                       AND active.state IN ('sending', 'reconcile_required'))
               ORDER BY julianday(q.due_at), q.created_at, q.rowid""",
            (_stamp(now),),
        ).fetchall()
        seen = set()
        for row in rows:
            if row["account_id"] in seen or (accounts is not None and row["account_id"] not in accounts):
                continue
            delivery = _claim(conn, row, now, global_dry_run)
            if delivery is not None:
                claimed.append(delivery)
                seen.add(delivery.account_id)
                if accounts is not None:
                    break
    return claimed


def _claim(conn: Connection, row: Row, now: datetime, global_dry_run: bool) -> Delivery | None:
    draft = _draft(conn, row["draft_id"])
    account, zone = _account(conn, draft)
    dry_run = bool(row["dry_run"]) or account.dry_run or global_dry_run
    stale = (draft.revision != row["revision"] or draft.account_id != row["account_id"]
             or draft.kind.value != row["kind"] or draft.state is not DraftState.SCHEDULED
             or (row["text"] is not None and draft.text != row["text"]))
    manual = handoff(draft) is Handoff.YOU_SEND
    duplicate = not stale and _duplicate(conn, draft, dry_run, claimed=True)
    if stale or manual or duplicate:
        conn.execute("UPDATE media_deliveries SET state = 'blocked' WHERE id = ?", (row["id"],))
        if not stale:
            state = DraftState.YOU_SEND if manual else DraftState.SKIPPED
            _set_draft_state(conn, draft.id, draft.revision, state, now, expected=DraftState.SCHEDULED)
        return None
    policy = _decode_pacing(row["pacing_json"], account.platform)
    local_now = now.astimezone(zone) if zone is not None else now
    due_at = _next_slot(conn, draft, policy, local_now)
    if due_at is None or due_at > now.astimezone(timezone.utc):
        conn.execute("UPDATE media_deliveries SET state = 'deferred', due_at = ? WHERE id = ?",
                     (_stamp(due_at or now), row["id"]))
        return None
    conn.execute("UPDATE media_deliveries SET state = 'sending', dry_run = ?, text = ? WHERE id = ?",
                 (dry_run, draft.text, row["id"]))
    return replace(_delivery(row), state=DeliveryState.SENDING, dry_run=dry_run,
                   account=replace(account, dry_run=dry_run), draft=draft)
