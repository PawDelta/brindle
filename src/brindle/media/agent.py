"""One pass of the media agent: collect sources, write drafts, build today's
batch, send what is due. Local-first now (run by the daemon); the hosted runner
later calls the same function with its own store, clock and transports.

While Media is off this returns at once and touches nothing, not even the
store's file.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta, timezone

from brindle.media import batch, drafts, metrics, queue, settings, sources, voice
from brindle.media.adapters import Adapter
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.linkedin import LinkedInAdapter
from brindle.media.adapters.x import XAdapter
from brindle.media.clock import Clock
from brindle.media.drafts import DraftWriter
from brindle.media.sources import Connector
from brindle.media.store import MediaStore
from brindle.media.types import Account, DraftState, Platform


_DRY_RUN_ADAPTERS = {
    Platform.X: XAdapter,
    Platform.BLUESKY: BlueskyAdapter,
    Platform.LINKEDIN: LinkedInAdapter,
}


@dataclass(frozen=True)
class RunResult:
    ran: bool
    new_items: int = 0
    drafts: int = 0
    sent: int = 0


def run_once(store: MediaStore, *, clock: Clock, connectors: list[Connector],
             writer: DraftWriter, adapters: Mapping[str, Adapter] | None = None) -> RunResult:
    """Run one pass with dry-run adapters by default, or use the supplied account adapters."""
    if not settings.is_enabled(store):
        return RunResult(ran=False)
    if not store.exists():
        return RunResult(ran=True)

    items = sources.collect(store, connectors, clock)
    if not settings.is_enabled(store):
        return RunResult(ran=True, new_items=len(items))

    accounts = [
        Account(row["id"], Platform(row["platform"]), row["handle"], bool(row["dry_run"]))
        for row in store.conn.execute(
            "SELECT id, platform, handle, dry_run FROM media_accounts WHERE paused = 0 ORDER BY id"
        )
    ]
    written = drafts.write_drafts(store, accounts=accounts, voice=voice.load(store),
                                  writer=writer, clock=clock)
    batch.build_daily_batch(store, clock)

    for draft in drafts.list_drafts(store, state=DraftState.APPROVED.value):
        queue.schedule(store, draft.id, clock)
    if adapters is None:
        adapters = {account.id: _DRY_RUN_ADAPTERS[account.platform]() for account in accounts}
    receipts = queue.send_due(store, clock, adapters)

    # Refresh both weeks used by the current and most recent weekly digests.
    today = clock.now().astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=today.weekday() + 7)
    end = today + timedelta(days=1)
    for account_id, adapter in adapters.items():
        metrics.collect(store, account_id, start=start, end=end, clock=clock, reader=adapter)
    return RunResult(ran=True, new_items=len(items), drafts=len(written),
                     sent=sum(not receipt.problems and (receipt.dry_run or bool(receipt.remote_id))
                              for receipt in receipts))
