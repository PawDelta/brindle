"""One pass of the Media agent: collect sources, write drafts and build today's
batch. The caller supplies the store, clock and transports.

While Media is off this returns at once and touches nothing, not even the
store's file.
"""

from __future__ import annotations

from dataclasses import dataclass

from brindle.media import batch, drafts, settings, voice
from brindle.media.clock import Clock
from brindle.media.drafts import DraftWriter
from brindle.media.sources import Connector, collect
from brindle.media.store import MediaStore
from brindle.media.types import Account, Platform


@dataclass(frozen=True)
class RunResult:
    ran: bool
    new_items: int = 0
    drafts: int = 0
    sent: int = 0


def run_once(store: MediaStore, *, clock: Clock, connectors: list[Connector],
             writer: DraftWriter) -> RunResult:
    if not settings.is_enabled(store):
        return RunResult(ran=False)
    new_items = collect(store, connectors, clock)
    accounts = [
        Account(row["id"], Platform(row["platform"]), row["handle"], dry_run=bool(row["dry_run"]))
        for row in store.conn.execute("SELECT * FROM media_accounts WHERE paused = 0 ORDER BY id")
    ]
    written = drafts.write_drafts(store, items=new_items, accounts=accounts,
                                  voice=voice.load(store), writer=writer, clock=clock)
    batch.build_daily_batch(store, clock)
    return RunResult(ran=True, new_items=len(new_items), drafts=len(written))
