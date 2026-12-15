"""One pass of the media agent: collect sources, write drafts, build today's
batch, send what is due. Local-first now (run by the daemon); the hosted runner
later calls the same function with its own store, clock and transports.

While Media is off this returns at once and touches nothing, not even the
store's file.
"""

from __future__ import annotations

from dataclasses import dataclass

from brindle.media import settings
from brindle.media.clock import Clock
from brindle.media.drafts import DraftWriter
from brindle.media.sources import Connector
from brindle.media.store import MediaStore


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
    raise NotImplementedError("agent.run_once: wired up once sources, drafts, batch and queue land")
