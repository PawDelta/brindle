"""Records of the check runs holding machine-wide slots."""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from brindle import filelock, private_file, procs
from brindle.config import brindle_home

if TYPE_CHECKING:
    from brindle.db import DB, Workspace

CheckKind = Literal["merge_gate", "milestone", "review", "warm"]
QUEUE_AGE_INTERVAL = 60.0


@dataclass(frozen=True)
class RunningTicket:
    pid: int
    width: int
    started_at: float
    session_id: str | None
    kind: CheckKind


def last_start_marker(lock_dir: Path, session_id: str | None) -> Path:
    """The mtime records a session's last admission, including completed runs."""
    key = hashlib.sha256(json.dumps(session_id).encode()).hexdigest()
    return lock_dir / f"check-last-start-{key}"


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
    """Publish one slot holder's ticket and yield a way to update its width.

    A zero width means the slot holder is still waiting for CPU budget.
    """
    ticket = RunningTicket(os.getpid(), width, time.time(), session_id, kind)
    path = lock_dir / f"check-running-{uuid.uuid4().hex}.json"

    def publish_width(width: int) -> None:
        private_file.write_text(path, json.dumps(asdict(replace(ticket, width=width))))

    publish_width(width)
    try:
        yield publish_width
    finally:
        path.unlink(missing_ok=True)


def running_tickets() -> list[RunningTicket]:
    """Read this home's tickets for live processes, tolerating concurrent releases."""
    live = []
    for path in (brindle_home() / "locks").glob("check-running-*.json"):
        try:
            with private_file.open_shared(path) as f:
                ticket = RunningTicket(**json.load(f))
            if (type(ticket.width) is int and ticket.width >= 0
                    and type(ticket.pid) is int and ticket.pid > 0 and procs.alive(ticket.pid)):
                live.append(ticket)
        except (OSError, ValueError, TypeError, OverflowError):
            continue
    return live


def queued_count(lock_dir: Path) -> int:
    """Count the live waiters that have yet to take a slot."""
    count = 0
    for path in (lock_dir / "check-queue").glob("*"):
        if path.name.startswith("."):
            continue
        try:
            with path.open() as f:
                filelock.acquire(f, blocking=False)
        except BlockingIOError:
            count += 1
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            continue
    return count


def worker_width(cores: int, capacity: float, measured: float | None, reserved: int,
                 running: int, waiting: int) -> tuple[float, int]:
    """Return the unreserved CPU budget and this run's fair width."""
    non_check_load = max(2, cores // 8) if measured is None else max(0.0, measured - reserved)
    budget = capacity - non_check_load
    free = budget - reserved
    return free, math.floor(min(budget / max(2, running + waiting), free / waiting))
