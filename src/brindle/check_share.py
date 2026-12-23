"""Records of the check runs holding machine-wide slots."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Literal

from brindle import filelock, pidctl, private_file, spawn
from brindle.config import brindle_home

if TYPE_CHECKING:
    from brindle.db import DB, Workspace

CheckKind = Literal["merge_gate", "milestone", "review", "warm"]
QUEUE_AGE_INTERVAL = 60.0
# Seconds after a run is sized before its workers' CPU shows in a measurement.
LOAD_RAMP_SECONDS = 10.0

GIB = 2**30
# What a run is taken to need (bytes). One pytest run with 9 xdist workers was
# measured at 2.5 GB, 150-250 MB of it per worker before any test ran.
MEMORY_PER_WORKER = 3 * GIB // 10
TESTS_PER_UNTIMED_WORKER = 10     # a scoped run of tests never timed: one worker for each this many
WORKER_STARTUP_SECONDS = 1.0      # what one more worker costs, until a run has measured it
MEMORY_UNKNOWN_BASE = GIB         # a command never measured: this plus its workers
MEMORY_LEAST = GIB // 2           # a measured one, however little a short run showed
# Memory that checks leave to everything else: this share of the RAM, at least this much.
MEMORY_MARGIN_SHARE = 0.1
MEMORY_MARGIN_LEAST = GIB
MEMORY_SAMPLE_SECONDS = 3.0       # between two looks at the running checks' memory
MEMORY_HALF_LIFE_SECONDS = 60.0   # of a look's weight in a run's moving average
MEMORY_SAMPLE_WEIGHT = 1 - 0.5 ** (MEMORY_SAMPLE_SECONDS / MEMORY_HALF_LIFE_SECONDS)
MEMORY_READ_SECONDS = 5.0         # what one look may take


@dataclass(frozen=True)
class RunningTicket:
    pid: int
    width: int
    started_at: float
    session_id: str | None
    kind: CheckKind
    sized_at: float = 0.0    # when ``width`` was set; 0 for a width-0 holder awaiting budget
    # Bytes: a running check's moving average (what it was admitted at until the
    # first look); a width-0 holder's reservation once it has waited its longest.
    # None: written by an older brindle, which can't read a ticket with this field.
    memory: int | None = None
    used: int = 0            # bytes its processes held at the last look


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
    """Publish one slot holder's ticket and yield a way to update its width and
    memory, which returns the ticket as published.

    A zero width means the slot holder is still waiting for budget. The
    holder keeps a lock file locked for the ticket's whole life, so a ticket
    whose lock can be taken belongs to a process that died without cleaning
    up, whatever its pid has since been given to (``running_tickets``).
    """
    ticket = RunningTicket(os.getpid(), 0, time.time(), session_id, kind)
    path = lock_dir / f"check-running-{uuid.uuid4().hex}.json"
    alive = path.with_suffix(".lock")
    with open(alive, "a") as held:
        filelock.acquire(held, blocking=False)

        def publish(width: int, memory: int = 0, used: int = 0) -> RunningTicket:
            nonlocal ticket
            if width != ticket.width:     # a later look at its memory doesn't size it again
                ticket = replace(ticket, width=width, sized_at=time.time() if width > 0 else 0.0)
            ticket = replace(ticket, memory=memory, used=used)
            private_file.write_text(path, json.dumps(asdict(ticket)))
            return ticket

        try:
            publish(width, memory_size(width, None) if width > 0 else 0)
            yield publish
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


def workers_for(selected: dict[str, int], width: int, history: dict[str, float], startup: float | None,
                *, estimated: bool, limit: float | None) -> int:
    """The workers to start, at most ``width``, for a run of the ``selected``
    selectors (each with its test count): each holds a thread for the whole run
    and costs ``startup`` seconds (None: never measured) to start.

    With durations for them in ``history`` (test id -> seconds), one more is
    added only while it saves more than that; with a ``limit`` (the check's
    time limit, given while other checks wait for threads) it is the fewest
    that finish within half of it, the rest being headroom for a loaded
    machine. A run is never taken to be shorter than its slowest test, so when
    that alone is past half, it is all of them. Without durations, one per ``TESTS_PER_UNTIMED_WORKER`` tests,
    or all of ``width`` when the count is only ``estimated``."""
    count = sum(selected.values())
    if not count:
        return width
    times = _times(selected, history)
    if not times:
        return width if estimated else min(width, math.ceil(count / TESTS_PER_UNTIMED_WORKER))
    total, longest, most = sum(times), max(times), min(width, len(times))
    startup = WORKER_STARTUP_SECONDS if startup is None else startup

    def wall(workers: int) -> float:
        return max(total / workers, longest)

    if limit is not None:
        return next((n for n in range(1, most) if startup + wall(n) <= limit / 2), most)
    workers = 1
    while workers < most and wall(workers) - wall(workers + 1) > startup:
        workers += 1
    return workers


def _times(selected: dict[str, int], history: dict[str, float]) -> list[float]:
    """What each test ``selected`` runs took, one not in ``history`` taken at
    the mean of those that are; empty when none of them is."""
    by_file: dict[str, list[tuple[str, float]]] = {}
    for test, seconds in history.items():
        by_file.setdefault(test.partition("::")[0], []).append((test, seconds))
    times: list[float] = []
    untimed = 0
    for selector, count in selected.items():
        found = [seconds for test, seconds in by_file.get(selector.partition("::")[0], [])
                 if test == selector or "::" not in selector or test.startswith((selector + "::", selector + "["))]
        times += found
        untimed += max(0, count - len(found))
    return times + [sum(times) / len(times)] * untimed if times else []


def memory_size(width: int, recorded: tuple[int, int] | None, *, scales: bool = True) -> int:
    """The bytes a run with ``width`` workers is taken to need. ``recorded``:
    its command's (moving average bytes, workers) at the end of its last run,
    None when never measured. Each worker more or fewer than then moves it by
    one worker's share, never below what any run is taken to need. A command
    that doesn't take that width (not ``scales``) runs as it did: its average."""
    if recorded is None:
        return MEMORY_UNKNOWN_BASE + width * MEMORY_PER_WORKER
    average, workers = recorded
    return max(MEMORY_LEAST, average + ((width - workers) * MEMORY_PER_WORKER if scales else 0))


def choose_width(width: int, recorded: tuple[int, int] | None, available: int | None, total: int,
                 tickets: list[RunningTicket], mine: RunningTicket, *, scales: bool = True) -> tuple[int, int] | None:
    """The most workers, from ``width`` down to one, whose run fits in memory
    (``memory_fits``), and its size; None when not even the fewest does. A
    command that doesn't take the width (not ``scales``) isn't narrowed."""
    for workers in range(width, 0 if scales else width - 1, -1):
        size = memory_size(workers, recorded, scales=scales)
        if memory_fits(size, available, total, tickets, mine):
            return workers, size
    return None


def memory_fits(size: int, available: int | None, total: int, tickets: list[RunningTicket],
                mine: RunningTicket) -> bool:
    """Whether a run of ``size`` bytes may start: it fits in the ``available``
    memory (None: unknown, so nothing fits) less a margin and what the other
    checks reserved and don't hold yet. Those are the sized runs, and the
    holders that came before ``mine`` and waited their longest. With none of
    them it starts whatever its size: waiting would free nothing, and a check
    bigger than the machine's free memory would never run.

    An older brindle's run counts at the size of an unknown one, until ``mine``
    has waited its longest: that brindle doesn't see the memory ``mine`` then
    reserves, so its runs could go on passing it for as long as it is up."""
    others = [t for t in tickets if (t.width > 0 and not (t.memory is None and mine.memory))
              or (t.memory and t.started_at < mine.started_at)]
    if not others:
        return True
    margin = max(MEMORY_MARGIN_LEAST, int(total * MEMORY_MARGIN_SHARE))
    held = sum(max(0, (memory_size(t.width, None) if t.memory is None else t.memory) - t.used) for t in others)
    return size <= (available or 0) - margin - held


def process_memory() -> dict[int, tuple[int, int, int]]:
    """Every process: pid -> (its parent, its process group, its resident
    bytes). Empty where that can't be read (Windows, a failed ``ps``)."""
    if pidctl.WINDOWS:
        return {}
    try:
        with spawn.starts_at_once():
            listing = spawn.read(["ps", "-axo", "pid=,ppid=,pgid=,rss="], timeout=MEMORY_READ_SECONDS).stdout
        rows = [[int(field) for field in line.split()] for line in listing.splitlines()]
        return {pid: (parent, group, kib * 1024) for pid, parent, group, kib in rows}
    except (OSError, ValueError, subprocess.SubprocessError, spawn.Busy):
        return {}


def tree_memory(root: int, processes: dict[int, tuple[int, int, int]]) -> int:
    """The resident bytes of ``root``, everything it started, and its process
    group (which keeps those whose parent has ended)."""
    children: dict[int, list[int]] = {}
    for pid, (parent, _, _) in processes.items():
        children.setdefault(parent, []).append(pid)
    found: set[int] = set()
    queue = [pid for pid, (_, group, _) in processes.items() if pid == root or group == root]
    while queue:
        pid = queue.pop()
        if pid not in found:
            found.add(pid)
            queue.extend(children.get(pid, []))
    return sum(processes[pid][2] for pid in found)


_watching = threading.local()
_watches: set[MemoryWatch] = set()     # this process's running checks
_watches_lock = threading.Lock()
_sampler: threading.Thread | None = None
_no_watches = threading.Event()        # ends the sampler's pause when the last check does

class MemoryWatch:
    """While entered, follows the memory of the check process this thread
    starts (``started``). ``average`` is the moving average of what it held,
    from ``expected`` on (what the run was admitted at), ``sampled`` whether
    any look saw it, and ``publish`` gets (average, held now) at each look.
    Nothing it does fails the check."""

    def __init__(self, expected: int, publish: Callable[[int, int], object]) -> None:
        self.average = float(expected)
        self.sampled = False
        self._publish = publish
        self._pid = 0
        self._lock = threading.Lock()
        self._over = False

    def __enter__(self) -> MemoryWatch:
        _watching.watch = self
        return self

    def __exit__(self, *exc) -> None:
        _watching.watch = None
        with _watches_lock:
            _watches.discard(self)
            if not _watches:
                _no_watches.set()
        with self._lock:     # a look still under way then publishes nothing: the ticket may be gone
            self._over = True

    def start(self, pid: int) -> None:
        global _sampler
        self._pid = pid
        with _watches_lock:
            _watches.add(self)
            _no_watches.clear()
            if _sampler is None or not _sampler.is_alive():
                thread = threading.Thread(target=_sample, daemon=True)
                thread.start()
                _sampler = thread

    def look(self, processes: dict[int, tuple[int, int, int]]) -> None:
        used = tree_memory(self._pid, processes)
        with self._lock:
            if self._over or not used:
                return
            self.sampled = True
            self.average += MEMORY_SAMPLE_WEIGHT * (used - self.average)
            with contextlib.suppress(OSError):
                self._publish(int(self.average), used)


def _sample() -> None:
    """This process's one sampler: one process listing every
    ``MEMORY_SAMPLE_SECONDS`` for all its running checks, until none runs."""
    global _sampler
    while True:
        with _watches_lock:
            watches = list(_watches)
            if not watches:
                _sampler = None
                return
        processes = process_memory()
        for watch in watches:
            watch.look(processes)
        _no_watches.wait(MEMORY_SAMPLE_SECONDS)


def started(check: subprocess.Popen) -> None:
    """Tell this thread's ``MemoryWatch``, if any, that its check runs as ``check``."""
    if (watch := getattr(_watching, "watch", None)) is not None:
        watch.start(check.pid)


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
