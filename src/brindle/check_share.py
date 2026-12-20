"""Records of the check runs holding machine-wide slots."""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from brindle import private_file, procs
from brindle.config import brindle_home

if TYPE_CHECKING:
    from brindle.db import DB, Workspace

CheckKind = Literal["merge_gate", "milestone", "review", "warm"]


@dataclass(frozen=True)
class RunningTicket:
    pid: int
    width: int
    started_at: float
    session_id: str | None
    kind: CheckKind


def owning_session(db: DB, ws: Workspace) -> str | None:
    """Resolve the owner of a worker branch or a session checkout."""
    from brindle import agents, autopilot, session_sync

    if ws.session_root is not None:
        return ws.session_root
    if (worker := agents.workspace_worker(db, ws)) is not None and worker.parent_id is not None:
        return autopilot.root_of(db, worker.parent_id)
    roots = session_sync.supervisors(db, ws)
    return roots[-1].id if roots else None


@contextmanager
def running_ticket(lock_dir: Path, *, width: int, session_id: str | None, kind: CheckKind):
    """Publish one ticket for the lifetime of the acquired slot."""
    ticket = RunningTicket(os.getpid(), width, time.time(), session_id, kind)
    path = lock_dir / f"check-running-{uuid.uuid4().hex}.json"
    fd, tmp = tempfile.mkstemp(dir=lock_dir, prefix=path.stem + "-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(ticket), f)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def running_tickets() -> list[RunningTicket]:
    """Read this home's tickets for live processes, tolerating concurrent releases."""
    live = []
    for path in (brindle_home() / "locks").glob("check-running-*.json"):
        try:
            with private_file.open_shared(path) as f:
                ticket = RunningTicket(**json.load(f))
            if type(ticket.pid) is int and ticket.pid > 0 and procs.alive(ticket.pid):
                live.append(ticket)
        except (OSError, ValueError, TypeError, OverflowError):
            continue
    return live
