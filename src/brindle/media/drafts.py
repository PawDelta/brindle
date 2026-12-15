"""Drafts: turn new source items into posts, threads, replies and DMs for each
connected account, in the team's voice, and judge each one's stakes.

The model call is a ``DraftWriter`` passed in (a fake in tests). Around it,
drafting is deterministic: only what a source's rule lets be quoted is given
to the writer as quotable (``rules.decide``), the never-quoted kinds are
redacted, the platform's limits and banned phrases are checked, and the
stakes are the highest of the kind's baseline, flags (pricing, legal,
competitors, security, private-derived) and the writer's own assessment.
Every draft is stored with its revision, content hash and the source items
it came from, ``AWAITING_APPROVAL`` (or ``EMBARGOED`` while its source waits
for an unlock, or ``YOU_SEND`` for cold replies and DMs).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Account, Draft, DraftKind, SourceItem, Stakes
from brindle.media.voice import Voice


@dataclass(frozen=True)
class WriterInput:
    account: Account
    kind: DraftKind
    voice: Voice
    quotable: tuple[SourceItem, ...]      # may be quoted (already redacted)
    background: tuple[SourceItem, ...]    # may inform, never be quoted
    max_chars: int


@dataclass(frozen=True)
class WriterOutput:
    text: str
    stakes: Stakes                        # the writer's own assessment; never lowers the baseline
    reasons: tuple[str, ...] = ()


class DraftWriter(Protocol):
    def write(self, request: WriterInput) -> WriterOutput | None:
        """One draft for ``request``, or None when there is nothing worth saying."""


def write_drafts(store: MediaStore, *, items: list[SourceItem], accounts: list[Account],
                 voice: Voice, writer: DraftWriter, clock: Clock) -> list[Draft]:
    """Draft from ``items`` for every unpaused account and store the drafts.
    A release from a public source makes one post per account, MEDIUM stakes;
    an item that may only be background yields no draft quoting it."""
    raise NotImplementedError("drafts.write_drafts: worker 2")


def content_hash(text: str) -> str:
    """The hash an approval is bound to: an edit makes a new revision and hash."""
    raise NotImplementedError("drafts.content_hash: worker 2")


def list_drafts(store: MediaStore, *, state: str | None = None) -> list[Draft]:
    raise NotImplementedError("drafts.list_drafts: worker 2")
