"""Records of the check runs holding machine-wide slots."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from brindle import filelock, private_file
from brindle.config import brindle_home

if TYPE_CHECKING:
    from brindle.db import DB, Workspace

CheckKind = Literal["merge_gate", "milestone", "review", "warm"]
GATE_KINDS = ("merge_gate", "milestone")    # someone waits on these: a speculative warm run never holds them up
QUEUE_AGE_INTERVAL = 60.0
# Seconds after a run is sized before its workers' CPU shows in a measurement.
LOAD_RAMP_SECONDS = 10.0


@dataclass(frozen=True)
class RunningTicket:
    pid: int
    width: int
    started_at: float
    session_id: str | None
    kind: CheckKind
    sized_at: float = 0.0    # when ``width`` was set; 0 for a width-0 holder awaiting budget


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

    A zero width means the slot holder is still waiting for CPU budget. The
    holder keeps a lock file locked for the ticket's whole life, so a ticket
    whose lock can be taken belongs to a process that died without cleaning
    up, whatever its pid has since been given to (``running_tickets``).
    """
    ticket = RunningTicket(os.getpid(), width, time.time(), session_id, kind)
    path = lock_dir / f"check-running-{uuid.uuid4().hex}.json"
    alive = path.with_suffix(".lock")
    with open(alive, "a") as held:
        filelock.acquire(held, blocking=False)

        def publish_width(width: int) -> None:
            sized = replace(ticket, width=width, sized_at=time.time() if width > 0 else 0.0)
            private_file.write_text(path, json.dumps(asdict(sized)))

        try:
            publish_width(width)
            yield publish_width
        finally:
            path.unlink(missing_ok=True)
    # After closing: Windows can't delete an open file, and a reader probing the
    # lock at this moment still has it open; a leftover lock file is harmless.
    with contextlib.suppress(PermissionError):
        alive.unlink(missing_ok=True)


def running_tickets() -> list[RunningTicket]:
    """Read this home's live tickets, removing those of holders that died
    (their lock file is free or gone), tolerating concurrent releases."""
    live = []
    for path in (brindle_home() / "locks").glob("check-running-*.json"):
        if not _holder_alive(path):
            continue
        try:
            with private_file.open_shared(path) as f:
                ticket = RunningTicket(**json.load(f))
            if type(ticket.width) is int and ticket.width >= 0:
                live.append(ticket)
        except (OSError, ValueError, TypeError, OverflowError):
            continue
    return live


def _holder_alive(path: Path) -> bool:
    """Whether the process that wrote ticket ``path`` still holds its lock.
    A free lock, or none at all, is a dead holder's: the ticket is removed."""
    alive = path.with_suffix(".lock")
    try:
        with open(alive, "r") as f:
            filelock.acquire(f, blocking=False)
            path.unlink(missing_ok=True)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        if path.exists() and not alive.exists():
            path.unlink(missing_ok=True)
        return False
    except OSError:
        return True      # can't tell: count it, never drop a live holder's reservation
    with contextlib.suppress(PermissionError):   # Windows: another reader has it open
        alive.unlink(missing_ok=True)
    return False


def live_waiters(lock_dir: Path) -> Iterator[tuple[str, str]]:
    """The name and metadata of each live waiter that has yet to take a slot."""
    for path in (lock_dir / "check-queue").glob("*"):
        if path.name.startswith("."):
            continue
        try:
            with path.open() as f:
                try:
                    filelock.acquire(f, blocking=False)
                except BlockingIOError:
                    yield path.name, f.read()
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            continue


def queued_count(lock_dir: Path) -> int:
    """Count the live waiters that have yet to take a slot."""
    return sum(1 for _ in live_waiters(lock_dir))


def loaded_width(tickets: list[RunningTicket], now: float) -> int:
    """The widths whose load the CPU measurement already shows: a run sized
    less than ``LOAD_RAMP_SECONDS`` ago may not have started its workers yet,
    so its reservation isn't taken off the measured load (it still counts
    against the free budget in full)."""
    return sum(t.width for t in tickets if t.width > 0 and now - t.sized_at >= LOAD_RAMP_SECONDS)


def worker_width(cores: int, capacity: float, measured: float | None, reserved: int,
                 running: int, waiting: int, loaded: int | None = None) -> tuple[float, int]:
    """Return the unreserved CPU budget and this run's fair width. ``loaded``
    is the part of ``reserved`` the measurement already includes (all of it
    when None)."""
    loaded = reserved if loaded is None else loaded
    non_check_load = max(2, cores // 8) if measured is None else max(0.0, measured - loaded)
    budget = capacity - non_check_load
    free = budget - reserved
    width = math.floor(min(budget / max(2, running + waiting), free / waiting))
    # The half-budget cap mustn't hold back a run that fits: with a core of
    # budget free, a small or busy machine still admits it at width 1.
    if width < 1 <= free:
        width = 1
    # Unmeasured load is a guessed reserve, not known state: on a small
    # Windows machine it alone can exceed the budget. It never holds back a
    # run that has the machine to itself; with other runs going it still does.
    if measured is None and reserved == 0:
        width = max(width, 1)
    return free, width
