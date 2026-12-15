"""The daily batch: once a day, the drafts awaiting approval go into the
person's normal Inbox as one item under the Media filter (there is no separate
Media inbox). Inside it they are grouped by account and kind, with Approve,
Edit, Skip and "Approve all similar".

Media never writes Dev's database. The Inbox reads Media's items through
``inbox_items``, which ``service/inbox.py`` projects alongside Dev's items
with ``product == "media"`` for the filter.

An approval is bound to a draft's exact revision; an edit makes a new revision
(which goes back to asking), a skip ends the draft. An edit or skip of a kind
the person had automated sends that kind back to asking.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind

PRODUCT = "media"     # the Inbox filter Media's items appear under


@dataclass(frozen=True)
class BatchGroup:
    account_id: str
    kind: DraftKind
    draft_ids: tuple[str, ...]


@dataclass(frozen=True)
class Batch:
    id: str
    day: date
    groups: tuple[BatchGroup, ...]

    @property
    def count(self) -> int:
        return sum(len(g.draft_ids) for g in self.groups)


@dataclass(frozen=True)
class MediaInboxItem:
    """One row in the shared Inbox."""

    id: str
    product: str          # always PRODUCT
    batch_id: str
    title: str            # plain words, e.g. "8 drafts for today"
    count: int
    day: date


def build_daily_batch(store: MediaStore, clock: Clock) -> Batch | None:
    """Gather today's (in the clock's day) drafts awaiting approval and not yet
    in a batch into today's batch. One batch a day: a second call the same day
    adds new drafts to it rather than making another. None when nothing waits."""
    raise NotImplementedError("batch.build_daily_batch: worker 2")


def inbox_items(store: MediaStore) -> list[MediaInboxItem]:
    """The Media items for the Inbox: one per batch with drafts still waiting.
    Empty (and the store untouched) while Media is off."""
    raise NotImplementedError("batch.inbox_items: worker 2")


def approve(store: MediaStore, draft_id: str, revision: int, clock: Clock) -> None:
    """Approve exactly this revision; a stale revision is refused."""
    raise NotImplementedError("batch.approve: worker 2")


def approve_all_similar(store: MediaStore, batch_id: str, account_id: str, kind: DraftKind,
                        revisions: dict[str, int], clock: Clock) -> list[str]:
    """Approve the shown, LOW-stakes drafts of one account and kind, each at the
    revision the person saw. Returns the ids approved."""
    raise NotImplementedError("batch.approve_all_similar: worker 2")


def skip(store: MediaStore, draft_id: str, clock: Clock) -> None:
    raise NotImplementedError("batch.skip: worker 2")


def edit(store: MediaStore, draft_id: str, text: str, clock: Clock) -> int:
    """Store the person's text as a new revision and return its number."""
    raise NotImplementedError("batch.edit: worker 2")
