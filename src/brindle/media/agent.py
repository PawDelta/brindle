"""One pass of the media agent: sync hosted posts, send what is due locally,
collect sources, write drafts and build today's batch.

While Media is off this returns at once and touches nothing, not even the
store's file.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta, timezone
from random import Random

from brindle.media import batch, drafts, hosted, learner, metrics, queue, settings, sources, voice
from brindle.media.adapters import Adapter
from brindle.media.adapters.local import build_adapters
from brindle.media.clock import Clock
from brindle.media.drafts import DraftWriter
from brindle.media.sources import Connector
from brindle.media.store import MediaStore
from brindle.media.topics.pipeline import refresh_shortlist
from brindle.media.topics.sources import LOCAL_TEAM_ID, TopicHttpGet
from brindle.media.types import Account, DraftState, Platform
from brindle.media.voice import Voice


@dataclass(frozen=True)
class RunResult:
    ran: bool
    new_items: int = 0
    drafts: int = 0
    sent: int = 0


def active_accounts(store: MediaStore) -> list[Account]:
    return [
        Account(row["id"], Platform(row["platform"]), row["handle"], bool(row["dry_run"]))
        for row in store.conn.execute(
            "SELECT id, platform, handle, dry_run FROM media_accounts WHERE paused = 0 ORDER BY id"
        )
    ]


def prepare_drafts(store: MediaStore, clock: Clock, accounts: list[Account],
                   current_voice: Voice, writer: DraftWriter,
                   on_first_draft: Callable[[], None] | None = None) -> int:
    def first_draft() -> None:
        batch.build_daily_batch(store, clock)
        if on_first_draft is not None:
            on_first_draft()

    written = drafts.write_drafts(store, accounts=accounts, voice=current_voice, writer=writer, clock=clock,
                                  on_first_draft=first_draft if on_first_draft is not None else None)
    batch.build_daily_batch(store, clock)
    return len(written)


def run_once(store: MediaStore, *, clock: Clock, connectors: list[Connector],
             writer: DraftWriter, adapters: Mapping[str, Adapter] | None = None,
             topic_get: TopicHttpGet | None = None, on_first_draft: Callable[[], None] | None = None) -> RunResult:
    """Run one pass with dry-run adapters by default, or use the supplied account adapters."""
    if not settings.is_enabled(store):
        return RunResult(ran=False)
    if not store.exists():
        return RunResult(ran=True)

    for draft in drafts.list_drafts(store, state=DraftState.APPROVED.value):
        queue.schedule(store, draft.id, clock)
    hosted.flush(store, clock)
    if adapters is None:
        adapters = build_adapters(active_accounts(store))
    receipts = queue.send_due(store, clock, adapters)
    sent = sum(not receipt.problems and (receipt.dry_run or bool(receipt.remote_id)) for receipt in receipts)

    items = sources.collect(store, connectors, clock)
    if not settings.is_enabled(store):
        return RunResult(ran=True, new_items=len(items), sent=sent)
    accounts = active_accounts(store)
    current_voice = voice.load(store)
    written = prepare_drafts(store, clock, accounts, current_voice, writer, on_first_draft)

    # Refresh both weeks used by the current and most recent weekly digests.
    today = clock.now().astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=today.weekday() + 7)
    end = today + timedelta(days=1)
    for account_id, adapter in adapters.items():
        metrics.collect(store, account_id, start=start, end=end, clock=clock, reader=adapter)
    if settings.is_enabled(store):
        learner.learn_from_results(store, LOCAL_TEAM_ID, clock=clock)
        # Keep exploration stable across passes on the same day.
        refresh_shortlist(store, accounts, current_voice, clock=clock, http_get=topic_get,
                          rng=Random(today.date().toordinal()))
    return RunResult(ran=True, new_items=len(items), drafts=written, sent=sent)
