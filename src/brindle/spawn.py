"""One load-aware gate for the processes brindle's daemon starts.

The daemon used to start any number of git, tmux and ``ps`` processes at
once, at full priority, however busy the machine was, and kept them running
after the app had stopped waiting for the answer. This module is the one way
in:

- :func:`read` starts a process that changes nothing (``git status``, ``git
  log``, ``tmux list-panes``, ``ps``). It may wait for room, but only until
  the request's deadline (see :func:`deadline`) or its own ``timeout``; at
  that point, or when the request is stopped (the app disconnected), its
  whole process group gets SIGTERM, then SIGKILL after :data:`GRACE`.
  Stopping a read loses nothing: the next request computes it again. A
  read still running when this process exits is stopped too: it runs in its
  own session, so nothing else would (see :func:`exit_on_hangup`). Every
  read runs with ``GIT_OPTIONAL_LOCKS=0`` so git never takes the index lock
  for it, and git removes its own lock files on SIGTERM anyway.
- :func:`action` starts a process that changes something (a merge, a commit,
  a checkout). It may wait for room *before* it starts, never past the
  request's deadline (then :class:`Busy`: nothing was done), and once started
  it is never stopped by a deadline.
- :func:`start` (and :func:`detach`) starts a process the caller looks after
  itself: a helper that outlives it, a server, a child it talks to over
  pipes. It waits for room before it starts as an action does.

Every process brindle's daemon can reach starts through here: the repo's
rule checks fail a branch that adds a direct ``subprocess`` start anywhere
else (``direct_spawn_allowed`` in ``.brindle/rules/learned.md`` lists the
CLI-only, interactive and tmux-server files that may).

Room (:func:`room`) is how many more processes the machine can take: its
cores, minus the cores' worth of CPU busy right now (sampled CPU idle time,
not the load average, which on macOS counts throttled threads too), minus
this process's own running children, shrunk when the kernel reports memory
pressure. A start needs at least one unit of room, except that one process
of ours may always run, so the daemon never stalls entirely. Only work
marked with :func:`waits_for_room` (the heavy read lane, background sweeps)
waits for room; a request's own reads and actions start at once. Reads of
that waiting work start at background priority (``taskpolicy -b`` on
macOS, ``nice`` elsewhere); everything else (a request's own reads, actions
such as setup commands, merges and their hooks, check runs, agents) runs at
normal priority: at background priority macOS starves a request's ``ps``
on a busy machine, and a throttled check run on an idle machine only makes
everything behind it wait longer.

The gate (waiting for room, background reads) is on only in the daemon
(:func:`enable`); in the CLI, MCP server and hooks, reads and actions start
at once, as they always have. Deadlines and the read's clean stop apply
everywhere.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import ctypes
import ctypes.util
import errno
import io
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from brindle import pidctl

T = TypeVar("T")

GRACE = 2.0          # seconds a stopped read has between SIGTERM and SIGKILL
POLL = 0.25          # seconds between checks while a read runs or a start waits
ACTION_WAIT = 30.0   # seconds an action with no deadline waits for room before starting anyway
NICE = 10            # the niceness of checks, and of background children where taskpolicy doesn't exist
SAMPLE = 1.0         # seconds a CPU-busy sample stays current
# Past this, a new sample measures afresh over WINDOW (blocking that long) instead
# of averaging since the last one. The daemon's 5 s health tick keeps it fresh.
SAMPLE_STALE = 30.0
WINDOW = 0.2         # seconds a fresh CPU-busy sample measures over

# host_statistics (macOS): the HOST_CPU_LOAD_INFO flavor, CPU_STATE_MAX ticks.
HOST_CPU_LOAD_INFO, CPU_STATES = 3, 4
# host_statistics64 (macOS): the HOST_VM_INFO64 flavor, vm_statistics64's length in
# 32-bit words, and where its page counts read here are.
HOST_VM_INFO64, VM_WORDS = 4, 38
VM_FREE, VM_PURGEABLE, VM_SPECULATIVE, VM_FILE_BACKED = 0, 22, 23, 34

# kern.memorystatus_vm_pressure_level (macOS): 1 normal, 2 warn, 4 critical.
PRESSURE_WARN, PRESSURE_CRITICAL = 2, 4
CHECK_LOAD_FACTOR = 2.0   # a check holding a slot waits only above this load per core


class Busy(RuntimeError):
    """The machine had no room for the process before the deadline, or a
    read was stopped at its request's deadline or because the request was
    abandoned. For an action: nothing was started, so asking again is safe."""


class ToolsMissing(OSError):
    """macOS without the Command Line Developer Tools: ``/usr/bin/git`` would
    raise Apple's install dialog. An OSError, like a missing program, so every
    caller that already handles one keeps working; git.py and the service layer
    turn it into their typed errors."""


TOOLS_MISSING = ("git needs Apple's Command Line Developer Tools, which aren't installed. "
                 "Install them with `xcode-select --install` (or `brew install git`), then try again.")
_TOOLS_CHECK_SECONDS = 10
_tools_checked = False


def ensure_git() -> None:
    """On macOS, ``/usr/bin/git`` is a shim that pops the install dialog when the
    tools are missing. Ask ``xcode-select -p`` (silent) first and raise ToolsMissing.
    A git elsewhere on PATH (Homebrew) needs no tools. Checked once per process,
    when it passes. Every start, read and action of ``git`` comes through here."""
    global _tools_checked
    if _tools_checked or sys.platform != "darwin" or shutil.which("git") != "/usr/bin/git":
        return
    try:
        probe = read(["xcode-select", "-p"], timeout=_TOOLS_CHECK_SECONDS)
        found = probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        found = False
    if not found:
        raise ToolsMissing(TOOLS_MISSING)
    _tools_checked = True


def _guard(argv: list[str] | str) -> None:
    if not isinstance(argv, str) and argv and os.path.basename(str(argv[0])) == "git":
        ensure_git()
    from brindle import app_install

    app_install.check(argv)     # nothing from this engine's app while it is being replaced


class Skipped(Busy):
    """No room, and the caller (a background loop) asked to skip this round
    rather than wait for it."""


@dataclass
class Deadline:
    """When a request's reads must be done (``at``, ``time.monotonic()``),
    and whether it was stopped early (the client went away).

    ``committed``: an action of this request has started. From then on the
    request is a transaction that must run to its end (the reads after a
    commit, its bookkeeping, a rollback), so neither the deadline nor a stop
    applies to anything it starts any more."""

    at: float
    reason: str | None = None
    committed: bool = False
    _stopped: threading.Event = field(default_factory=threading.Event, repr=False)
    _wakes: list[Callable[[], None]] = field(default_factory=list, repr=False)

    def on_stop(self, wake: Callable[[], None]) -> Callable[[], None]:
        """Call ``wake`` once this is stopped (at once if it already is), on
        the thread that stops it: how a waiter on an event loop hears that
        its client went away. Returns the call that forgets ``wake``."""
        with _cond:
            if not self._stopped.is_set():
                self._wakes.append(wake)
                return lambda: self._forget(wake)
        wake()
        return lambda: None

    def _forget(self, wake: Callable[[], None]) -> None:
        with _cond:
            if wake in self._wakes:
                self._wakes.remove(wake)

    def left(self) -> float:
        return self.at - time.monotonic()

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def wait(self, seconds: float) -> None:
        """Wait at most the given interval, waking immediately if stopped."""
        self._stopped.wait(seconds)

    def stop(self, reason: str = "the request was abandoned") -> None:
        """Stop this request's reads now, and fail any still waiting for room."""
        with _cond:
            if not self._stopped.is_set():
                self.reason = reason
                self._stopped.set()
            wakes, self._wakes = self._wakes, []
            _cond.notify_all()
        for wake in wakes:
            wake()


_deadline: contextvars.ContextVar[Deadline | None] = contextvars.ContextVar("brindle_spawn_deadline",
                                                                           default=None)


@contextlib.contextmanager
def deadline(seconds: float) -> Iterator[Deadline]:
    """Give the reads started inside (and in threads that copy this context,
    as Starlette's thread pool and ``asyncio.to_thread`` do) ``seconds`` in
    all. A deadline already in force that ends sooner wins."""
    outer = _deadline.get()
    dl = Deadline(time.monotonic() + seconds)
    if outer is not None and outer.at < dl.at:
        dl.at = outer.at
    token = _deadline.set(dl)
    try:
        yield dl
    finally:
        _deadline.reset(token)


@contextlib.contextmanager
def after_response() -> Iterator[None]:
    """Run work a request hands off until its response is written (a
    Starlette BackgroundTask) with no deadline. By then the response has
    ended the request, so the Deadlines middleware has stopped its deadline,
    and the task's thread copied that context: every process it starts would
    be refused as Busy."""
    token = _deadline.set(None)
    try:
        yield
    finally:
        _deadline.reset(token)


def current() -> Deadline | None:
    return _deadline.get()


# Only work marked here (the heavy read lane, background sweeps) or asked to
# `skip` waits for room. A request's own reads, the caller check and actions
# start at once: on a machine whose load stays above its core count, making
# them wait starved every request the app made (0.5.8).
_waits: contextvars.ContextVar[bool] = contextvars.ContextVar("brindle_spawn_waits_for_room", default=False)


@contextlib.contextmanager
def waits_for_room() -> Iterator[None]:
    """Processes started inside (and in threads that copy this context) wait
    for room before they start; everything else starts at once."""
    token = _waits.set(True)
    try:
        yield
    finally:
        _waits.reset(token)


@contextlib.contextmanager
def starts_at_once() -> Iterator[None]:
    """Processes started inside start at once at normal priority, even within
    :func:`waits_for_room`: for work that holds something every other brindle
    waits on (the sign-in's refresh lock), where waiting for room would hold
    them all up with it."""
    token = _waits.set(False)
    try:
        yield
    finally:
        _waits.reset(token)


def begin_write() -> None:
    """The request is about to change something itself (a file written from
    Python, say), not through :func:`action`: raise Busy if its deadline has
    passed or it was stopped, so nothing was done; otherwise commit it, so
    the reads, bookkeeping and rollback that follow run to their end."""
    with _cond:
        dl = _live()
        if dl is None:
            return
        if dl.stopped or dl.left() <= 0:
            raise Busy(f"nothing was changed: {dl.reason or 'the request deadline passed'}")
        dl.committed = True


def _live() -> Deadline | None:
    """The deadline in force: none once the request has committed to an action."""
    dl = _deadline.get()
    return None if dl is None or dl.committed else dl


def carry(fn: Callable[..., T]) -> Callable[..., T]:
    """Run each joined pool task in its own copy of the submitting context:
    ``ThreadPoolExecutor`` threads don't copy the context, so a request's
    reads fanned out to a pool would otherwise have none (its deadline
    included; every copy shares the one Deadline, so stopping the request
    stops them all). Do this for every task submitted."""
    context = contextvars.copy_context()

    def run(*args: Any, **kwargs: Any) -> T:
        return context.copy().run(fn, *args, **kwargs)

    return run


def carry_deadline(fn: Callable[..., T]) -> Callable[..., T]:
    """Carry the shared deadline to work that can outlive the request."""
    context = contextvars.Context()
    context.run(_deadline.set, current())

    def run(*args: Any, **kwargs: Any) -> T:
        return context.copy().run(fn, *args, **kwargs)

    return run


# -- room ---------------------------------------------------------------------

_gated = False
_running = 0
_refused = 0
_stopped = 0
_cond = threading.Condition()


def enable(on: bool = True) -> None:
    """Turn the gate on for this process (the daemon does, at start)."""
    global _gated
    _gated = on


def running() -> int:
    """How many processes this process started through the gate are running."""
    return _running


def _cores() -> int:
    return os.cpu_count() or 1


_libc: Any = None
_host: Any = None
_sample: tuple[float, tuple[int, int], float] | None = None   # (when, ticks, busy cores then)
_sample_lock = threading.Lock()


def _mach_host() -> tuple[Any, Any]:
    """macOS's C library and this host's port, for host_statistics."""
    global _libc, _host
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    if _host is None:
        _libc.mach_host_self.restype = ctypes.c_uint32
        _host = _libc.mach_host_self()   # once: each call takes another port right
    return _libc, ctypes.c_uint32(_host)


def available_memory() -> int | None:
    """Bytes of RAM a new process can take without swapping or compressing
    another's, or None where that can't be read. On macOS free pages alone
    are near zero on a healthy machine, so the file cache and purgeable pages
    count too; other processes' inactive pages don't (taking them compresses)."""
    try:
        if sys.platform == "darwin":
            libc, host = _mach_host()
            info = (ctypes.c_uint32 * VM_WORDS)()
            count = ctypes.c_uint32(VM_WORDS)
            if libc.host_statistics64(host, HOST_VM_INFO64, info, ctypes.byref(count)) != 0:
                return None
            # Speculative pages are in both the free and the file-backed count.
            pages = info[VM_FREE] + info[VM_FILE_BACKED] - info[VM_SPECULATIVE] + info[VM_PURGEABLE]
            return pages * os.sysconf("SC_PAGE_SIZE")
        if pidctl.WINDOWS:
            from brindle.config import windows_memory

            return windows_memory()[1]
        with open("/proc/meminfo") as f:
            return next((int(line.split()[1]) * 1024 for line in f if line.startswith("MemAvailable:")), None)
    except (OSError, AttributeError, ValueError, IndexError):
        return None


def _cpu_ticks() -> tuple[int, int] | None:
    """The CPUs' (busy, total) ticks since boot, summed over every core, or
    None where they can't be read."""
    if sys.platform == "darwin":
        try:
            libc, host = _mach_host()
            info = (ctypes.c_uint32 * CPU_STATES)()      # user, system, idle, nice
            count = ctypes.c_uint32(CPU_STATES)
            if libc.host_statistics(host, HOST_CPU_LOAD_INFO, info, ctypes.byref(count)) != 0:
                return None
            return info[0] + info[1] + info[3], sum(info)
        except (OSError, AttributeError):
            return None
    try:
        with open("/proc/stat") as f:
            fields = [int(x) for x in f.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    if len(fields) < 4:
        return None
    total = sum(fields[:8])                  # guest time is counted in user already
    return total - fields[3] - (fields[4] if len(fields) > 4 else 0), total   # idle + iowait


def _load() -> float:
    """How many cores' worth of CPU is busy now, from the CPUs' idle time
    over the last second or so (at most :func:`_cores`). Not the load
    average: on macOS that counts throttled runnable threads too, and read 96
    on a machine whose CPUs were 63% idle. Where the CPU time can't be read,
    the one-minute load average, capped at the core count; where there is
    neither (Windows), 0.0: unknown."""
    global _sample
    with _sample_lock:
        now = time.monotonic()
        if _sample is not None and now - _sample[0] < SAMPLE:
            return _sample[2]
        if _sample is None or now - _sample[0] > SAMPLE_STALE:
            base = _cpu_ticks()                 # the last sample says nothing about now
            if base is None:
                return _loadavg()
            threading.Event().wait(WINDOW)
            now = time.monotonic()
        else:
            base = _sample[1]
        ticks = _cpu_ticks()
        if ticks is None:
            return _loadavg()
        busy, total = ((t - b) % 2 ** 32 if sys.platform == "darwin" else t - b
                       for t, b in zip(ticks, base))   # mach's tick counters wrap at 32 bits
        cores = _cores()
        used = cores * busy / total if total > 0 else (_sample[2] if _sample else 0.0)
        _sample = (now, ticks, used)
        return used


def _check_load() -> float | None:
    """Measure busy logical cores over a fresh CPU-tick window for check admission."""
    with _sample_lock:
        base = _cpu_ticks()
    if base is None:
        return None
    threading.Event().wait(0.5)
    with _sample_lock:
        ticks = _cpu_ticks()
    if ticks is None:
        return None
    busy, total = ((end - start) % 2 ** 32 if sys.platform == "darwin" else end - start
                   for end, start in zip(ticks, base))
    if total <= 0:
        return None
    cores = _cores()
    return min(cores, max(0.0, cores * busy / total))


def _loadavg() -> float:
    if not hasattr(os, "getloadavg"):      # Windows has none
        return 0.0
    try:
        return min(os.getloadavg()[0], float(_cores()))
    except (OSError, AttributeError):
        return 0.0


def pressure() -> int:
    """The kernel's memory-pressure level (macOS: 1 normal, 2 warn, 4
    critical), or 0 where it can't be read."""
    global _libc
    if sys.platform != "darwin":
        return 0
    try:
        if _libc is None:
            _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        level = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(level))
        if _libc.sysctlbyname(b"kern.memorystatus_vm_pressure_level", ctypes.byref(level),
                              ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
            return 0
        return level.value
    except (OSError, AttributeError):
        return 0


def room() -> float:
    """How many more processes the machine can take now: cores minus the
    cores' worth of CPU busy (:func:`_load`) minus this process's running
    children, with nothing at all when memory pressure is critical. May be
    zero or negative; a start needs at least 1 (see :func:`read`)."""
    level = pressure()
    if level >= PRESSURE_CRITICAL:
        return 0.0 - running()
    return _cores() - _load() - running()


def why() -> str:
    """What room() saw, for a Busy message."""
    level = pressure()
    mem = {PRESSURE_WARN: ", memory pressure", PRESSURE_CRITICAL: ", critical memory pressure"}
    return (f"the machine is busy (load {_load():.1f} on {_cores()} cores, "
            f"{running()} of brindle's processes running{mem.get(level, '')})")


def no_room(repo_root: str | None = None) -> str | None:
    """Why a new worker or check run should wait before it starts (what
    :func:`why` says), or None when the machine has room for it. Unlike a
    read or an action this applies in every process, gate on or off: a worker
    or a check run is the heaviest thing brindle starts. It waits until there
    is room (after ``room_wait_max`` its supervisor is told once), or until
    it is cancelled (a supervisor can start a waiting worker anyway:
    ``tasks.start_now``), unless the repo's ``wait_for_room`` is false.
    Desktop startup and low free disk also hold starts regardless of
    ``wait_for_room``."""
    from brindle import disk
    from brindle.launch_room import opening_reason

    if (opening := opening_reason()) is not None:
        return opening
    if (low := disk.low_disk(repo_root)) is not None:
        return low
    if room() >= 1:
        return None
    if repo_root is not None:
        from brindle.config import load_repo_config

        if not load_repo_config(repo_root).wait_for_room:
            return None
    return why()


def check_no_room(repo_root: str | None = None) -> str | None:
    """Why a check run holding a check slot should still wait, or None. The
    slots (``check_concurrency``, with the xdist workers split across them)
    already bound check load, so unlike :func:`no_room` this waits only when
    the machine is in real trouble: memory pressure, or a load above
    ``CHECK_LOAD_FACTOR`` times its cores. ``wait_for_room`` false skips it.
    Desktop startup and low free disk also hold starts regardless of
    ``wait_for_room``."""
    from brindle import disk
    from brindle.launch_room import opening_reason

    if (opening := opening_reason()) is not None:
        return opening
    if (low := disk.low_disk(repo_root)) is not None:
        return low
    # Level 2 (warn) alone is not "no room" for a run already holding a slot.
    if pressure() < PRESSURE_CRITICAL and _load() <= CHECK_LOAD_FACTOR * _cores():
        return None
    if repo_root is not None:
        from brindle.config import load_repo_config

        if not load_repo_config(repo_root).wait_for_room:
            return None
    return why()


def forced_starts() -> int:
    """How many workers a supervisor started despite the load (durable: it is
    counted from their tasks, so any process sees every process's)."""
    try:
        from brindle.db import DB

        db = DB()
        try:
            return db.count_forced_tasks()
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a health number, never a reason to fail
        return 0


def _has_room(waits: bool = True) -> bool:
    return not _gated or not waits or _running == 0 or room() >= 1


def wait_for_room(stop: threading.Event, limit: float = ACTION_WAIT, *, busy_limit: float | None = None) -> None:
    """Hold work that is many processes rather than one (a session coming
    back, lifecycle.resume_after_start) until the gate has room, ``stop`` is
    set, or ``limit`` seconds have passed: it then goes ahead, as an action
    with no deadline does. ``busy_limit``: seconds that are enough when the
    machine is short of CPU only; critical memory pressure gets all of ``limit``,
    even with nothing running (which lets a single process through, _has_room)."""
    began = time.monotonic()
    end = began + limit
    busy_end = end if busy_limit is None else min(end, began + busy_limit)
    with _cond:
        while not (_has_room() and not (_gated and pressure() >= PRESSURE_CRITICAL)) and not stop.is_set():
            now = time.monotonic()
            if now >= end or (now >= busy_end and pressure() < PRESSURE_CRITICAL):
                break
            _cond.wait(POLL)


def stats() -> dict:
    """How many gated processes run now, how many starts were refused
    (skipped or stopped for want of room), and how many reads were stopped
    while running (their request ended, or its deadline passed), since this
    process started."""
    with _cond:
        counts = {"running": _running, "refused": _refused, "stopped": _stopped}
    return {**counts, "forced": forced_starts()}


def _count_stopped() -> None:
    global _stopped
    with _cond:
        _stopped += 1


def _admit(end: float, dl: Deadline | None, skip: bool, what: str, start_anyway: bool = False) -> None:
    """Count a start in, once there's room. Raises Skipped (``skip``) or
    Busy (``end`` passed, or ``dl`` stopped) instead; with ``start_anyway``
    it starts at ``end`` instead of failing."""
    global _running, _refused
    waits = skip or _waits.get()
    with _cond:
        while True:
            fits = _has_room(waits)   # first: sampling the CPU takes a moment, which counts against the deadline
            if dl is not None and dl.stopped:
                _refused += 1
                raise Busy(f"{what} was not started: {dl.reason}")
            left = end - time.monotonic()
            if left <= 0 and not start_anyway:   # past it: never start, room or not
                _refused += 1
                raise Busy(f"{what} was not started: "
                           + (why() if not fits else "the request's deadline passed"))
            if left <= 0 or fits:
                break
            if skip:
                _refused += 1
                raise Skipped(f"{what} skipped: {why()}")
            _cond.wait(min(POLL, left))
        _running += 1


def _release() -> None:
    global _running
    with _cond:
        _running -= 1
        _cond.notify_all()


_prefix: list[str] | None = None


def _background(argv: list[str]) -> list[str]:
    """``argv`` at background priority, for a read of work that waits for
    room (the heavy read lane, background sweeps: :func:`waits_for_room`)
    when the gate is on. A request's own reads keep normal priority: at
    background priority macOS starves them on a busy machine (a `ps` 0.03 s
    → 0.8 s at load 12), and every request waited on its caller check
    (0.5.9). Actions never use it: on macOS a background process can sit
    runnable with no CPU on an idle machine. Both prefixes exec the command,
    so the child keeps the pid it was started with."""
    global _prefix
    if not (_gated and _waits.get()):
        return argv
    if _prefix is None:
        if sys.platform == "darwin":
            tp = shutil.which("taskpolicy") or ("/usr/sbin/taskpolicy"
                                                 if os.path.exists("/usr/sbin/taskpolicy") else None)
            _prefix = [tp, "-b"] if tp else []
        else:
            nice = shutil.which("nice")
            _prefix = [nice, "-n", str(NICE)] if nice else []
    return [*_prefix, *argv]


def yielding(command: str) -> list[str] | str:
    """The shell line that runs ``command`` (a repo's check) so that it gives
    way to the person's apps and brindle's own requests when the cores are
    all wanted. Only ``nice``, never ``taskpolicy -b``: niced work still gets
    every core nobody else wants, where background work sat with no CPU on
    an idle Mac. It execs the shell, so the child keeps its pid."""
    line = shell_line(command)
    if pidctl.WINDOWS or (nice := shutil.which("nice")) is None:
        return line
    return [os.path.abspath(nice), "-n", str(NICE), *line]    # a relative PATH entry: the check runs elsewhere


# -- starting processes -------------------------------------------------------


def _encoding(text: bool, input: str | bytes | None = None) -> dict[str, str]:
    """The Popen arguments for a text-mode child. git, node and the other tools
    speak UTF-8, but on Windows text mode defaults to the locale's code page,
    so say UTF-8 there; elsewhere the locale default stands. Output that isn't
    UTF-8 decodes with replacement characters. ``input`` stays strict: Popen's
    ``errors`` covers both directions, so check it here, before anything starts."""
    if not (text and pidctl.WINDOWS):
        return {}
    if isinstance(input, str):
        input.encode("utf-8")
    return {"encoding": "utf-8", "errors": "replace"}


def _name(argv: list[str] | str) -> str:
    return " ".join(argv.split()[:2] if isinstance(argv, str) else argv[:2])


def left(seconds: float) -> float:
    """``seconds``, cut to what is left of the request's deadline (none once
    the request has committed to an action): the limit for a process the
    caller started with :func:`start` as a read and stops itself."""
    dl = _live()
    return seconds if dl is None else max(0.0, min(seconds, dl.left()))


def shell_line(command: str) -> list[str] | str:
    """What to start to run ``command``, a repo's own command line (a check,
    setup, teardown), in the platform's shell: /bin/sh, or cmd.exe on native
    Windows. Run such a line through this, never a /bin/sh list of your own.
    On Windows it is one string: cmd reads the line itself, taking off the
    outer quotes (/s) and leaving the rest as written, where a list would have
    the command's own quotes escaped in a way cmd doesn't read.

    cmd stops at a line break and exits as the first line did, so a command of
    several lines would pass with the rest never run: what is started for one
    says so and fails."""
    if pidctl.WINDOWS:
        cmd = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"     # never a bare name: see CreateProcess
        command = command.strip("\r\n")
        if "\n" in command or "\r" in command:
            command = ("echo brindle: cmd.exe runs only the first line of a command, so one of several lines is not "
                       "run on Windows. Put it on one line, or call a script. 1>&2 & exit /b 1")
        return f'{subprocess.list2cmdline([cmd])} /d /s /c "{command}"'
    return ["/bin/sh", "-c", command]


# What models are told on native Windows wherever they write a check or a done_when command
# (the autopilot guide, the MCP tools that take one), so they write one cmd.exe runs.
CMD_RULES = ("no `;` separators, `$VAR`, single quotes, `VAR=x cmd` prefixes, `! cmd`, backticks or "
             "`$(...)`, `test`/`[ ... ]`. Chain with `&&`, quote with double quotes, and write anything more "
             "as `python -c \"...\"` or a script")
CMD_CHECK_NOTE = ("This machine is native Windows: brindle runs checks (milestone checks, the repo's checks) "
                  "under cmd.exe, not a POSIX shell, and refuses one only a POSIX shell runs. Write each check, "
                  f"and the command a done_when names, as a plain command line: {CMD_RULES}.")
# What a check written for /bin/sh does under cmd.exe, by construct: why each is refused there.
_POSIX_ONLY = {
    "separator": "`;` as a separator: cmd.exe hands the rest to the first command as arguments, so the "
                 "check can pass without running it (chain with `&&`)",
    "variable": "a `$VAR` expansion: cmd.exe leaves it as text (it expands %VAR%)",
    "substitution": "a command substitution (backticks or `$(...)`): cmd.exe has none",
    "single-quote": "a single-quoted argument: cmd.exe quotes only with double quotes, so the quotes stay "
                    "in the argument",
    "prefix": "a `VAR=value` prefix: cmd.exe has no per-command environment and runs it as a program",
    "bang": "`! cmd`: cmd.exe has no `!` to invert a status",
    "test": "`test` or `[ ... ]`: cmd.exe has neither (use `python -c \"...\"`)",
}


def _posix_construct(command: str) -> str | None:
    """The first construct in ``command`` that only a POSIX shell runs (a key
    of _POSIX_ONLY), or None. Reads the line as cmd.exe would split it:
    double quotes protect ``;`` and ``'``, but /bin/sh still expands ``$``
    and backticks inside them, so those count anywhere."""
    quoted, word, start, i = False, "", True, 0
    words: list[tuple[str, bool]] = []      # (word, starts a command)

    def end_word() -> None:
        nonlocal word, start
        if word:
            words.append((word, start))
            start = False
        word = ""

    while i < len(command):
        c = command[i]
        if c == "`" or c == "$" and command[i + 1:i + 2] == "(":
            return "substitution"
        if c == "$" and (command[i + 1:i + 2].isalpha() or command[i + 1:i + 2] in ("_", "{")):
            return "variable"
        if c == '"':
            quoted = not quoted
            word += c
        elif quoted:
            word += c
        elif c == "'":
            return "single-quote"
        elif c == ";":
            return "separator"
        elif c in " \t":
            end_word()
        elif c in "&|" and not (c == "&" and command[i - 1:i] in (">", "<")):
            end_word()
            start = True
            if command[i + 1:i + 2] == c:
                i += 1
        else:
            word += c
        i += 1
    end_word()
    for w, first in words:
        if not first:
            continue
        if w == "!":
            return "bang"
        if w in ("test", "[", "[["):
            return "test"
        name, eq, _ = w.partition("=")
        if eq and name and (name[0].isalpha() or name[0] == "_") and all(ch.isalnum() or ch == "_" for ch in name):
            return "prefix"
    return None


def check_refusal(command: str) -> str | None:
    """Why ``command`` can't be a check here, or None: on native Windows,
    where checks run under cmd.exe (shell_line), a command only a POSIX
    shell runs. The one place that decides, for every way a check is set
    (set_goal, add_checks) and every way one runs (a repo config's checks,
    a milestone set before this rule), so a refusal is the same everywhere."""
    if not pidctl.WINDOWS:
        return None
    found = _posix_construct(command)
    if found is None:
        return None
    return (f"`{command}` uses {_POSIX_ONLY[found]}. On Windows brindle runs checks under cmd.exe, not a "
            "POSIX shell: write the check as a command cmd.exe runs (chain with `&&`, quote with double "
            "quotes, or call `python -c \"...\"` or a script).")


def start(argv: list[str] | str, *, write: bool = True, until: float | None = None,
          check: Callable[[], object] | None = None, **popen: Any) -> subprocess.Popen:
    """Start a process the caller looks after itself (a helper that outlives
    it, a server, a child it talks to over pipes) and return its Popen.

    On Windows name a ``.cmd`` or ``.exe`` by its full path (resolve it through
    PATHEXT first): a bare name can fail with WinError 2 (#610).

    Like an action it may wait for room before it starts: until the
    request's deadline (then Busy, and nothing was started), or with no
    deadline up to ACTION_WAIT, after which it starts regardless. ``write``:
    it changes something, so once it starts the request commits
    (Deadline.committed), as after an action. A read (``write=False``)
    doesn't, and the caller bounds how long it runs (see :func:`left`).
    ``until`` (``time.monotonic()``): the caller's own budget, which ends
    the wait for room too: past it (or the deadline, whichever is sooner)
    the start is refused with Busy, never made late. ``check`` is called once
    there is room, right before the process starts; if it raises, none does.

    It isn't counted in running() once started, and it runs at normal
    priority: it may outlive the request, and whatever it starts (a worker's
    agents, a server's clients) would inherit a background priority."""
    _guard(argv)
    if "encoding" not in popen:
        popen.update(_encoding(bool(popen.get("text") or popen.get("universal_newlines"))))
    dl = _live()
    if dl is not None:
        _admit(dl.at if until is None else min(dl.at, until), dl, False, _name(argv))
    elif until is not None:
        _admit(until, None, False, _name(argv))
    else:
        _admit(time.monotonic() + ACTION_WAIT, None, False, _name(argv), start_anyway=True)
    try:
        if check is not None:
            check()
        proc = subprocess.Popen(argv, **popen)
        if pidctl.WINDOWS and isinstance(proc.stdin, io.TextIOWrapper):
            proc.stdin.reconfigure(errors="strict")    # see _encoding: only output is replaced
        if write and dl is not None:
            dl.committed = True
        return proc
    finally:
        _release()


def piped(argv: list[str], env: dict[str, str] | None = None) -> subprocess.Popen:
    """:func:`start` a child this process talks to on its stdin and stdout,
    unbuffered bytes both ways (its fds are used directly); its stderr is
    this process's."""
    return start(argv, write=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env=env)


def detach(argv: list[str], **popen: Any) -> subprocess.Popen:
    """:func:`start` a helper that outlives this process: its own session, no
    terminal (stdin and output to /dev/null unless given)."""
    for name in ("stdin", "stdout", "stderr"):
        popen.setdefault(name, subprocess.DEVNULL)
    if pidctl.WINDOWS:     # no sessions there: a console of its own (no window), so closing this one leaves it
        popen.setdefault("creationflags", _OWN_CONSOLE)
    return start(argv, start_new_session=True, **popen)


_OWN_CONSOLE = 0x08000200     # Windows: CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
# Starts the command after it in the background and exits, so the command is nobody's child.
_ORPHANING = ["/bin/sh", "-c", '"$@" </dev/null >/dev/null 2>&1 &', "sh"]
_ORPHANING_WINDOWS = ["-I", "-c", "import subprocess, sys; subprocess.Popen(sys.argv[1:], "
                      f"stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr, creationflags={_OWN_CONSOLE})"]


def orphaned(argv: list[str]) -> list[str]:
    """The command that starts ``argv`` as nobody's child and exits."""
    return [*([sys.executable, *_ORPHANING_WINDOWS] if pidctl.WINDOWS else _ORPHANING), *argv]


def orphan(argv: list[str], output: Any = subprocess.DEVNULL) -> int:
    """:func:`detach` a helper that outlives this process and whatever stops
    its descendants. ``output``: a file for what it prints (Windows only).
    Returns the exit status of what started it (0: it was started)."""
    return detach(orphaned(argv), stdout=output, stderr=output).wait()


def command_line(argv: list[str]) -> str:
    """The command line Windows' CreateProcess is given to start ``argv``, quoted as Popen quotes it."""
    return subprocess.list2cmdline(argv)


def command_line_units(argv: list[str]) -> int:
    """The length of ``argv``'s command line (command_line) as CreateProcessW counts it:
    UTF-16 code units, two for each character past U+FFFF (an emoji, say)."""
    return len(command_line(argv).encode("utf-16-le", "surrogatepass")) // 2


def find_program(name: str, env: dict[str, str]) -> str:
    """``name`` as given when it has a folder, else the file it names in ``env``'s
    PATH. Only absolute folders are looked in, never the worktree the pane is
    in: CreateProcess and 3.11's shutil.which both try that one first."""
    if os.path.dirname(name):
        return name
    named = {k.upper(): v for k, v in env.items()}
    endings = [""]
    if sys.platform == "win32":     # an npm folder has ``claude``, a shell script, beside ``claude.cmd``
        # an empty entry (a trailing ";") would stand for a name that has no ending
        pathext = [e for e in (named.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";") if e]
        if os.path.splitext(name)[1].upper() not in [e.upper() for e in pathext]:
            endings = pathext
    for folder in named.get("PATH", "").split(os.pathsep):
        if os.path.isabs(folder):
            for ending in endings:
                path = os.path.join(folder, name + ending)
                if os.path.isfile(path) and os.access(path, os.X_OK):
                    return path
    raise FileNotFoundError(errno.ENOENT, "not on PATH", name)


# The batch file `npm install -g` puts on PATH, line by line (npm's cmd-shim): the package's own .exe,
# or its script run by node. A file with any other line isn't npm's: what that line does would be lost.
_NPM_HEAD = ["@ECHO off", "GOTO start", ":find_dp0", "SET dp0=%~dp0", "EXIT /b", ":start", "SETLOCAL",
             "CALL :find_dp0"]
_NPM_NODE = [r'IF EXIST "%dp0%\node.exe" (', r'SET "_prog=%dp0%\node.exe"', ") ELSE (", 'SET "_prog=node"',
             "SET PATHEXT=%PATHEXT:;.JS;=;%", ")"]
_NPM_LAST = re.compile(r'(?P<node>(?:endLocal & goto #_undefined_# 2>NUL \|\| title %COMSPEC% & )?"%_prog%"\s+)?'
                       r'"%dp0%\\(?P<path>[^"%]+)"\s+%\*')


def _npm_program(shim: Path) -> list[str] | None:
    """What npm's batch file ``shim`` runs, to start without cmd.exe; None if
    it isn't npm's or what it names is missing."""
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    found = _NPM_LAST.fullmatch(lines[-1]) if lines else None
    if found is None or lines[:-1] != _NPM_HEAD + (_NPM_NODE if found["node"] else []):
        return None
    target = shim.parent.joinpath(*found["path"].split("\\"))
    if not target.is_file():
        return None
    if found["node"] is None:
        return [str(target)] if target.suffix.lower() == ".exe" else None
    beside = shim.parent / "node.exe"     # npm's own order: the node beside it, else the one on PATH
    try:
        node = str(beside) if beside.is_file() else find_program("node", dict(os.environ))
    except FileNotFoundError:
        return None
    # A version manager's `node` can be a batch file itself, which cmd.exe would run.
    return [node, str(target)] if node.lower().endswith(".exe") else None


def in_console(argv: list[str], *, env: dict[str, str] | None = None) -> int:
    """Run ``argv`` in this terminal to its end, for a process that has nothing
    else to do, and return its exit status (127: it didn't start). Ctrl-C
    reaches it by itself, and leaves this process waiting."""
    signal.signal(signal.SIGINT, lambda *_: None)
    try:
        program = (shutil.which(argv[0]) or argv[0]) if os.path.dirname(argv[0]) \
            else find_program(argv[0], dict(os.environ) if env is None else env)
    except FileNotFoundError as e:
        print(f"brindle: could not start {argv[0]}: {e.strerror}", file=sys.stderr)
        return 127
    command = [program]
    if program.lower().endswith((".cmd", ".bat")):
        # cmd.exe would run it, and act on characters in a prompt or settings (&, |, %).
        command = _npm_program(Path(program))
        if command is None:
            print(f"brindle: {program} is a batch file, which can't be handed a prompt safely: install the "
                  "program's own .exe", file=sys.stderr)
            return 127
    try:
        return start([*command, *argv[1:]], **({"env": env} if env is not None else {})).wait()
    except OSError as e:
        print(f"brindle: could not start {argv[0]}: {e.strerror}", file=sys.stderr)
        return 127


def become(argv: list[str]) -> None:
    """Replace this process with ``argv`` (found on PATH), in this process's
    environment: the last step of a pane's shim (brindle.login_shell_env).
    No process is started, so there is nothing to gate or to look after.
    Except on Windows, where an exec ends this process, and the pane with it,
    while the program goes on: there this process waits for it."""
    if pidctl.WINDOWS:
        raise SystemExit(in_console(argv))
    try:
        os.execvp(argv[0], argv)
    except OSError as e:
        print(f"brindle: could not start {argv[0]}: {e.strerror}", file=sys.stderr)
        raise SystemExit(127) from None


@dataclass
class ReadTiming:
    """Process wall time for an observed read, excluding admission waits."""

    process_seconds: float = 0.0


def read(argv: list[str], *, cwd: Any = None, env: dict[str, str] | None = None,
         input: str | bytes | None = None, text: bool = True, timeout: float | None = None,
         skip: bool = False, reap: bool = False, to_its_end: bool = False,
         timing: ReadTiming | None = None) -> subprocess.CompletedProcess:
    """Run a command that changes nothing and return what it printed, like
    ``subprocess.run(capture_output=True)``.

    ``timing`` accumulates process wall time (including cleanup), separately
    from any admission wait; it does not change the command's budget.

    It gets only the time left on the request's deadline (and at most
    ``timeout``), including any wait for room. Past that, or when the
    request is stopped, its process group is stopped (SIGTERM, then SIGKILL
    after GRACE) and Busy is raised; past its own ``timeout`` (sooner than
    any deadline) it raises ``subprocess.TimeoutExpired``, as
    ``subprocess.run`` would. ``skip``: raise Skipped at once when there's
    no room instead of waiting. ``reap``: once it has exited, SIGKILL
    whatever it left running in its process group (a cloud CLI's local auth
    server). Once the request has started an action
    (Deadline.committed), only ``timeout`` applies. ``to_its_end``: a request
    already over still starts nothing, but once started only ``timeout`` applies,
    for a read that stopping would only start over (a keychain lookup, and the
    dialog it may be waiting on)."""
    _guard(argv)
    encoding = _encoding(text, input)
    dl = _live()
    now = time.monotonic()
    own_end = now + timeout if timeout is not None else math.inf
    end = min(own_end, dl.at) if dl is not None else own_end
    _admit(end, dl, skip, _name(argv))
    if to_its_end:
        dl, end = None, own_end
    began = time.monotonic() if timing is not None else None
    try:
        return _run_read(argv, cwd, env, input, text, encoding, timeout, dl, end, own_end, reap)
    finally:
        if began is not None:
            timing.process_seconds += time.monotonic() - began
        _release()


def _run_read(argv: list[str], cwd: Any, env: dict[str, str] | None, input: str | bytes | None,
              text: bool, encoding: dict[str, str], timeout: float | None, dl: Deadline | None,
              end: float, own_end: float, reap: bool = False) -> subprocess.CompletedProcess:
    env = {**(os.environ if env is None else env), "GIT_OPTIONAL_LOCKS": "0"}
    # Its own session, so stopping it reaches everything it started (git's hooks, a pager).
    # Tracked as it starts: an exit in between would miss it and leave it running.
    with _reads_lock:
        p = subprocess.Popen(_background(argv), cwd=cwd, env=env, text=text, start_new_session=True,
                             stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, **encoding)
        _reads.add(p)
    try:
        return _wait_read(p, argv, input, timeout, dl, end, own_end, reap)
    finally:
        with _reads_lock:
            _reads.discard(p)


def _wait_read(p: subprocess.Popen, argv: list[str], input: str | bytes | None,
               timeout: float | None, dl: Deadline | None, end: float, own_end: float,
               reap: bool) -> subprocess.CompletedProcess:
    try:
        if input:
            _feed(p, input)
        while True:
            if dl is not None and dl.committed:   # another thread of the request started an action
                dl, end = None, own_end
            left = end - time.monotonic()
            if left <= 0 or (dl is not None and dl.stopped):
                break
            try:
                out, err = p.communicate(timeout=min(POLL, left))
            except subprocess.TimeoutExpired:
                continue
            if reap:     # (the group id could in theory be reused once it is empty)
                _end_group(p.pid, pidctl.kill_tree)
            return subprocess.CompletedProcess(argv, p.returncode, out, err)
    except BaseException:
        _count_stopped()
        stop(p)
        raise
    _count_stopped()
    out, err = stop(p)
    if dl is not None and dl.stopped:
        raise Busy(f"{_name(argv)} was stopped: {dl.reason}")
    if own_end <= end:
        raise subprocess.TimeoutExpired(argv, timeout or 0.0, out, err)
    raise Busy(f"{_name(argv)} was stopped: the request's deadline passed")


def _feed(p: subprocess.Popen, input: str | bytes) -> None:
    """Write ``input`` on a thread of its own. ``communicate`` called again after its timeout never sends
    what the pipe had no room for, nor closes it, so a child slow to read would wait for it for good."""
    pipe, p.stdin = p.stdin, None
    if isinstance(input, str):
        input.encode(pipe.encoding, pipe.errors)    # what can't be sent is refused here, not on the thread

    def write() -> None:
        with contextlib.suppress(OSError), pipe:    # the child may end without reading it all
            pipe.write(input)

    threading.Thread(target=write, name="brindle-read-input", daemon=True).start()


# The reads running now. Each runs in its own session, beyond the reach of the
# hangup that ends this process (the sidebar's, when tmux closes its pane), so
# this process stops them as it exits, or nothing would.
_reads: set[subprocess.Popen] = set()
_reads_lock = threading.Lock()


@atexit.register
def _stop_reads_at_exit() -> None:
    with _reads_lock:
        left = list(_reads)
    for p in left:
        _end_group(p.pid, pidctl.kill_tree)
    for p in left:
        try:
            p.wait(timeout=GRACE)
        except subprocess.TimeoutExpired:
            pass


def exit_on_hangup() -> None:
    """Exit normally on SIGHUP and SIGTERM, so a long-lived process (the
    sidebar) stops its running reads on the way out instead of dying with
    them still running. Call it from the main thread."""
    def _exit(signum: int, frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _exit)
    if not pidctl.WINDOWS:     # which has no SIGHUP
        signal.signal(signal.SIGHUP, _exit)


def _end_group(pid: int, end: Callable[[int], None]) -> None:
    try:
        end(pid)
    except (ProcessLookupError, PermissionError):
        pass


def stop(p: subprocess.Popen, grace: float | None = None) -> tuple[Any, Any]:
    """Stop a read started in its own session: SIGTERM to its whole group,
    so git can remove its lock files, then SIGKILL to whatever is left after
    ``grace`` seconds. Returns what it had printed."""
    grace = GRACE if grace is None else grace
    out = err = None
    _end_group(p.pid, pidctl.terminate_tree)
    try:
        out, err = p.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    _end_group(p.pid, pidctl.kill_tree)   # the leader may be gone and a child of it not
    if p.returncode is None or out is None:
        try:
            out, err = p.communicate(timeout=grace)
        except subprocess.TimeoutExpired:   # a grandchild that left the group holds the pipe
            p.kill()
            for f in (p.stdout, p.stderr):
                if f is not None:
                    f.close()
            p.wait()
    return out, err


def shell_output(command: str, stdin_text: str, limit: float) -> str:
    """Run the user's status line with the platform shell and forward its stdout."""
    try:
        proc = subprocess.run(command, shell=True, input=stdin_text, capture_output=True,
                              text=True, timeout=limit)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout


def action(argv: list[str] | str, *, cwd: Any = None, env: dict[str, str] | None = None,
           input: str | bytes | None = None, text: bool = True, timeout: float | None = None,
           wait: float | None = None, no_terminal: bool = False) -> subprocess.CompletedProcess:
    """Run a command that changes something, like
    ``subprocess.run(capture_output=True)``. ``no_terminal``: in a session of
    its own, so nothing it starts can ask at the terminal. It may wait for room before it
    starts: until the request's deadline (then Busy, and nothing was done),
    or with no deadline up to ``wait`` seconds (ACTION_WAIT), after which it
    starts regardless. Once started, no deadline stops it, nor anything else
    the request starts after it (Deadline.committed); ``timeout`` is the
    caller's own hard limit, as with ``subprocess.run``. It runs at normal
    priority: someone waits on it (a setup command, a merge and its hooks)."""
    _guard(argv)
    encoding = _encoding(text, input)
    dl = _live()
    if dl is not None:
        _admit(dl.at, dl, False, _name(argv))
        dl.committed = True      # admitted: the rest of the request is its transaction
    else:
        _admit(time.monotonic() + (ACTION_WAIT if wait is None else wait), None, False,
               _name(argv), start_anyway=True)
    try:
        if timeout is None or not no_terminal or sys.platform == "win32":
            return subprocess.run(argv, cwd=cwd, env=env, text=text, input=input,
                                  capture_output=True, timeout=timeout, start_new_session=no_terminal, **encoding)
        # In a session of its own: on expiry stop its whole process group, or a
        # descendant holding the output pipes would keep this call waiting.
        with subprocess.Popen(argv, cwd=cwd, env=env, text=text, stdin=subprocess.PIPE if input is not None else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                              **encoding) as proc:
            try:
                out, err = proc.communicate(input, timeout=timeout)
            except BaseException:   # its time is up, or the caller was interrupted (Ctrl-C)
                # The group has a session of its own: no terminal signal reaches it.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                try:
                    proc.communicate(timeout=GRACE)
                except subprocess.TimeoutExpired:   # a descendant that left the group holds the pipes
                    for f in (proc.stdout, proc.stderr):
                        if f is not None:
                            f.close()
                    proc.wait()
                raise
            return subprocess.CompletedProcess(argv, proc.returncode, out, err)
    finally:
        _release()


# -- job sandboxing and trusted wrapper ---------------------------------------


def boot_id() -> str:
    """Return the current OS boot identifier for process identity verification."""
    global _libc
    if sys.platform == "darwin":
        try:
            if _libc is None:
                _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            buf = ctypes.create_string_buffer(64)
            size = ctypes.c_size_t(ctypes.sizeof(buf))
            if _libc.sysctlbyname(
                b"kern.bootsessionuuid",
                buf,
                ctypes.byref(size),
                None,
                ctypes.c_size_t(0),
            ) == 0:
                val = buf.value.decode("ascii", "replace").strip()
                if val:
                    return val
        except (OSError, AttributeError):
            pass
        return "darwin-boot"
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
                val = f.read().strip()
                if val:
                    return val
        except OSError:
            pass
        return "linux-boot"
    return "local-boot"


def _path_aliases(path: str) -> list[str]:
    full = os.path.normpath(os.path.expanduser(str(path)))
    real = os.path.realpath(full)
    return [full] if real == full else [full, real]


def _seatbelt_quote(path: str) -> str:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _seatbelt_subpaths(paths: Any) -> str:
    seen: dict[str, None] = {}
    for p in paths:
        if not p:
            continue
        for alias in _path_aliases(str(p)):
            seen.setdefault(alias, None)
    return "".join(f"(subpath {_seatbelt_quote(a)})" for a in seen)


def _seatbelt_literals(paths: Any) -> str:
    seen: dict[str, None] = {}
    for p in paths:
        if not p:
            continue
        for alias in _path_aliases(str(p)):
            seen.setdefault(alias, None)
    return "".join(f"(literal {_seatbelt_quote(a)})" for a in seen)


TRUSTED_MACOS_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def trusted_sandbox_launcher(platform: str) -> tuple[str | None, str | None]:
    """Return ``(launcher_path, refusal_reason)`` for a verified trusted OS sandbox launcher."""
    if platform == "darwin":
        try:
            st = os.lstat(TRUSTED_MACOS_SANDBOX_EXEC)
        except OSError:
            return None, (
                "macOS Seatbelt (/usr/bin/sandbox-exec) is not installed; "
                "run this command in the worker's native shell"
            )
        if (
            os.path.islink(TRUSTED_MACOS_SANDBOX_EXEC)
            or not os.path.isfile(TRUSTED_MACOS_SANDBOX_EXEC)
            or not os.access(TRUSTED_MACOS_SANDBOX_EXEC, os.X_OK)
            or st.st_uid != 0
        ):
            return None, (
                "macOS Seatbelt (/usr/bin/sandbox-exec) is not a trusted root-owned executable; "
                "run this command in the worker's native shell"
            )
        return TRUSTED_MACOS_SANDBOX_EXEC, None
    return None, (
        f"platform {platform!r} has no verified OS sandbox enforcement for daemon jobs; "
        "run this command in the worker's native shell"
    )


def _seatbelt_prefixes(paths: Any) -> str:
    seen: list[str] = []
    for raw in paths:
        if not raw:
            continue
        p = os.path.normpath(str(raw))
        r = os.path.realpath(p)
        for cand in (p, r):
            if cand not in seen:
                seen.append(cand)
    return " ".join(f"(prefix {_seatbelt_quote(p)})" for p in seen)


def seatbelt_profile(
    *,
    worktree_root: str,
    write_roots: Any = (),
    cache_roots: Any = (),
    read_denies: Any = (),
    read_roots: Any | None = None,
    write_denies: Any = (),
    allow_network: bool = False,
) -> str:
    """Build a macOS Seatbelt profile enforcing write, read, network, and IPC confinement."""
    parts = ["(version 1)(allow default)"]
    if not allow_network:
        parts.append("(deny network*)")
    parts.append(
        "(deny ipc-posix-shm-write* ipc-sysv* appleevent-send "
        "mach-register mach-priv* mach-lookup)"
    )
    parts.append(
        '(allow mach-lookup'
        ' (global-name "com.apple.bsd.dirhelper")'
        ' (global-name "com.apple.cfprefsd.agent")'
        ' (global-name "com.apple.cfprefsd.daemon")'
        ' (global-name "com.apple.diagnosticd")'
        ' (global-name "com.apple.logd")'
        ' (global-name "com.apple.logd.events")'
        ' (global-name "com.apple.runningboard")'
        ' (global-name "com.apple.secinitd")'
        ' (global-name "com.apple.system.DirectoryService.libinfo_v1")'
        ' (global-name "com.apple.system.logger")'
        ' (global-name "com.apple.system.notification_center")'
        ' (global-name "com.apple.system.opendirectoryd.libinfo")'
        ' (global-name "com.apple.system.opendirectoryd.membership")'
        ' (global-name "com.apple.trustd")'
        ' (global-name "com.apple.trustd.agent")'
        ' (global-name "com.apple.xpc.activity.unmanaged")'
        ' (local-name "com.apple.cfprefsd.agent"))'
    )
    parts.append('(deny process-exec* (literal "/usr/bin/security"))')
    parts.append("(deny file-write*)")
    dev_nodes = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/dtracehelper", "/dev/tty")
    parts.append(f"(allow file-write* {_seatbelt_literals(dev_nodes)})")
    writable = _seatbelt_subpaths([*cache_roots, *write_roots])
    if writable:
        parts.append(f"(allow file-write* {writable})")
    protected_writes = _seatbelt_subpaths([*read_denies, *write_denies])
    if protected_writes:
        parts.append(f"(deny file-write* {protected_writes})")
    home_dir = os.path.expanduser("~")
    seeded_prefixes = _seatbelt_prefixes([
        os.path.join(home_dir, ".ssh"),
        os.path.join(home_dir, ".aws"),
        os.path.join(home_dir, ".gnupg"),
    ])
    if seeded_prefixes:
        parts.append(f"(deny file-write* {seeded_prefixes})")
    parts.append('(deny file-write* (regex #"(^|/)\\.brindle/daemon\\.json") (regex #"(^|/)\\.env"))')
    real_wt = os.path.realpath(worktree_root) if worktree_root else ""
    if read_roots is not None and real_wt:
        norm_read_roots = [os.path.realpath(r) for r in read_roots if r]
        if real_wt not in norm_read_roots:
            wt_sub = _seatbelt_subpaths([worktree_root])
            if wt_sub:
                parts.append(f"(deny file-read-data process-exec* {wt_sub})")
            ancestors: list[str] = [worktree_root]
            for r in norm_read_roots:
                if r.startswith(real_wt + os.sep):
                    curr = os.path.dirname(r)
                    while curr and (curr == real_wt or curr.startswith(real_wt + os.sep)):
                        if curr not in ancestors:
                            ancestors.append(curr)
                        if curr == real_wt:
                            break
                        curr = os.path.dirname(curr)
            anc_lit = _seatbelt_literals(ancestors)
            if anc_lit:
                parts.append(f"(allow file-read-data {anc_lit})")
            venv_dir = os.path.join(worktree_root, ".venv")
            allowed_reads = _seatbelt_subpaths([*norm_read_roots, venv_dir])
            if allowed_reads:
                parts.append(f"(allow file-read* file-read-data process-exec* {allowed_reads})")
    denied_reads = _seatbelt_subpaths(read_denies)
    if denied_reads:
        parts.append(f"(deny file-read* file-read-data process-exec* {denied_reads})")
    if seeded_prefixes:
        parts.append(f"(deny file-read* file-read-data process-exec* {seeded_prefixes})")
    parts.append(
        '(deny file-read* file-read-data process-exec* '
        '(regex #"(^|/)\\.brindle/daemon\\.json") (regex #"(^|/)\\.env"))'
    )
    return "".join(parts)


def sandbox_command(
    argv: Any,
    *,
    platform: str,
    worktree_root: str,
    write_roots: Any = (),
    cache_roots: Any = (),
    read_denies: Any = (),
    read_roots: Any | None = None,
    write_denies: Any = (),
    allow_network: bool = False,
) -> list[str]:
    """Wrap ``argv`` in the platform's verified trusted OS sandbox launcher."""
    cmd_list = [str(a) for a in argv]
    launcher, err = trusted_sandbox_launcher(platform)
    if launcher is None:
        raise RuntimeError(err or f"Platform {platform!r} has no supported OS sandbox")
    prof = seatbelt_profile(
        worktree_root=worktree_root,
        write_roots=write_roots,
        cache_roots=cache_roots,
        read_denies=read_denies,
        read_roots=read_roots,
        write_denies=write_denies,
        allow_network=allow_network,
    )
    return [launcher, "-p", prof, *cmd_list]


_WRAPPER_POST_EOF_HOOK = ""

_JOB_TRAMPOLINE_SCRIPT = "\n".join([
    "import contextlib, fcntl, json, os, signal, sys",
    "go_fd = int(sys.argv[1])",
    "fd = int(sys.argv[2])",
    "target_env = json.loads(sys.argv[3])",
    "target = sys.argv[4:]",
    "fcntl.fcntl(go_fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)",
    "fcntl.fcntl(fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)",
    "def _abort_sig(signum, _frame):",
    "    with contextlib.suppress(OSError):",
    "        os.write(fd, json.dumps({'error': f'interrupted by signal {signum}'}).encode('utf-8'))",
    "    os._exit(128 + signum)",
    "for _s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):",
    "    signal.signal(_s, _abort_sig)",
    "try:",
    "    os.write(fd, b'\\x00')",
    "    release = os.read(go_fd, 1)",
    "    os.close(go_fd)",
    "    if release != b'\\x01':",
    "        os._exit(126)",
    "    os.execve(target[0], target, target_env)",
    "except BaseException as exc:",
    "    with os.fdopen(fd, 'wb', closefd=True) as f:",
    "        f.write(json.dumps({'error': str(exc)}).encode('utf-8'))",
    "    raise SystemExit(127)",
])


_JOB_CONTROL_WAIT = 5.0

_JOB_WRAPPER_SCRIPT = """
import atexit, contextlib, hmac, json, os, secrets, select, signal, socket, subprocess, sys, tempfile, threading, time

def _write_state(path, state, durable=False):
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".wrapper-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
            if durable:
                f.flush()
                os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        if durable:
            folder_fd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(folder_fd)
            finally:
                os.close(folder_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise

def _fail_startup(detail):
    sys.stdout.write(json.dumps({"ok": False, "error": detail}) + "\\n")
    sys.stdout.flush()
    raise SystemExit(1)

def _terminate_and_fail(proc, fallback_prefix, explicit_detail=""):
    out_text = ""
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
    elif not explicit_detail and proc.stdout is not None:
        with contextlib.suppress(Exception):
            rlist, _, _ = select.select([proc.stdout.fileno()], [], [], 0.0)
            if rlist:
                out_text = os.read(proc.stdout.fileno(), 4096).decode("utf-8", "replace").strip()
    if proc.stdout is not None:
        with contextlib.suppress(Exception):
            proc.stdout.close()
    rc = proc.wait()
    detail = explicit_detail or out_text or f"{fallback_prefix} (exit {rc})"
    _fail_startup(detail)

if not hasattr(select, "kqueue") or not hasattr(select, "KQ_FILTER_PROC") or not hasattr(select, "KQ_NOTE_EXEC"):
    _fail_startup("platform lacks kqueue KQ_NOTE_EXEC positive exec verification")

cfg = json.loads(sys.stdin.readline())
wrapper_id = cfg["wrapper_id"]
state_path = cfg["wrapper_state_path"]
log_path = cfg["log_path"]
max_log_bytes = int(cfg.get("max_log_bytes", 16777216))
boot_val = cfg["boot_id"]
cwd = cfg["cwd"]
cmd = cfg["argv"]
probe_cmd = cfg.get("probe_argv") or []
child_env = cfg["env"]
trampoline_script = cfg["trampoline_script"]
post_eof_hook = cfg.get("post_eof_hook") or ""
control_wait = cfg["control_wait"]

if probe_cmd:
    try:
        probe = subprocess.run(
            probe_cmd,
            cwd=cwd,
            env={},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        _fail_startup(str(exc))
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or f"sandbox launcher exited {probe.returncode}").strip()
        _fail_startup(detail)

control_dir = tempfile.mkdtemp(prefix="bjw-", dir="/tmp")
control_path = os.path.join(control_dir, "control")
control_key = secrets.token_hex(32)
control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

@atexit.register
def _close_control():
    control.close()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(control_path)
    os.rmdir(control_dir)

try:
    control.bind(control_path)
    control.listen()
except OSError as exc:
    _fail_startup(f"could not open the private job control socket: {exc.strerror}")

received_sig = [None]
child_ref = [None]

def _on_sig(signum, _frame):
    received_sig[0] = signum
    c = child_ref[0]
    if c is not None and c.poll() is None:
        with contextlib.suppress(OSError):
            c.send_signal(signum)

for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(_sig, _on_sig)

env_json = json.dumps(child_env)
go_r, go_w = os.pipe()
exec_r, exec_w = os.pipe()
anchor_r, anchor_w = os.pipe()
anchor_pid = os.fork()
if anchor_pid == 0:
    os.setpgid(0, 0)
    for fd in (0, 1, 2, anchor_w, go_r, go_w, exec_r, exec_w):
        os.close(fd)
    os.read(anchor_r, 1)
    os._exit(0)
os.close(anchor_r)
os.setpgid(anchor_pid, anchor_pid)
pgid = anchor_pid
anchor_watch = select.kqueue()
anchor_watch.control([select.kevent(
    anchor_pid, filter=select.KQ_FILTER_PROC,
    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
    fflags=select.KQ_NOTE_EXIT,
)], 0)
anchor_exited = False
group_signaled = False

def _reap_anchor():
    anchor_watch.close()
    os.close(anchor_w)
    with contextlib.suppress(ChildProcessError):
        os.waitpid(anchor_pid, 0)

def _signal_anchored_group(deadline=None):
    # Observe anchor exit without reaping it, so the group ID stays reserved
    # until after the outcome is published.
    global anchor_exited, group_signaled
    if group_signaled:
        return False
    anchor_exited = anchor_exited or bool(anchor_watch.control([], 1, 0))
    if anchor_exited or os.getpgid(anchor_pid) != pgid:
        return False
    if deadline is not None and not time.monotonic() < deadline:
        return False
    os.killpg(pgid, signal.SIGKILL)
    group_signaled = True
    return True
if len(cmd) >= 4 and cmd[1] == "-p":
    launch_cmd = [
        *cmd[:3],
        sys.executable,
        "-I",
        "-S",
        "-c",
        trampoline_script,
        str(go_r),
        str(exec_w),
        env_json,
        *cmd[3:],
    ]
else:
    launch_cmd = [sys.executable, "-I", "-S", "-c", trampoline_script, str(go_r), str(exec_w), env_json, *cmd]

try:
    child = subprocess.Popen(
        launch_cmd,
        cwd=cwd,
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        close_fds=True,
        pass_fds=(go_r, exec_w),
        process_group=pgid,
    )
except OSError as exc:
    for _fd in (go_r, go_w, exec_r, exec_w):
        with contextlib.suppress(OSError):
            os.close(_fd)
    _fail_startup(str(exc))

child_ref[0] = child
startup_complete = False

@atexit.register
def _cleanup_failed_start():
    if startup_complete:
        return
    with contextlib.suppress(OSError):
        _signal_anchored_group()
    with contextlib.suppress(OSError):
        child.kill()
    child.wait()
    _reap_anchor()

if received_sig[0] is not None and child.poll() is None:
    with contextlib.suppress(OSError):
        child.send_signal(received_sig[0])

os.close(go_r)
os.close(exec_w)

marker = b""
try:
    marker = os.read(exec_r, 1)
except OSError:
    marker = b""

if marker != b"\\x00":
    with contextlib.suppress(OSError):
        os.close(go_w)
    with contextlib.suppress(OSError):
        os.close(exec_r)
    with contextlib.suppress(OSError):
        _signal_anchored_group()
    _terminate_and_fail(child, "confined launch failed before ready gate")

kq = None
kq_attached = False
kq_err = ""
try:
    kq = select.kqueue()
    ev_reg = select.kevent(
        child.pid,
        filter=select.KQ_FILTER_PROC,
        flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT,
        fflags=select.KQ_NOTE_EXEC | select.KQ_NOTE_EXIT,
    )
    kq.control([ev_reg], 0)
    kq_attached = True
except OSError as exc:
    kq_attached = False
    kq_err = str(exc)

pre_release_dead = child.poll() is not None
cancelled = received_sig[0] is not None
released = False
if kq_attached and not pre_release_dead and not cancelled:
    try:
        released = os.write(go_w, b"\\x01") == 1
    except OSError as exc:
        released = False
        kq_err = kq_err or str(exc)
with contextlib.suppress(OSError):
    os.close(go_w)

if not released:
    with contextlib.suppress(OSError):
        os.close(exec_r)
    if kq is not None:
        with contextlib.suppress(OSError):
            kq.close()
    reason = kq_err or (
        f"confined launch interrupted by signal {received_sig[0]}"
        if cancelled
        else "kqueue exec watcher registration failed before release"
    )
    with contextlib.suppress(OSError):
        _signal_anchored_group()
    _terminate_and_fail(child, "confined launch aborted before release", reason)

rest_chunks = []
try:
    while True:
        piece = os.read(exec_r, 4096)
        if not piece:
            break
        rest_chunks.append(piece)
finally:
    with contextlib.suppress(OSError):
        os.close(exec_r)
rest = b"".join(rest_chunks)

if post_eof_hook:
    exec(post_eof_hook, {"child": child, "os": os, "select": select, "rest": rest})

exec_confirmed = False
if not rest and received_sig[0] is None and kq is not None:
    try:
        events = kq.control([], 1)
        if events and (events[0].fflags & select.KQ_NOTE_EXEC):
            exec_confirmed = True
    except OSError:
        exec_confirmed = False
if kq is not None:
    with contextlib.suppress(OSError):
        kq.close()

if rest or not exec_confirmed or received_sig[0] is not None:
    err_detail = ""
    if rest:
        with contextlib.suppress(Exception):
            err_detail = str(json.loads(rest.decode("utf-8", "replace")).get("error") or "")
    if not err_detail and received_sig[0] is not None:
        err_detail = f"confined launch interrupted by signal {received_sig[0]}"
    with contextlib.suppress(OSError):
        _signal_anchored_group()
    _terminate_and_fail(child, "confined launch terminated before target exec", err_detail)

pid = os.getpid()
created_at = cfg["process_created_at"]

outcome_lock = threading.Lock()
output_ended = False

os.makedirs(os.path.dirname(log_path), mode=0o700, exist_ok=True)
log_fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
log_inode = os.fstat(log_fd).st_ino

state = {
    "wrapper_id": wrapper_id,
    "pid": pid,
    "pgid": pgid,
    "child_pids": [child.pid],
    "process_created_at": created_at,
    "boot_id": boot_val,
    "control_socket": control_path,
    "control_key": control_key,
    "log_path": log_path,
    "log_inode": log_inode,
    "log_truncated": 0,
    "running": True,
    "exit_code": None,
    "term_signal": None,
    "finished_at": None,
}
_write_state(state_path, state)

def _deliver_kill(conn):
    conn.settimeout(control_wait)
    with conn.makefile("rb") as request:
        payload = json.loads(request.readline(2048))
    if not isinstance(payload, dict):
        return
    key = payload.get("key")
    claim = payload.get("claim_id")
    deadline = payload.get("deadline")
    if (not isinstance(key, str) or not key.isascii() or not hmac.compare_digest(key, control_key)
            or not isinstance(claim, str) or not claim
            or not isinstance(deadline, (int, float))):
        return
    with outcome_lock:
        if (not state["running"] or not time.monotonic() < deadline
                or (output_ended and child.poll() is not None)):
            return
        # The wrapper owns the anchor, and only this lock permits it to be
        # reaped. Its PID cannot be recycled between the check and signal.
        if not _signal_anchored_group(deadline):
            return
        if cfg.get("after_signal_hook"):
            exec(cfg["after_signal_hook"], {"os": os})
        state.update(running=False, group_killed=True, claim_id=claim,
                     term_signal=int(signal.SIGKILL), finished_at=time.time())
        _write_state(state_path, state, durable=True)
    conn.sendall(b"1")

def _serve_control():
    while True:
        try:
            conn, _ = control.accept()
        except OSError:
            return
        with conn, contextlib.suppress(OSError, ValueError):
            _deliver_kill(conn)

ack = json.dumps({
    "ok": True,
    "pid": pid,
    "pgid": pgid,
    "child_pid": child.pid,
    "process_created_at": created_at,
    "boot_id": boot_val,
    "log_inode": log_inode,
}) + "\\n"
# The persisted state is the startup receipt if the daemon disappeared.
with contextlib.suppress(OSError):
    os.write(1, ack.encode("utf-8"))

devnull = os.open(os.devnull, os.O_RDWR)
os.dup2(devnull, 0)
os.dup2(devnull, 1)
os.close(devnull)
threading.Thread(target=_serve_control, daemon=True).start()
startup_complete = True

written = 0
truncated = 0
rc = None
reason = None
try:
    if child.stdout is not None:
        out_fd = child.stdout.fileno()
        while True:
            chunk = os.read(out_fd, 4096)
            if not chunk:
                break
            if written < max_log_bytes:
                room = max_log_bytes - written
                piece = chunk[:room]
                os.write(log_fd, piece)
                written += len(piece)
                if len(chunk) > room and not truncated:
                    truncated = 1
            elif not truncated:
                truncated = 1
            if truncated and not state["log_truncated"]:
                with outcome_lock:
                    state["log_truncated"] = 1
                    _write_state(state_path, state)
    with outcome_lock:
        output_ended = True
    rc = child.wait()
except Exception as exc:
    msg = f"brindle job wrapper launch error: {exc}\\n".encode("utf-8", "replace")
    if written < max_log_bytes:
        os.write(log_fd, msg[:max_log_bytes - written])
    reason = str(exc)
finally:
    with contextlib.suppress(OSError):
        os.close(log_fd)
    with outcome_lock:
        state["log_truncated"] = truncated
        if state["running"] and rc is not None:
            state.update(running=False, finished_at=time.time(), reason=reason,
                         exit_code=rc if rc >= 0 else None,
                         term_signal=-rc if rc < 0 else (received_sig[0] if rc else None))
        if not state["running"]:
            _write_state(state_path, state, durable=True)
            _reap_anchor()
"""


_WRAPPER_WAITERS: dict[str, tuple[subprocess.Popen, threading.Event]] = {}
_WRAPPER_WAITERS_LOCK = threading.Lock()
_WRAPPER_AFTER_SIGNAL_HOOK = ""


class JobWrapperLaunchUncertain(RuntimeError):
    """The startup pipe failed after the wrapper was allowed to start."""


def wait_job_wrapper(wrapper_id: str, max_wait: float = 10.0) -> bool:
    """Wait for a launched job wrapper process to complete via its completion event."""
    with _WRAPPER_WAITERS_LOCK:
        entry = _WRAPPER_WAITERS.get(wrapper_id)
    if entry is None:
        return False
    _, done_event = entry
    return done_event.wait(max_wait)


def terminate_job_wrapper(*, control_socket: str, control_key: str, claim_id: str, pid: int) -> None:
    """Deliver one authenticated request to the wrapper that owns the group."""
    import json
    import socket
    from brindle.daemon.peer import peer_pid

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(_JOB_CONTROL_WAIT)
        deadline = time.monotonic() + _JOB_CONTROL_WAIT
        conn.connect(control_socket)
        if peer_pid(conn) != pid:
            raise PermissionError("Wrapper control peer changed")
        conn.sendall(json.dumps({
            "key": control_key, "claim_id": claim_id, "deadline": deadline,
        }).encode() + b"\n")
        conn.recv(1)


def start_job_wrapper(
    sandboxed_argv: Any,
    *,
    wrapper_id: str,
    wrapper_state_path: str,
    log_path: str,
    cwd: str,
    env: Any,
    boot_id_val: str | None = None,
    max_log_bytes: int = 16 * 1024 * 1024,
    before_release: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Launch the trusted job wrapper in a dedicated session via :func:`start` and wait for confirmed sandbox startup."""
    import json

    if pidctl.WINDOWS:     # trusted_sandbox_launcher refuses first: the wrapper is macOS's
        raise RuntimeError("Daemon jobs are not supported on Windows yet")
    cmd_list = [str(a) for a in sandboxed_argv]
    probe_argv: list[str] = []
    if len(cmd_list) >= 3 and cmd_list[0] == TRUSTED_MACOS_SANDBOX_EXEC and cmd_list[1] == "-p":
        probe_argv = [cmd_list[0], cmd_list[1], cmd_list[2], "/usr/bin/true"]

    b_id = boot_id_val or boot_id()
    proc = start(
        [sys.executable, "-I", "-S", "-c", _JOB_WRAPPER_SCRIPT],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )
    done_event = threading.Event()
    with _WRAPPER_WAITERS_LOCK:
        _WRAPPER_WAITERS[wrapper_id] = (proc, done_event)

    def _watch_exit() -> None:
        try:
            proc.wait()
        finally:
            done_event.set()

    watcher = threading.Thread(target=_watch_exit, name=f"job-wrapper-wait-{wrapper_id}", daemon=True)
    watcher.start()

    payload = {
        "wrapper_id": wrapper_id,
        "control_wait": _JOB_CONTROL_WAIT,
        "wrapper_state_path": wrapper_state_path,
        "log_path": log_path,
        "max_log_bytes": max_log_bytes,
        "boot_id": b_id,
        "process_created_at": time.time(),
        "cwd": cwd,
        "argv": cmd_list,
        "probe_argv": probe_argv,
        "trampoline_script": _JOB_TRAMPOLINE_SCRIPT,
        "post_eof_hook": _WRAPPER_POST_EOF_HOOK,
        "after_signal_hook": _WRAPPER_AFTER_SIGNAL_HOOK,
        "env": {str(k): str(v) for k, v in dict(env).items()},
    }
    released = False
    try:
        assert proc.stdin is not None and proc.stdout is not None
        from brindle.daemon import process_probe

        wrapper_birth = process_probe.birth(proc.pid)
        if before_release is not None:
            before_release({
                "pid": proc.pid,
                "boot_id": b_id,
                "process_created_at": payload["process_created_at"],
                "wrapper_birth": wrapper_birth,
            })
        config_line = json.dumps(payload) + "\n"
        released = True
        proc.stdin.write(config_line)
        proc.stdin.flush()
        proc.stdin.close()
        line = proc.stdout.readline()
    except OSError as exc:
        if released:
            raise JobWrapperLaunchUncertain("Job wrapper startup acknowledgement interrupted") from exc
        raise
    finally:
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
    if not line:
        if proc.poll() is None:
            raise JobWrapperLaunchUncertain("Job wrapper startup acknowledgement missing")
        raise RuntimeError(
            "OS sandbox wrapper exited before confirming confinement; run this command in the worker's native shell"
        )
    info = json.loads(line)
    if not isinstance(info, dict) or not info.get("ok"):
        detail = info.get("error") if isinstance(info, dict) else repr(info)
        raise RuntimeError(
            f"OS sandbox launcher failed to establish confinement ({detail}); "
            "run this command in the worker's native shell"
        )
    info["wrapper_birth"] = wrapper_birth
    return info
