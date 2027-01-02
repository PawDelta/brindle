"""Local daemon timings. Outside the daemon the wrappers just call through."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial, wraps

_MINUTE = 60_000_000_000
REPORT_INTERVAL = 60.0
_BUCKETS = 5
_REPORTED = 12
LOOP = "event_loop"     # the row report() adds: the event loop thread's own untimed work
_SLOW_CPU = 250_000_000
log = logging.getLogger(__name__)


@dataclass(slots=True)
class _Run:
    nested_cpu: int = 0
    subprocesses: int = 0


@dataclass(slots=True)
class _Totals:
    runs: int = 0
    cpu: int = 0
    process_cpu: int = 0
    wall: int = 0
    subprocesses: int = 0

    def add(self, runs: int, cpu: int, process_cpu: int, wall: int, subprocesses: int) -> None:
        self.runs += runs
        self.cpu += cpu
        self.process_cpu += process_cpu
        self.wall += wall
        self.subprocesses += subprocesses

    def to_json(self) -> dict:
        return {"runs": self.runs, "cpu_ms": self.cpu / 1e6, "process_cpu_ms": self.process_cpu / 1e6,
                "wall_ms": self.wall / 1e6, "subprocesses": self.subprocesses}


class SweepTimings:
    """Aggregate completed runs in the current and previous four minute buckets.

    Rank by exclusive thread CPU, and charge each child launch to the innermost
    timed operation. Wall and process CPU are inclusive observations. Process
    CPU can include other daemon threads and excludes CPU used by children.
    Subprocess counts include launch attempts that fail in the OS.
    """

    def __init__(self, *, wall=time.monotonic_ns, cpu=time.thread_time_ns,
                 process_cpu=time.process_time_ns) -> None:
        self.wall = wall
        self.cpu = cpu
        self.process_cpu = process_cpu
        self._active = threading.local()
        self._lock = threading.Lock()
        self._buckets: deque[tuple[int, dict[str, _Totals]]] = deque(maxlen=_BUCKETS)
        self._timed = self._reported_loop = 0      # CPU credited to rows since the start, and to LOOP

    def subprocess_started(self) -> None:
        active = getattr(self._active, "run", None)
        if active is not None:
            active.subprocesses += 1

    def run(self, name: str, fn, /, *args, **kwargs):
        parent = getattr(self._active, "run", None)
        active = self._active.run = _Run()
        started, process_started, cpu_started = self.wall(), self.process_cpu(), self.cpu()
        try:
            return fn(*args, **kwargs)
        finally:
            thread_cpu = self.cpu() - cpu_started
            process_cpu = self.process_cpu() - process_started
            ended = self.wall()
            self._active.run = parent
            if parent is not None:
                parent.nested_cpu += thread_cpu
            cpu = max(0, thread_cpu - active.nested_cpu)
            wall = ended - started
            self._active.timed = getattr(self._active, "timed", 0) + cpu
            self._add(name, 1, cpu, process_cpu, wall, active.subprocesses)
            if cpu > _SLOW_CPU:
                log.warning("daemon sweep %s cpu_ms=%.1f process_cpu_ms=%.1f wall_ms=%.1f subprocesses=%d at=%.3f",
                            name, cpu / 1e6, process_cpu / 1e6, wall / 1e6, active.subprocesses, time.time())

    def _add(self, name: str, runs: int, cpu: int, process_cpu: int, wall: int, subprocesses: int) -> None:
        with self._lock:
            self._timed += cpu
            # Take the bucket timestamp under the lock so concurrent
            # completions append in time order.
            minute = self.wall() // _MINUTE
            if not self._buckets or self._buckets[-1][0] != minute:
                self._buckets.append((minute, {}))
            self._buckets[-1][1].setdefault(name, _Totals()).add(runs, cpu, process_cpu, wall, subprocesses)

    def snapshot(self) -> dict[str, dict]:
        """Recent totals in descending thread CPU order."""
        with self._lock:
            return self._recent()

    def _recent(self) -> dict[str, dict]:
        """``snapshot`` for a caller that holds the lock."""
        combined: dict[str, _Totals] = {}
        earliest = self.wall() // _MINUTE - _BUCKETS + 1
        for minute, bucket in self._buckets:
            if minute < earliest:
                continue
            for name, row in bucket.items():
                combined.setdefault(name, _Totals()).add(
                    row.runs, row.cpu, row.process_cpu, row.wall, row.subprocesses)
        ranked = sorted(combined.items(), key=lambda item: (-item[1].cpu, item[0]))
        return {name: row.to_json() for name, row in ranked}

    def report(self) -> None:
        """Log the recent totals, then all the CPU the process has used since it
        started and how much of that no row was credited with. Both count from the
        start: a run is credited when it ends, so over a window a long one would
        bring CPU the window's own total never had. A run still going counts as
        untimed until it ends. Called on the event loop's thread, whose own
        untimed work becomes a row."""
        loop = self.cpu() - getattr(self._active, "timed", 0)
        self._add(LOOP, 1, loop - self._reported_loop, 0, 0, 0)
        self._reported_loop = loop
        with self._lock:        # one moment: a run ending now is in all three, or in none
            timed, rows = self._timed, self._recent()
            process = self.process_cpu()
        top = list(rows.items())[:_REPORTED]
        log.warning("daemon sweep summary at=%.3f since_start_cpu_ms=%.1f since_start_untimed_cpu_ms=%.1f "
                    "last_%d_minutes: %s", time.time(), process / 1e6, (process - timed) / 1e6, _BUCKETS, " | ".join(
                        "%s cpu_ms=%.1f process_cpu_ms=%.1f wall_ms=%.1f subprocesses=%d runs=%d" %
                        (name, row["cpu_ms"], row["process_cpu_ms"], row["wall_ms"], row["subprocesses"], row["runs"])
                        for name, row in top))


_timings: SweepTimings | None = None


def _audit(event: str, _args: tuple) -> None:
    # Only count the event. Its arguments can contain credentials.
    if event == "subprocess.Popen" and _timings is not None:
        _timings.subprocess_started()


def enable() -> None:
    """Enable once, before the daemon starts its background work."""
    global _timings
    if _timings is None:
        _timings = SweepTimings()
        sys.addaudithook(_audit)


def run(name: str, fn, /, *args, **kwargs):
    if _timings is None:
        return fn(*args, **kwargs)
    return _timings.run(name, fn, *args, **kwargs)


def timed(name: str):
    def decorate(fn):
        @wraps(fn)
        def measured(*args, **kwargs):
            return run(name, fn, *args, **kwargs)

        return measured

    return decorate


class Workers(ThreadPoolExecutor):
    """An event loop's default executor, which times whatever ``asyncio.to_thread``
    hands it, so a route with a worker of its own there needs no timing of its own.
    The row is named after the function. A timing inside it keeps its own row, and
    this one the rest. Work on another pool is named only where it is timed itself:
    a rare route's (the active ping's) is left to the report's untimed CPU."""

    def submit(self, fn, /, *args, **kwargs):
        # to_thread submits partial(context.run, func, ...), run_in_executor the function itself.
        func = fn.args[0] if isinstance(fn, partial) and fn.args else fn
        if func is run:
            return super().submit(fn, *args, **kwargs)      # it has a name already
        return super().submit(run, f"thread {getattr(func, '__qualname__', type(func).__name__)}", fn, *args, **kwargs)


def snapshot() -> dict[str, dict]:
    return _timings.snapshot() if _timings is not None else {}


def report() -> None:
    if _timings is not None:
        _timings.report()
