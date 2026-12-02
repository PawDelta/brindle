"""Local daemon timings. Outside the daemon the wrappers just call through."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from functools import wraps

_MINUTE = 60_000_000_000
_BUCKETS = 5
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
        self._next_report = wall() + _MINUTE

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
            with self._lock:
                # Take the bucket timestamp under the lock so concurrent
                # completions append in time order.
                minute = self.wall() // _MINUTE
                if not self._buckets or self._buckets[-1][0] != minute:
                    self._buckets.append((minute, {}))
                bucket = self._buckets[-1][1]
                totals = bucket.get(name)
                if totals is None:
                    totals = bucket[name] = _Totals()
                totals.add(1, cpu, process_cpu, wall, active.subprocesses)
            if cpu > _SLOW_CPU:
                log.warning("daemon sweep %s cpu_ms=%.1f process_cpu_ms=%.1f wall_ms=%.1f subprocesses=%d at=%.3f",
                            name, cpu / 1e6, process_cpu / 1e6, wall / 1e6, active.subprocesses, time.time())

    def snapshot(self) -> dict[str, dict]:
        """Recent totals in descending thread CPU order."""
        combined: dict[str, _Totals] = {}
        with self._lock:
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
        now = self.wall()
        if now < self._next_report:
            return
        self._next_report = now + _MINUTE
        top = list(self.snapshot().items())[:5]
        if top:
            log.warning("daemon sweep summary at=%.3f %s", time.time(), " | ".join(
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


def snapshot() -> dict[str, dict]:
    return _timings.snapshot() if _timings is not None else {}


def report() -> None:
    if _timings is not None:
        _timings.report()
