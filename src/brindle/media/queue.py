"""The publishing queue: approved drafts become deliveries, sent one at a
time per account, spaced out, outside quiet hours and under daily caps.

Caps count sends per account-local day and use the pilot start values.
The queue claims each delivery before the runner calls its adapter.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone
from enum import Enum
from hashlib import sha256
from sqlite3 import Connection, Row
from uuid import uuid4
from zoneinfo import ZoneInfo

from brindle.media import drafts, settings, voice
from brindle.media.adapters import SIGN_IN_REQUIRED, Adapter, handoff
from brindle.media.clock import Clock
from brindle.media.drafts import media_from_json
from brindle.media.store import MediaStore
from brindle.media.types import Account, Draft, DraftKind, DraftState, Handoff, Platform, Receipt


class DeliveryState(str, Enum):
    SCHEDULED = "scheduled"
    DEFERRED = "deferred"             # over a cap or in quiet hours: due later
    HOSTED_PENDING = "hosted_pending" # approved for server delivery, awaiting handoff
    HOSTED = "hosted"                 # accepted by the server; only receipts settle it
    SENDING = "sending"               # claimed; an attempt row exists before any network call
    PENDING = "pending"               # the network accepted it and is still processing: resumed, never re-sent
    SENT = "sent"
    BLOCKED = "blocked"               # revoked auth or permission: needs the person
    CANCELLED = "cancelled"           # a hosted post was withdrawn or confirmed missing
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
    # Post-only networks: replies and DMs go to the person.
    Platform.INSTAGRAM: Pacing(posts=Cap(1, 2), replies=Cap(0, 0), dms=Cap(0, 0)),
    Platform.FACEBOOK: Pacing(posts=Cap(1, 3), replies=Cap(0, 0), dms=Cap(0, 0)),
    Platform.YOUTUBE: Pacing(posts=Cap(1, 1), replies=Cap(0, 0), dms=Cap(0, 0)),
    Platform.TIKTOK: Pacing(posts=Cap(1, 2), replies=Cap(0, 0), dms=Cap(0, 0)),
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


# Review begins its approval and enqueue in this transaction.
_transaction = MediaStore.transaction


def schedule(store: MediaStore, draft_id: str, clock: Clock, *,
             pacing: dict[Platform, Pacing] | None = None,
             connection: Connection | None = None,
             earliest: datetime | None = None) -> Delivery | None:
    """Queue an approved revision once, optionally inside the caller's queue transaction."""
    if not store.switched_on():
        return None
    if connection is not None:
        if connection is not store.conn or not connection.in_transaction:
            raise ValueError("Scheduling requires the store's active transaction")
        return enqueue(store, draft_id, clock.now(), pacing=pacing, earliest=earliest)
    with store.transaction():
        return enqueue(store, draft_id, clock.now(), pacing=pacing, earliest=earliest)


def local_only(conn: Connection, draft: Draft) -> bool:
    """Calendar copy drafted from a source. The hosted service publishes without asking, so it is sent from here,
    where the source's rule is checked at the due time."""
    return bool(draft.source_item_ids) and conn.execute(
        "SELECT 1 FROM media_calendar_slots WHERE draft_id = ?", (draft.id,),
    ).fetchone() is not None


def enqueue(store: MediaStore, draft_id: str, now: datetime, *, earliest: datetime | None = None,
            pacing: dict[Platform, Pacing] | None = None) -> Delivery | None:
    """Queue within the caller's write transaction, optionally reserving a future slot."""
    if not store.switched_on():
        return None
    conn = store.conn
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
    if handoff(draft) is Handoff.YOU_SEND:
        _set_draft_state(conn, draft.id, draft.revision, DraftState.YOU_SEND, now)
        return None
    prefs = settings.load(store)
    dry_run = account.dry_run or prefs.dry_run
    if _duplicate(conn, draft, dry_run):
        _set_draft_state(conn, draft.id, draft.revision, DraftState.SKIPPED, now)
        return None
    if earliest is None:
        from brindle.media.batch import draft_plan

        if planned_at := draft_plan(store, draft.id).get("at"):
            if prefs.hosted_posting or conn.execute(
                """SELECT 1 FROM media_deliveries WHERE draft_id = ? AND revision < ?
                   AND state = 'cancelled' AND hosted_scope IS NOT NULL LIMIT 1""",
                (draft.id, draft.revision),
            ).fetchone():
                earliest = datetime.fromisoformat(planned_at)
    policy = (pacing or {}).get(account.platform, PILOT[account.platform])
    start = max(now, earliest) if earliest is not None else now
    local_now = start.astimezone(zone or now.tzinfo)
    due_at = _next_slot(conn, draft, policy, local_now, reserve=True)
    state = DeliveryState.SCHEDULED if due_at == start.astimezone(timezone.utc) else DeliveryState.DEFERRED
    approval = conn.execute(
        "SELECT id FROM media_post_approvals WHERE draft_id = ? AND revision = ? ORDER BY rowid DESC LIMIT 1",
        (draft.id, draft.revision),
    ).fetchone()
    approval_id = approval["id"] if approval else None
    delivery_id = uuid4().hex
    if prefs.hosted_posting and not dry_run and approval_id and not local_only(conn, draft):
        state = DeliveryState.HOSTED_PENDING
        delivery_id = sha256(json.dumps([draft.id, draft.revision, approval_id]).encode()).hexdigest()
    delivery = Delivery(delivery_id, draft.id, draft.revision, account.id, draft.kind,
                        due_at or now, state, dry_run)
    # The draft row still says when it was approved: scheduling (just below) overwrites that, and the runner may
    # schedule long after the approval.
    approved_at = conn.execute("SELECT updated_at FROM media_drafts WHERE id = ?", (draft.id,)).fetchone()[0]
    conn.execute(
        """INSERT INTO media_deliveries
           (id, draft_id, revision, account_id, kind, due_at, state, dry_run, text,
            pacing_json, created_at, approved_at, approval_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (delivery.id, draft.id, draft.revision, account.id, draft.kind.value,
         _stamp(delivery.due_at), state.value, dry_run, draft.text,
         _encode_pacing(policy), _stamp(now), approved_at, approval_id),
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
    # The switch stops new sends. A send already in flight still needs its receipt.
    if not store.exists():
        return
    with store.transaction() as conn:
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
        _record(conn, row, receipt, clock.now())


def _record(conn: Connection, row: Row, receipt: Receipt, now: datetime, *,
            confirmed_link: bool = False) -> None:
    needs_sign_in = SIGN_IN_REQUIRED in receipt.problems and not receipt.dry_run
    pending = receipt.pending
    if needs_sign_in:
        paused = conn.execute("UPDATE media_accounts SET paused = 1 WHERE id = ? AND paused = 0 AND disconnected = 0",
                              (row["account_id"],))
        if paused.rowcount:
            conn.execute(
                """INSERT OR REPLACE INTO media_pauses (account_id, kind, reason, paused_at)
                   VALUES (?, 'sign-in', 'The network rejected this account’s sign-in.', ?)""",
                (row["account_id"], _stamp(now)),
            )
        # A rejected status check cannot tell us whether an accepted post went out.
        pending = row["pending_json"]
        state = DeliveryState.RECONCILE if pending else DeliveryState.BLOCKED
    elif "blocked" in receipt.problems or "you_send" in receipt.problems:
        state = DeliveryState.BLOCKED
    elif receipt.pending and not receipt.problems and not receipt.dry_run:
        state = DeliveryState.PENDING
    elif receipt.problems or (not receipt.dry_run and not (receipt.remote_id or confirmed_link)):
        state = DeliveryState.RECONCILE
    else:
        state = DeliveryState.SENT
        _set_draft_state(conn, receipt.draft_id, receipt.revision, DraftState.SENT, now,
                         expected=DraftState.SCHEDULED)
    conn.execute(
        """UPDATE media_deliveries
           SET state = ?, remote_id = ?, permalink = ?, sent_at = ?, blocked_at = ?, dry_run = ?, pending_json = ?
           WHERE id = ?""",
        (state.value, receipt.remote_id, receipt.permalink,
         _stamp(receipt.sent_at or now) if state is DeliveryState.SENT else None,
         _stamp(now) if state is DeliveryState.BLOCKED else None,
         receipt.dry_run, pending if state in (DeliveryState.PENDING, DeliveryState.RECONCILE) else None,
         row["id"]),
    )
    if state is DeliveryState.SENT and not receipt.dry_run:
        from brindle.media.learner import snapshot_sent_choices

        snapshot_sent_choices(conn, row["id"])


def resume_pending(store: MediaStore, clock: Clock, adapters: Mapping[str, Adapter]) -> list[Receipt]:
    """Move deliveries the network is still processing forward, once each per pass.

    A delivery whose status could not be confirmed in time (reconcile_required
    with its provider id kept) is asked again too, so a confirmed result frees
    the account without sending anything a second time.

    Each is claimed (pending -> sending) before the adapter runs, so a second
    pass cannot resume the same one and a crash mid-publish is left for
    reconciliation instead of publishing twice.
    """
    if not store.switched_on() or not store.exists():
        return []
    receipts = []
    for row in store.conn.execute(
        """SELECT q.id FROM media_deliveries q JOIN media_accounts a ON a.id = q.account_id
           WHERE q.state IN ('pending', 'reconcile_required') AND q.pending_json IS NOT NULL AND a.paused = 0
           ORDER BY julianday(q.created_at), q.rowid"""
    ).fetchall():
        with store.transaction() as conn:
            current = conn.execute("SELECT * FROM media_deliveries WHERE id = ? AND state IN ('pending', 'reconcile_required')",
                                   (row["id"],)).fetchone()
            adapter = adapters.get(current["account_id"]) if current is not None else None
            resume = getattr(adapter, "resume", None)
            if current is None or resume is None or not current["pending_json"]:
                continue
            draft = _draft(conn, current["draft_id"])
            account, _ = _account(conn, draft)
            if draft.revision != current["revision"] or draft.state is not DraftState.SCHEDULED or account.paused:
                continue
            # TikTok finishes an accepted post itself. Its resume only checks the status.
            if account.dry_run or (draft.platform is not Platform.TIKTOK and settings.load(store).dry_run):
                continue
            conn.execute("UPDATE media_deliveries SET state = 'sending' WHERE id = ?", (current["id"],))
            account = replace(account, dry_run=bool(current["dry_run"]))
            pending = current["pending_json"]
        try:
            receipt = resume(account, draft, pending, clock)
        except Exception:
            # An unexpected failure may follow a publish write: never replay it automatically.
            receipt = Receipt(account.platform, draft.id, draft.revision, False, problems=("reconcile_required",))
        record(store, current["id"], receipt, clock)
        receipts.append(receipt)
    return receipts


def deliveries_needing_attention(store: MediaStore, now: datetime) -> dict[str, str]:
    """Keep unconfirmed sends visible and show terminal blocks for one week after the failure."""
    return {row["id"]: row["state"] for row in store.conn.execute(
        """SELECT q.id, q.state FROM media_deliveries q WHERE q.state = 'reconcile_required' OR (
               q.state = 'blocked' AND julianday(COALESCE(q.blocked_at,
                   CASE WHEN q.hosted_problem = 'upload_refused' THEN q.created_at ELSE q.due_at END))
                   BETWEEN julianday(?) AND julianday(?)
               AND NOT EXISTS (SELECT 1 FROM media_deliveries newer WHERE newer.draft_id = q.draft_id
                               AND newer.account_id = q.account_id AND newer.revision > q.revision
                               AND newer.state = 'sent' AND newer.dry_run = q.dry_run))""",
        (_stamp(now - timedelta(days=7)), _stamp(now)),
    )}


def recover_interrupted(store: MediaStore) -> None:
    """The caller owns the Media run lock, so any local send still claimed was interrupted.

    The final write may have gone out, so the provider id is dropped: resuming could publish again."""
    with store.transaction() as conn:
        conn.execute(
            """UPDATE media_deliveries
               SET state = CASE WHEN dry_run THEN 'scheduled' ELSE 'reconcile_required' END, pending_json = NULL
               WHERE state = 'sending' AND hosted_scope IS NULL"""
        )


def send_due(store: MediaStore, clock: Clock, adapters: Mapping[str, Adapter]) -> list[Receipt]:
    """Dispatch one delivery per configured account using its account-bound adapter."""
    receipts = resume_pending(store, clock, adapters)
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


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _draft(conn: Connection, draft_id: str) -> Draft:
    row = conn.execute("SELECT * FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown draft")
    return drafts.from_row(row)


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
    matches = conn.execute(
        """SELECT d.media_json FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id
           WHERE q.account_id = ? AND q.dry_run = ? AND COALESCE(q.text, d.text) = ?
             AND (q.draft_id != ? OR q.revision != ?)
             AND (q.state IN ('sending', 'pending', 'hosted_pending', 'hosted', 'sent', 'reconcile_required')
                  OR (? AND q.state IN ('scheduled', 'deferred')
                      AND d.revision = q.revision AND d.state = 'scheduled'))""",
        (draft.account_id, dry_run, draft.text, draft.id, draft.revision, not claimed),
    )
    attached = [(m.kind, m.url, m.alt) for m in draft.media]
    return any(attached == [(m.kind, m.url, m.alt) for m in media_from_json(row["media_json"])] for row in matches)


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
             AND (q.state IN ('sent', 'pending', 'hosted_pending', 'hosted') OR (? AND q.state IN ('sending', 'scheduled', 'deferred')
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
    with store.transaction() as conn:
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
            delivery = _claim(store, row, now, global_dry_run)
            if delivery is not None:
                claimed.append(delivery)
                seen.add(delivery.account_id)
                if accounts is not None:
                    break
    return claimed


def source_problems(store: MediaStore, draft: Draft, now: datetime, *,
                    released_rule: tuple[str, str] | None = None) -> tuple[str, ...]:
    """Why what the draft was written from no longer lets it go out."""
    if not draft.source_item_ids:
        return ()
    evidence = drafts.draft_evidence(store, draft, now, released_rule=released_rule)
    if draft.kind is DraftKind.THREAD:
        # Stored as one text of several posts, so no network limit applies to the whole; each part was measured when saved.
        problems = tuple(drafts.review_content(draft.text, voice.load(store), evidence, own=draft.own))
    else:
        problems = drafts.review(draft.text, draft.platform, voice.load(store), evidence, media=draft.media,
                                 title=draft.title, own=draft.own)
    if set(draft.source_item_ids) - {source.id for source in evidence}:
        problems += ("A source is no longer available to quote.",)
    return problems


def released_rule(conn: Connection, draft_id: str, revision: int) -> tuple[str, str] | None:
    """The source rule the person released when approving this revision, if they did."""
    approval = conn.execute(
        "SELECT released_rule_json FROM media_post_approvals WHERE draft_id = ? AND revision = ? "
        "ORDER BY rowid DESC LIMIT 1", (draft_id, revision),
    ).fetchone()
    return tuple(json.loads(approval[0])) if approval and approval[0] else None


def plan_keeping_time(conn: Connection, delivery: Row, now: datetime) -> str | None:
    """The draft's plan with its delivery's time, so approving it again doesn't send it early."""
    saved = conn.execute("SELECT plan_json FROM media_drafts WHERE id = ?", (delivery["draft_id"],)).fetchone()[0]
    plan = json.loads(saved or "{}")
    due = datetime.fromisoformat(delivery["due_at"])
    planned_at = plan.get("at")
    if due > now and (not planned_at or due > datetime.fromisoformat(planned_at)):
        plan["at"] = delivery["due_at"]
    return json.dumps(plan) if plan else None


def _hold_if_source_changed(store: MediaStore, row: Row, draft: Draft, now: datetime) -> bool:
    if not draft.source_item_ids:
        return False
    conn = store.conn
    problems = source_problems(store, draft, now, released_rule=released_rule(conn, draft.id, draft.revision))
    if not problems:
        return False
    conn.execute("UPDATE media_deliveries SET state = 'cancelled' WHERE id = ?", (row["id"],))
    conn.execute(
        """UPDATE media_drafts SET state = 'embargoed', revision = revision + 1, batch_id = NULL, plan_json = ?,
                  reasons_json = ?, updated_at = ? WHERE id = ? AND revision = ? AND state = 'scheduled'""",
        (plan_keeping_time(conn, row, now), json.dumps(problems), _stamp(now), draft.id, draft.revision),
    )
    return True


def _claim(store: MediaStore, row: Row, now: datetime, global_dry_run: bool) -> Delivery | None:
    conn = store.conn
    draft = _draft(conn, row["draft_id"])
    account, zone = _account(conn, draft)
    dry_run = bool(row["dry_run"]) or account.dry_run or global_dry_run
    stale = (draft.revision != row["revision"] or draft.account_id != row["account_id"]
             or draft.kind.value != row["kind"] or draft.state is not DraftState.SCHEDULED
             or (row["text"] is not None and draft.text != row["text"]))
    manual = handoff(draft) is Handoff.YOU_SEND
    duplicate = not stale and _duplicate(conn, draft, dry_run, claimed=True)
    if stale or manual or duplicate:
        conn.execute("UPDATE media_deliveries SET state = 'blocked', blocked_at = ? WHERE id = ?", (_stamp(now), row["id"]))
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
    if _hold_if_source_changed(store, row, draft, now):
        return None
    conn.execute("UPDATE media_deliveries SET state = 'sending', dry_run = ?, text = ? WHERE id = ?",
                 (dry_run, draft.text, row["id"]))
    return replace(_delivery(row), state=DeliveryState.SENDING, dry_run=dry_run,
                   account=replace(account, dry_run=dry_run), draft=draft)
