"""The publishing queue: approved drafts become deliveries, sent one at a
time per account, spaced out, outside quiet hours and under daily caps.

Caps count sends per account-local day and start low (pilot start values from
the engineering review), ramping weekly toward a hard ceiling only while the
account stays healthy. Automatic outreach starts at zero on every platform.
A follow-up counts inside the original action's cap; each thread segment
counts against the account's write budget.

Nothing here touches the network: ``due`` says what may be sent now, the
runner hands each to its adapter (dry-run by default) and records the receipt.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from enum import Enum

from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind, Platform, Receipt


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


def schedule(store: MediaStore, draft_id: str, clock: Clock, *,
             pacing: dict[Platform, Pacing] | None = None) -> Delivery:
    """Queue an approved draft (at its approved revision; one delivery per
    revision). Due at the first time that respects the account's gap, quiet
    hours and today's cap; over the cap it is DEFERRED to a later day."""
    raise NotImplementedError("queue.schedule: worker 3")


def due(store: MediaStore, clock: Clock) -> list[Delivery]:
    """Deliveries that may go now: at most one per account, none for a paused
    account, oldest first."""
    raise NotImplementedError("queue.due: worker 3")


def record(store: MediaStore, delivery_id: str, receipt: Receipt, clock: Clock) -> None:
    """Mark a delivery sent with its receipt (a dry run's simulated one included)."""
    raise NotImplementedError("queue.record: worker 3")
