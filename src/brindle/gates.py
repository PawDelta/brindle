"""Merge gates: what must hold before an agent may merge a worker's branch.

Checked by the ``merge_workspace`` MCP tool, in the worker's worktree:
1. Everything is committed.
2. A reviewer agent approved this exact commit (``review`` in the repo config;
   by default only in autopilot sessions). New commits need a new review.
3. pre-commit (the framework) passes over the branch's changes, when the repo
   has a ``.pre-commit-config.yaml``. Plain git hooks already ran when each
   commit was made.
4. The branch passes the worker's profile rule packs (``brindle.rule_checks``).
5. Every command in ``checks`` exits 0.

brindle runs these itself, so "done" means verified, not just claimed. People
merging with ``brindle merge`` aren't gated: that's their own call.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext

import shutil
from dataclasses import dataclass, field

from brindle import (
    autopilot, build_caches, check_scope, check_share, check_timing, duration_rerun, filelock, git, private_file,
    workspaces,
)
from brindle.config import RepoConfig
from brindle.db import DB, Workspace


@dataclass
class Report:
    ok: bool = True
    passed: list[str] = field(default_factory=list)
    problem: str | None = None
    sha: str | None = None        # the commit the gates checked

    def fail(self, problem: str) -> "Report":
        self.ok, self.problem = False, problem
        return self

    def summary(self) -> str:
        return "; ".join(self.passed) if self.passed else "no gates configured"


def head(ws: Workspace) -> str:
    return git.out(["rev-parse", "HEAD"], ws.path)


Abandoned = autopilot.CheckCancelled   # raised when a run's ``cancel`` turns true


class _GaveWay(Exception):
    """A warm run that hadn't started its command let go of its slot and its
    tree lock for a check someone needs. ``run_checked`` starts it over."""


def _giving_way(cancel, asked):
    """``cancel`` for a warm run's waits, which also ends them (``_GaveWay``) once ``asked()``."""
    def check() -> bool:
        if cancel is not None and cancel():
            return True
        if asked():
            raise _GaveWay
        return False
    return check


def run_checked(db: DB, ws: Workspace, cmd: str, env: dict[str, str], timeout: int,
                cancel=None, full: bool = False, against: tuple[str, list[str]] | None = None, *,
                kind: check_share.CheckKind = "review", session_id: str | None = None) -> tuple[bool, str]:
    """Run or reuse a check and retain its conclusive outcome for the worker task."""
    while True:
        try:
            ok, out = _run_checked(db, ws, cmd, env, timeout, cancel, full, against, kind=kind, session_id=session_id)
            break
        except _GaveWay:
            continue   # a warm run let another check go first: line up again, and reuse its result if it can
    if not timed_out(out):
        db.record_task_check(ws.id, cmd, ok)
    return ok, out


def _run_checked(db: DB, ws: Workspace, cmd: str, env: dict[str, str], timeout: int,
                 cancel=None, full: bool = False, against: tuple[str, list[str]] | None = None, *,
                 kind: check_share.CheckKind = "review", session_id: str | None = None) -> tuple[bool, str]:
    """Run ``cmd`` in ``ws``, or reuse the cached PASSING result for the same
    (repo, tree sha, command) if the tree was clean when that result was
    cached: an identical tree hits in any workspace, or the supervisor's
    checkout after a merge. A dirty tree always runs fresh and is never cached, since the
    result then reflects more than just the commit at ``sha``. A failure or
    timeout is never cached either, so a retry always re-runs it; and a
    result is only cached if the sha and clean state still hold *after* the
    command ran, in case it took long enough for something else to commit or
    leave files behind.

    ``cancel`` (optional) is polled while waiting for the lock or a slot and
    while the command runs; once it is true the run is given up and
    ``Abandoned`` raised, so a run nobody wants any more frees its slot.

    A process that waited on the lock while the holder failed or timed out
    reuses that outcome instead of re-running the whole command.

    On a worker's branch a scoped check (``brindle.check_scope``) runs only
    what the branch's changes reach, or nothing; the result is recorded for
    ``cmd`` all the same, and cached by tree for the command that actually ran.
    ``against`` (merge base, changed files) scopes it by that diff instead, in
    any workspace (the run before a PR, the session checkout after a sync);
    ``full`` never narrows it. A narrowed run on a tree whose full run of
    ``cmd`` already passed reuses that pass."""
    # Taken before the git calls below, which can be slow on a loaded
    # machine: a holder that finished after we arrived still counts.
    waiting_since = time.time()
    sha = head(ws)
    diff = None if full else against if against is not None else check_scope.changed_files(db, ws)
    if diff is not None:   # a script can narrow itself; the gate never trusts that for the cache
        env = {**env, "BRINDLE_CHANGED_FILES": "\n".join(diff[1])}
    dirty = bool(git.dirty_files(ws.path))
    run = _scoped(ws, cmd, diff, None if dirty else sha, worker=diff is not None and against is None)
    if run is None:
        out = f"{check_scope.SKIPPED}{ws.branch} changes nothing this check covers"
        db.set_check(ws.id, sha, cmd, True, out)
        return True, out
    # A narrowed run (or one given BRINDLE_CHANGED_FILES so a script can narrow itself)
    # is cached by its diff, so its pass never satisfies a full run.
    ident = run if diff is None else run + "\n" + "\n".join(diff[1])
    if dirty:
        if session_id is None:
            session_id = check_share.owning_session(db, ws)
        return _run_queued(db, ws, run, env, timeout, cancel, kind=kind, session_id=session_id)
    # One run at a time per (workspace, commit, command): a check warmed when
    # the worker reported, a reviewer's summary and the merge gate can all
    # want the same result at once; the later ones wait, then reuse it.
    tree = git.out(["rev-parse", f"{sha}^{{tree}}"], ws.path)
    if ident != cmd and (passed := db.get_tree_check(ws.repo_root, tree, cmd)) is not None and passed["ok"]:
        db.set_check(ws.id, sha, cmd, True, passed["output"] or "")   # the whole check passed: so does any part
        return True, passed["output"] or ""
    with _check_lock(ws.repo_root, tree, ident, cancel, kind=kind) as result_file:
        cached = db.get_tree_check(ws.repo_root, tree, ident)
        if cached is not None and cached["ok"]:
            db.set_check(ws.id, sha, cmd, True, cached["output"] or "")
            return True, cached["output"] or ""
        if (shared := _read_outcome(result_file, waiting_since)) is not None:
            return shared
        if session_id is None:
            session_id = check_share.owning_session(db, ws)
        lock_key = _check_key(ws.repo_root, tree, ident)
        ok, out = _run_recorded(db, ws, run, env, timeout, cancel, sha, kind=kind, session_id=session_id,
                                lock_key=lock_key)
        if head(ws) == sha and not git.dirty_files(ws.path):
            if ok:
                db.set_tree_check(ws.repo_root, tree, ident, ok, out)
                db.set_check(ws.id, sha, cmd, ok, out)
            else:
                _write_outcome(result_file, ok, out)
        return ok, out


def _repo_config(ws: Workspace):
    """``ws``'s repo settings as its base branch has them; None when they don't load."""
    from brindle.config import load_repo_config

    try:
        return load_repo_config(ws.repo_root, branch=ws.base_branch)
    except ValueError:
        return None


def _scoped(ws: Workspace, cmd: str, diff, sha: str | None = None, *, worker: bool = False) -> str | None:
    """The command to run for check ``cmd`` in ``ws`` (None: skip it)."""
    cfg = _repo_config(ws)
    if cfg is None:
        return cmd
    return check_scope.command(ws, cmd, check_scope.inferred(cmd, cfg.scoped_checks), diff,
                               cfg.scoped_checks_max_files, cfg.scoped_checks_max_tests, sha=sha, worker=worker)


def _run_recorded(db: DB, ws: Workspace, run: str, env: dict[str, str], timeout: int, cancel,
                  sha: str, *, kind: check_share.CheckKind = "review",
                  session_id: str | None = None, lock_key: str | None = None) -> tuple[bool, str]:
    """``_run_queued``; a full run of a coverage-scoped check
    (``check_scope.recording``) also records per-test coverage and, when it
    passes on the clean commit ``sha``, leaves the check's coverage map."""
    cfg = _repo_config(ws)
    rec = None if cfg is None else check_scope.recording(ws, run, cfg)
    if rec is None:
        return _run_queued(db, ws, run, env, timeout, cancel, kind=kind, session_id=session_id, lock_key=lock_key)
    try:
        ok, out = _run_queued(db, ws, rec.command, {**env, **rec.env}, timeout, cancel,
                              kind=kind, session_id=session_id, lock_key=lock_key)
        # A duration rerun ran a few tests over the full run's coverage data: keep no map from it.
        if ok and not duration_rerun.reran(out) and head(ws) == sha and not git.dirty_files(ws.path):
            rec.save(ws.path, sha)
        return ok, out
    finally:
        rec.discard()


def _read_outcome(path, since: float) -> tuple[bool, str] | None:
    """The failure another process recorded after ``since`` (while we waited
    for the lock), else None."""
    try:
        data = json.loads(path.read_text())
        if data["finished"] >= since:
            return bool(data["ok"]), str(data["output"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _write_outcome(path, ok: bool, output: str) -> None:
    try:
        path.write_text(json.dumps({"ok": ok, "output": output, "finished": time.time()}))
    except OSError:
        pass


# -- the queue: check runs share the machine -------------------------------------

ROOM_WAIT_MAX = 900.0    # seconds a run holding a slot waits for room before running anyway
SLOT_POLL = 1.0         # seconds between tries for a free slot
SLOW_FACTOR = 2.0        # a run is "far past" its last duration at this multiple of it...
SLOW_FOREIGN_FACTOR = 3.0   # the multiple when the baseline is another branch's run, not this one's
SLOW_MIN_EXTRA = 60.0   # ...and at least this many seconds over
SLOW_TIMEOUT_FRACTION = 0.75   # but never later than this share of check_timeout

_PYTEST_SUMMARY = re.compile(r"^(?:=+ )?(no tests ran|\d+ [a-z]+(?:, \d+ [a-z]+)*) in [\d.]+s\b", re.M)
_IDLE_COUNT = re.compile(r"no tests ran|\d+ (?:deselected|warnings?)")


def _concurrency(ws: Workspace) -> int:
    from brindle.config import load_repo_config

    try:
        return int(load_repo_config(ws.repo_root, branch=ws.base_branch).check_concurrency)
    except (ValueError, TypeError):
        from brindle.config import host_check_concurrency

        return host_check_concurrency()


_place = threading.local()


@contextmanager
def queue_place(since: float):
    """Check runs this thread starts inside this wait in the check queue as
    if they had arrived at ``since``: each command of one run keeps the run's
    place, and a review keeps the place of the report it is for (#186). An
    enclosing place is kept."""
    outer = getattr(_place, "since", None)
    if outer is None:
        _place.since = since
    try:
        yield
    finally:
        if outer is None:
            _place.since = None


@contextmanager
def _check_slot(limit: int, cancel=None, *, width: int | None = None,
                kind: check_share.CheckKind = "review", session_id: str | None = None):
    """Hold one of ``limit`` machine-wide slots for a check run, waiting for
    one to come free: several branches' full suites at once swap the machine,
    and every run then takes hours. The slots are lock files under the brindle
    home, so every brindle process (the merge gate, ``_review-after-checks``,
    ``_warm-checks``, milestone checks) shares them, and a process that dies
    gives its slot back. Rank sessions and check kinds under a shared
    admission lock so the next decision sees the new holder. A waiter
    reserves only slots within its own limit. Zero or less means no cap."""
    from brindle.config import brindle_home

    lock_dir = brindle_home() / "locks"
    if limit <= 0:
        if width is None:
            yield None
        else:
            lock_dir.mkdir(parents=True, exist_ok=True)
            with check_share.running_ticket(lock_dir, width=width, kind=kind, session_id=session_id) as publish:
                yield publish
        return
    queue = lock_dir / "check-queue"
    queue.mkdir(parents=True, exist_ok=True)
    since = getattr(_place, "since", None)
    admission = lock_dir / "check-admission.lock"
    resources = ExitStack()
    try:
        files = [resources.enter_context(open(lock_dir / f"check-slot-{i}.lock", "w")) for i in range(limit)]
        with filelock.locked(admission):
            ticket = _enqueue(queue, time.time() if since is None else since, limit,
                              session_id=session_id, kind=kind)
            resources.callback(_dequeue, ticket)
        held = False
        while not held:
            with filelock.locked(admission):
                ahead = _waiting_ahead(queue, ticket.name)
                for f in files[max(ahead, default=0):]:
                    try:
                        filelock.acquire(f, blocking=False)
                    except BlockingIOError:
                        continue
                    recording = (nullcontext() if width is None else check_share.running_ticket(
                        lock_dir, width=width, kind=kind, session_id=session_id))
                    publish = resources.enter_context(recording)
                    check_share.last_start_marker(lock_dir, session_id).touch()
                    _dequeue(ticket)
                    held = True
                    break
            if not held:
                if cancel is not None and cancel():
                    raise Abandoned("slot")
                time.sleep(SLOT_POLL)
        yield publish
    finally:
        with filelock.locked(admission):
            resources.close()


# A ticket's metadata is [RANKING_VERSION, session, kind, queued at]. Bump it with
# any change to these fields or to the order ``_waiting_ahead`` gives: waiters
# rank themselves, so two orders at once could each put the other first.
# Keep it first, with over three fields in all: a process from before versions
# unpacks exactly three and skips the rest, so it never waits for a versioned one.
RANKING_VERSION = 3


class _Ticket:
    """A waiter's place in the check queue: a file named for its arrival and
    slot limit, locked for as long as it waits (an unlocked one is a dead
    waiter's)."""

    def __init__(self, path, f) -> None:
        self.path, self.name, self.file = path, path.name, f


def _enqueue(queue, since: float, limit: int, *, session_id: str | None = None,
             kind: check_share.CheckKind = "review") -> _Ticket:
    name = f"{int(since * 1_000_000):020d}-{limit}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    # Windows can't rename an open file, so the ticket is made under its own name
    # there: until it is locked, being open is what keeps it from being cleared.
    staged = queue / (name if sys.platform == "win32" else "." + name)
    f = open(staged, "w")
    json.dump([RANKING_VERSION, session_id, kind, time.monotonic()], f)
    f.flush()
    filelock.acquire(f)
    if staged.name != name:
        os.replace(staged, queue / name)   # in the queue only once locked, so never taken for dead
    return _Ticket(queue / name, f)


def _dequeue(ticket: _Ticket) -> None:
    if ticket.file.closed:
        return
    if sys.platform == "win32":
        ticket.file.close()   # an open file can't be unlinked there
    try:
        os.unlink(ticket.path)
    except FileNotFoundError:
        pass
    except PermissionError:
        if sys.platform != "win32":
            raise   # on Windows: another look has it open, and a later one clears it
    ticket.file.close()


def _waiting_ahead(queue, mine: str) -> list[int]:
    """Rank live waiters, returning the slot limits reserved ahead of mine."""
    waiters = []
    first = {}
    oldest = {}
    legacy_queue = False
    for name in sorted(os.listdir(queue)):
        if name.startswith("."):
            continue
        try:
            with open(queue / name) as f:
                try:
                    filelock.acquire(f, blocking=False)
                except BlockingIOError:
                    limit = int(name.split("-")[1])
                    metadata = f.read()
                    fields = json.loads(metadata) if metadata else [None]
                    if fields[0] == RANKING_VERSION:
                        _, session, kind, queued = fields
                    else:
                        # Another version's waiter, ranked by other rules. Use
                        # arrival order for the whole queue while one is there:
                        # it is the one order all versions share.
                        legacy_queue = True
                        session, kind, queued = None, "review", 0.0
                    first.setdefault(session, name)
                    oldest[session] = min(oldest.get(session, queued), queued)
                    waiters.append((name, limit, session, kind, queued))
                    continue
                if sys.platform == "win32":
                    f.close()   # an open file can't be unlinked there
                os.unlink(queue / name)   # its waiter died without taking it out
        except (FileNotFoundError, ValueError, IndexError):
            continue
        except PermissionError:
            if sys.platform != "win32":
                raise   # on Windows: its waiter (or another look) has it open
    if len(waiters) < 2:
        return []
    if legacy_queue:
        return [limit for name, limit, *_ in waiters if name < mine]

    counts = {}
    for ticket in check_share.running_tickets():
        counts[ticket.session_id] = counts.get(ticket.session_id, 0) + 1
    now = time.monotonic()
    kinds = ("merge_gate", "milestone", "review", "warm")

    def age(queued):
        return int((now - queued) // check_share.QUEUE_AGE_INTERVAL)

    def level(waiter):
        # A warm run is speculative: it ages up to a review, never to a gate someone waits on.
        highest = kinds.index("review") if waiter[3] == "warm" else 0
        return max(highest, kinds.index(waiter[3]) - age(waiter[4]))

    def in_order(session):
        """One kind's waiters go in order of their runs' arrival. A lower kind
        goes first only once its next waiter's own slot wait has raised it to
        the higher kind's level, and never before an older run of that kind."""
        lines = [deque(w for w in waiters if w[2:4] == (session, kind)) for kind in kinds]
        ordered = []
        while lines := [line for line in lines if line]:
            best = lines[0]
            for line in lines[1:]:
                if level(line[0]) <= level(best[0]) and line[0][0] < best[0][0]:
                    best = line
            ordered.append(best.popleft())
        return ordered

    sessions = []
    for session, arrival in first.items():
        ordered = in_order(session)
        try:
            started = check_share.last_start_marker(queue.parent, session).stat().st_mtime_ns
        except FileNotFoundError:
            started = 0
        # Under sustained arrivals even the least-loaded session rule can
        # starve a waiter. Gradually discount its session's running count, by
        # the wait of the one it would admit: another's would never be spent.
        queued = ordered[0][4]
        levels = age(queued)
        count = max(0, counts.get(session, 0) - levels)
        sessions.append(((count, not levels, queued if levels else started, arrival), ordered))

    ahead = []
    for _, ordered in sorted(sessions, key=lambda entry: entry[0]):
        for name, limit, *_ in ordered:
            if name == mine:
                return ahead
            ahead.append(limit)
    return ahead


def _gate_queued(lock_dir, session_id: str | None, limit: int) -> bool:
    """Whether ``session_id`` has a milestone or merge gate check queued that
    could use any slot a run limited to ``limit`` holds. An unknown session
    owns none, and a run without a limit holds no slot. False too while another
    version's waiter is queued: the queue then goes in arrival order, and a run
    that gave its slot up could get it straight back."""
    if session_id is None or limit <= 0:
        return False
    found = False
    for name, metadata in check_share.live_waiters(lock_dir):
        try:
            fields = json.loads(metadata) if metadata else [None]
            if fields[0] != RANKING_VERSION:
                return False
            _, session, kind, _ = fields
            usable = int(name.split("-")[1]) >= limit
        except (ValueError, IndexError):
            continue   # unreadable: ``_waiting_ahead`` skips it too
        found |= session == session_id and kind in check_share.GATE_KINDS and usable
    return found


def _wait_cancels(cancel, kind: check_share.CheckKind, session_id: str | None, slots: int, lock_key: str | None):
    """``cancel`` for a run's waits before its command starts: without a slot,
    and with one. A warm run's also give way (``_GaveWay``) to a check that
    wants its tree lock, and with a slot to a gate queued in its session too.
    The command itself keeps the plain ``cancel``: one under way is never
    stopped for another check."""
    from brindle.config import brindle_home

    if kind != "warm":
        return cancel, cancel

    def wanted() -> bool:
        return lock_key is not None and marked("check-wanted", lock_key)

    def wanted_or_gate() -> bool:
        return wanted() or _gate_queued(brindle_home() / "locks", session_id, slots)

    return _giving_way(cancel, wanted), _giving_way(cancel, wanted_or_gate)


def _marker_file(kind: str, ws_id: str):
    from brindle.config import brindle_home

    lock_dir = brindle_home() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / (f"{kind}-" + hashlib.sha1(ws_id.encode()).hexdigest()[:16] + ".lock")


def _still_ours(path, f) -> bool:
    """Whether ``path`` on disk is still the file ``f`` holds. Cull deletes old
    lock files while holding them, so after taking a lock check this: a lock on
    an unlinked file excludes nobody, and the caller must reopen."""
    try:
        return os.path.samestat(os.stat(path), os.fstat(f.fileno()))
    except FileNotFoundError:
        return False


def _open_locked(path, *, shared: bool = False):
    """Open ``path`` and lock it (waiting), returning the open file."""
    while True:
        f = open(path, "w")
        try:
            filelock.acquire(f, shared=shared)
            if _still_ours(path, f):
                return f
        except BaseException:
            f.close()
            raise
        f.close()


@contextmanager
def marker(kind: str, ws_id: str, *, shared: bool = True):
    """Mark something of ``kind`` at work on workspace ``ws_id`` for as long
    as this is held (``marked`` tells). The lock goes with a holder that dies.
    With ``shared=False``, holders take turns."""
    with _open_locked(_marker_file(kind, ws_id), shared=shared) as f:
        try:
            yield
        finally:
            filelock.release(f)


def marked(kind: str, ws_id: str) -> bool:
    """Whether anything holds ``marker(kind, ws_id)`` right now."""
    path = _marker_file(kind, ws_id)
    try:
        f = open(path)   # a read never creates the file: no marker, nothing held
    except FileNotFoundError:
        return False
    with f:
        try:
            filelock.acquire(f, blocking=False)
        except BlockingIOError:
            return True
        filelock.release(f)
        return False


def _run_queued(db: DB, ws: Workspace, cmd: str, env: dict[str, str], timeout: int,
                cancel=None, *, kind: check_share.CheckKind = "review",
                session_id: str | None = None, lock_key: str | None = None) -> tuple[bool, str]:
    """Run ``cmd`` once a slot is free (``timeout`` covers the run, not the
    wait). A run that goes far past the command's last passing duration in
    this repo is reported to the supervisor while it is still running.
    ``lock_key`` names the tree lock (``_check_lock``) the caller holds: a
    warm run gives it up while it hasn't started if another check wants it."""
    from brindle.config import host_check_concurrency

    host_slots = host_check_concurrency()
    repo_slots = _concurrency(ws)
    slots = min(repo_slots, host_slots) if repo_slots > 0 else host_slots
    # Only a pytest command reports its durations: a script that runs pytest
    # inside it (check_new_tests) is not rerun over its inner tests.
    reports = revision = None
    if duration_rerun.runs_pytest(cmd) and (revision := _revision(ws)) is not None:
        try:
            reports = private_file.make_temp_dir(prefix="brindle-durations-")
        except OSError:
            reports = None   # no report: no duration rerun, the check runs as before
    try:
        report = None if reports is None else os.path.join(reports, "check.jsonl")
        first_env = env if report is None else {**env, duration_rerun.REPORT_ENV: report}
        ok, out = _run_once(db, ws, cmd, first_env, timeout, cancel, slots, kind=kind,
                             session_id=session_id, lock_key=lock_key)
        if not ok and autopilot.TIMED_OUT in out:
            # A timeout under load says nothing about the code: run once more when
            # there is room, and if it times out again report it as a timeout.
            # That second run is this check's one extra run: no duration rerun follows it.
            # The command has run, so a warm run keeps its tree lock (no ``lock_key``):
            # giving it up would throw the result away.
            ok, out = _run_once(db, ws, cmd, env, timeout, cancel, slots, kind=kind,
                                session_id=session_id, timeout_rerun=True)
            if not ok and autopilot.TIMED_OUT in out:
                out = f"{TIMEOUT_VERDICT} (the machine was too loaded to finish in time)\n{out}"
        elif not ok and report is not None:
            ok, out = _rerun_over_limit(ws, cmd, env, timeout, cancel, slots, report, revision, out,
                                        kind=kind, session_id=session_id)
        return ok, out
    finally:
        if reports is not None:
            shutil.rmtree(reports, ignore_errors=True)


DURATION_RERUN_WAIT_MAX = 180.0   # seconds a duration rerun waits for a quiet machine before it runs anyway
DURATION_RERUN_BUSY_SHARE = 0.75   # "quiet": at most this share of the cores busy


def _revision(ws: Workspace) -> str | None:
    """The commit ``ws`` has checked out, or None when its tree is dirty or
    unreadable: a duration rerun needs a revision both runs can be said to share."""
    try:
        return None if git.dirty_files(ws.path) else head(ws)
    except (git.GitError, OSError):
        return None


def _quiet(ws: Workspace, cancel) -> bool:
    """Wait, at most ``DURATION_RERUN_WAIT_MAX``, until at most
    ``DURATION_RERUN_BUSY_SHARE`` of the cores are busy; whether they got there.
    Meanwhile the branch reads "checks waiting for room" (``checks_state``)."""
    from brindle import spawn

    pause = threading.Event()
    give_up = time.monotonic() + DURATION_RERUN_WAIT_MAX
    if spawn._load() <= DURATION_RERUN_BUSY_SHARE * spawn._cores():
        return True
    with marker("checks-room", ws.id):
        while spawn._load() > DURATION_RERUN_BUSY_SHARE * spawn._cores():
            if cancel is not None and cancel():
                raise Abandoned("duration rerun")
            if time.monotonic() >= give_up:
                return False
            pause.wait(SLOT_POLL)
    return True


def _rerun_over_limit(ws: Workspace, cmd: str, env: dict[str, str], timeout: int, cancel, slots: int,
                      report: str, revision: str | None, out: str, *,
                      kind: check_share.CheckKind = "review", session_id: str | None = None) -> tuple[bool, str]:
    """A failed run whose report (``duration_rerun``) says only test durations
    failed it: once the machine is quiet, run ``cmd`` once more over exactly
    the over-limit tests, without xdist, under the same limit, environment,
    timeout and ``cancel``. Its pass stands for the run's only on the same
    clean commit and when every one of those tests ran, passed and finished
    in time; otherwise the run's own failure stands, with why."""
    # The duration guard exits 1; any other exit (a crash after pytest's last
    # hook, a later step of the line) is not a duration failure.
    if out.rsplit("\n", 1)[-1] != "(exit 1)":
        return False, out
    found = duration_rerun.over_limit_only(duration_rerun.read(report))
    if found is None or revision is None or _revision(ws) != revision:
        return False, out
    limit, wanted = found
    folder = os.path.dirname(report)
    ids = os.path.join(folder, "rerun-ids.json")
    try:
        with open(ids, "w") as f:
            json.dump(sorted(wanted), f)
    except OSError:
        return False, out
    again = os.path.join(folder, "rerun.jsonl")
    rerun_env = {**env, duration_rerun.REPORT_ENV: again, duration_rerun.RERUN_ENV: ids}
    slot_cancel, room_cancel = _wait_cancels(cancel, kind, session_id, slots, None)   # the run is done: keep the lock
    quiet = _quiet(ws, slot_cancel)   # before taking a slot, so the wait holds up no other check
    # Without xdist the rerun is one worker: its ticket says so, so the CPU
    # budget and the session order count it like any other check run.
    with (_check_slot(slots, slot_cancel, width=1, kind=kind, session_id=session_id), _room_for_check(ws, room_cancel),
          marker("checks-running", ws.id), build_caches.in_use({**os.environ, **rerun_env}, ws.path)):
        if _revision(ws) != revision:
            why, rerun_out, timings = "the commit changed before it ran", "", {}
        else:
            extra = {} if cancel is None else {"cancel": cancel}
            rerun_ok, rerun_out = autopilot.run_check(cmd, ws.path, rerun_env, timeout, **extra)
            why, timings = duration_rerun.verdict(duration_rerun.read(again), wanted, limit)
            if not rerun_ok and autopilot.TIMED_OUT in rerun_out:
                why, rerun_out = "it timed out", ""   # the check's own failure stands, not a timeout
            elif not rerun_ok:
                why = why or "the command failed"
            if why is None and _revision(ws) != revision:
                why = "the commit changed while it ran"
    head_line = (f"{duration_rerun.NOTE} of {len(wanted)} test(s) over {limit:g}s"
                 + ("" if quiet else " (the machine stayed busy; ran anyway)"))
    lines = [head_line, *duration_rerun.timing_lines(wanted, timings)]
    if why is None:
        return True, "\n".join([*lines, f"{duration_rerun.NOTE} passed: each ran within {limit:g}s alone",
                                rerun_out, "(the first run's output follows)", out])
    return False, "\n".join([out, *lines, f"{duration_rerun.NOTE} did not clear it: {why}", rerun_out])


def did_no_work(out: str) -> bool:
    """Whether a passing run's output says it ran nothing, so its duration says
    nothing about how long the check takes: the ``check_scope.NOTHING_IN_SCOPE``
    line, or pytest summaries that all count no test run (a filter left none, and
    ``check_scope._or_none_collected`` passed its exit 5)."""
    if any(line.startswith(check_scope.NOTHING_IN_SCOPE) for line in out.splitlines()):
        return True
    summaries = _PYTEST_SUMMARY.findall(out)
    return bool(summaries) and all(_IDLE_COUNT.fullmatch(c) for s in summaries for c in s.split(", "))


def _baseline(db: DB, ws: Workspace, cmd: str) -> tuple[float | None, float]:
    """The passing duration and multiplier that give the later warning threshold.

    Compare each baseline with its own multiplier so a small change in duration
    cannot abruptly change when the warning fires.
    """
    own, repo = db.check_baselines(ws.repo_root, ws.branch, cmd)
    if own is not None and (repo is None or slow_after(own, SLOW_FACTOR) >= slow_after(repo, SLOW_FOREIGN_FACTOR)):
        return own, SLOW_FACTOR
    return repo, SLOW_FOREIGN_FACTOR


def _run_once(db: DB, ws: Workspace, cmd: str, env: dict[str, str], timeout: int,
              cancel, slots: int, *, kind: check_share.CheckKind = "review",
              session_id: str | None = None, lock_key: str | None = None,
              timeout_rerun: bool = False) -> tuple[bool, str]:
    from brindle import spawn
    from brindle.config import _memory_gb, brindle_home, check_utilization

    run_cancel = cancel
    slot_cancel, cancel = _wait_cancels(cancel, kind, session_id, slots, lock_key)
    waiting_since = time.monotonic()
    queue_wait = None
    idle_budget_wait = 0.0
    try:
        with ExitStack() as held, ExitStack() as budget_wait:
            # The width-0 ticket is written under the admission lock as the slot
            # is granted, so the next ranking and budget decision sees this holder.
            publish = held.enter_context(_check_slot(slots, slot_cancel, width=0, kind=kind, session_id=session_id))
            mine = publish(0)
            total_memory = int(_memory_gb() * check_share.GIB)
            recorded = db.check_memory(ws.repo_root, cmd)
            # A number the command names is what it starts, whatever brindle says;
            # only "-n auto" takes a smaller one, sized by what a scoped run selects.
            # Any other command runs as it did last, however many workers brindle
            # counts for it: it is neither narrowed nor sized down.
            named = check_scope.named_workers(cmd)
            scales = named == "auto"
            selected = getattr(cmd, "selected", None) if named == "auto" else None
            history = db.test_durations(ws.repo_root, sorted({s.partition("::")[0] for s in selected})) \
                if selected else {}
            startup = db.worker_startup(ws.repo_root)
            acquired = time.monotonic()
            lock_dir = brindle_home() / "locks"
            held.enter_context(_room_for_check(ws, cancel))
            cores = spawn._cores()
            capacity = check_utilization() * cores
            give_up = time.monotonic() + ROOM_WAIT_MAX
            pause = threading.Event()
            idle_since = None
            marked_wait = False
            while True:
                measured = spawn._check_load()
                if cancel is not None and cancel():
                    raise Abandoned("room")
                # Take the snapshot and reserve its width and memory together so
                # two slot holders cannot both claim the same free budget.
                with filelock.locked(lock_dir / "check-budget.lock"):
                    now = time.monotonic()
                    if idle_since is not None:
                        idle_budget_wait += now - idle_since
                    tickets = check_share.running_tickets()
                    running = sum(ticket.width > 0 for ticket in tickets)
                    reserved = sum(ticket.width for ticket in tickets)
                    awaiting_budget = max(1, len(tickets) - running)
                    waiting = check_share.queued_count(lock_dir) + awaiting_budget
                    loaded = check_share.loaded_width(tickets, time.time())
                    free, width = check_share.worker_width(cores, capacity, measured, reserved, running, waiting,
                                                           loaded)
                    waited_out = now >= give_up
                    cpu_fits = width >= 1 or waited_out
                    width = max(1, named if isinstance(named, int) else width)
                    if selected:
                        width = check_share.workers_for(selected, width, history, startup, estimated=cmd.estimated)
                    # Fewer workers than the CPU allows rather than a wait for memory.
                    fit = (check_share.choose_width(width, recorded, spawn.available_memory(), total_memory,
                                                    tickets, mine, scales=scales) if cpu_fits else None)
                    if fit is not None:
                        width, memory = fit
                        publish(width, memory)
                        budget_wait.close()
                        break
                    if waited_out:
                        # Too little CPU only makes a run slow, so that wait ends here. Too
                        # little memory takes the machine down: go on waiting, but reserve
                        # what its fewest workers need so that no later run is let past this one.
                        mine = publish(0, check_share.memory_size(1 if scales else width, recorded, scales=scales))
                    idle_since = now if free > 0 else None
                if not marked_wait:
                    budget_wait.enter_context(marker("checks-room", ws.id))
                    marked_wait = True
                left = give_up - time.monotonic()
                pause.wait(min(SLOT_POLL, left) if left > 0 else SLOT_POLL)
            cpus = str(width)
            env = {**env, "BRINDLE_CHECK_CPUS": cpus, "PYTEST_XDIST_AUTO_NUM_WORKERS": cpus,
                   "VITEST_MAX_WORKERS": cpus}
            held.enter_context(marker("checks-running", ws.id))
            held.enter_context(build_caches.in_use({**os.environ, **env}, ws.path))
            last, factor = _baseline(db, ws, cmd)
            watch = _watch_slow(db, ws, cmd, last, timeout, factor) if last is not None else None
            started = time.monotonic()
            queue_wait = acquired - waiting_since
            try:
                extra = {} if run_cancel is None else {"cancel": run_cancel}
                with check_share.MemoryWatch(memory, lambda average, used: publish(width, average, used)) as held_memory, \
                        check_timing.recording(db, ws, cmd, env, width if named is not None else None) as run_env:
                    ok, out = autopilot.run_check(cmd, ws.path, run_env, timeout, **extra)
            finally:
                if watch:
                    watch.cancel()
            passed = ok and not did_no_work(out)
            if passed:
                db.set_check_duration(ws.repo_root, cmd, time.monotonic() - started, ws.branch)
            if held_memory.sampled:
                db.set_check_memory(ws.repo_root, cmd, int(held_memory.average), width)
            return ok, out
    finally:
        if queue_wait is not None:
            try:
                db.increment_check_share(kind, timeout_rerun=timeout_rerun, queue_wait_seconds=queue_wait,
                                         idle_budget_wait_seconds=idle_budget_wait)
            except Exception:  # noqa: BLE001 - recording metrics must not break a check
                pass


@contextmanager
def _room_for_check(ws: Workspace, cancel=None):
    """With its slot held, wait until the machine has room for the run
    (``spawn.check_no_room``: memory pressure or load far above the cores;
    the slots already bound check load). While it waits, ``marker("checks-room")`` makes
    the branch read "checks waiting for room: <why>" (``checks_state``), so
    silence isn't taken for a stall. ``cancel`` gives the wait up
    (``Abandoned``)."""
    from brindle import spawn

    if spawn.check_no_room(ws.repo_root) is not None:
        pause = threading.Event()
        give_up = time.monotonic() + ROOM_WAIT_MAX   # bounded: run anyway after this
        with marker("checks-room", ws.id):
            while spawn.check_no_room(ws.repo_root) is not None:
                if cancel is not None and cancel():
                    raise Abandoned("room")
                if time.monotonic() >= give_up:
                    break
                pause.wait(SLOT_POLL)
    yield


def checks_state(ws: Workspace) -> str:
    """Where ``ws``'s check run stands: running, waiting for room on the
    machine (``_room_for_check``) and why, or waiting (for a slot, or to start)."""
    from brindle import spawn

    if marked("checks-running", ws.id):
        return "checks running"
    if marked("checks-room", ws.id):
        available = spawn.available_memory()
        memory = "" if available is None else f"; {available / check_share.GIB:.1f} GB of memory available"
        return f"checks waiting for room: {spawn.check_no_room(ws.repo_root) or spawn.why()}{memory}"
    return "waiting for checks"


def slow_after(last: float, factor: float = SLOW_FACTOR) -> float:
    """Seconds into a run at which it counts as far past its last duration."""
    return max(last * factor, last + SLOW_MIN_EXTRA)


def _watch_slow(db: DB, ws: Workspace, cmd: str, last: float, timeout: int,
                factor: float = SLOW_FACTOR) -> threading.Timer | None:
    # Warn before check_timeout ends the run, even if the usual "far past" mark
    # lies beyond it: at ~75% of the timeout at the latest.
    after = min(slow_after(last, factor), SLOW_TIMEOUT_FRACTION * timeout)
    if db.path == ":memory:":
        return None
    timer = threading.Timer(after, _report_slow, args=(db.path, ws, cmd, last, after, timeout))
    timer.daemon = True
    timer.start()
    return timer


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 90 else f"{seconds:.0f}s"


def _high_load() -> str:  # posix-only: Windows has no getloadavg, and the AttributeError is handled
    """A sentence giving the load average when it is above the cores, else ''."""
    from brindle import spawn

    try:
        load = os.getloadavg()[0]
    except (AttributeError, OSError):   # Windows has none
        return ""
    cores = spawn._cores()
    return f" The machine's load average is {load:.0f} on {cores} cores." if load > cores else ""


def _report_slow(db_path: str, ws: Workspace, cmd: str, last: float, after: float, timeout: int) -> None:
    """Tell ``ws``'s supervisor a check run is far past its last duration.
    Runs on a timer thread, so with its own database connection; never raises."""
    db = None
    try:
        db = DB(db_path)
        to_id = supervisor_id(db, ws)
        if to_id is None:
            return
        tell(db, to_id,
             f"[brindle] `{cmd}` on `{ws.branch}` has been running for {_minutes(after)}; its last "
             f"passing run took {_minutes(last)}. The machine may be overloaded or the run stuck.{_high_load()} "
             f"It is stopped at check_timeout ({timeout}s) either way; look for stray test "
             "processes, or lower \"check_concurrency\" in .brindle/config.json.")
    except Exception:  # noqa: BLE001 - a notice must never break the check run
        pass
    finally:
        if db is not None:
            db.conn.close()


def supervisor_id(db: DB, ws: Workspace) -> str | None:
    """Who hears about ``ws``'s checks: its worker's parent, else (the
    supervisor's own checkout) the interactive agent in it."""
    from brindle import agents

    worker = agents.workspace_worker(db, ws)
    if worker and worker.parent_id and db.get_agent(worker.parent_id):
        return worker.parent_id
    for a in db.list_agents(ws.id):
        if a.mode == "interactive":
            return a.id
    return None


def tell(db: DB, to_id: str, text: str, sender_id: str | None = None, *,
         receipt: Callable[[str], None] | None = None,
         dispatch: Callable[[], AbstractContextManager] | None = None) -> None:
    """Send ``text`` to an agent, or leave it queued for its next Stop when
    it can't be reached right now. ``receipt``: as ``agents.send_message``'s, for a
    teammate's message too; the queued fallback tells it ``"sent"`` in its own write."""
    from brindle import agents, tmux

    try:
        agents.send_message(db, to_id, text, sender_id=sender_id, receipt=receipt,
                            **({"dispatch": dispatch} if dispatch is not None else {}))
    except agents.RemoteShellDelivery:
        return
    except (agents.AgentError, tmux.TmuxError):
        with agents._receipted(db, receipt, dispatch):
            db.enqueue(to_id, text, sender_id)


def tell_remote(db: DB, to_id: str, text: str, *, kind: str, handle: str, tag: str | None = None,
                channel: str | None = None, ref: str | None = None,
                receipt: Callable[[str], None] | None = None,
                dispatch: Callable[[], AbstractContextManager] | None = None) -> None:
    """A teammate's message (Team chat) to a session's lead, through ``tell``: its sender is the remote id
    ``remote:<kind>:<handle>[.<tag>]`` (wake.remote_sender), never the person's, so every delivery names it
    as a remote teammate's, information only (docs/design/team-chat/spec.md, 5.11). ``receipt``: ``tell``'s."""
    from brindle import wake

    tell(db, to_id, wake.remote_body(text, channel, ref), sender_id=wake.remote_sender(kind, handle, tag),
         receipt=receipt, **({"dispatch": dispatch} if dispatch is not None else {}))


def _check_key(repo_root: str, tree: str, cmd: str) -> str:
    return hashlib.sha1(f"{repo_root}\0{tree}\0{cmd}".encode()).hexdigest()[:16]


@contextmanager
def _check_lock(repo_root: str, tree: str, cmd: str, cancel=None, *, kind: check_share.CheckKind = "review"):
    """Exclusive lock for one (repo, tree, cmd); yields the path of the
    file where a holder leaves a failed outcome for the waiters. With
    ``cancel``, waiting for the lock is given up (``Abandoned``) once it is true.

    Every check but a warm one marks the lock wanted until it has it: a warm
    run holding it gives it up if it hasn't started its command
    (``_wait_cancels``), and no warm run takes it meanwhile."""
    from brindle.config import brindle_home

    key = _check_key(repo_root, tree, cmd)
    lock_dir = brindle_home() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"check-{key}.lock"
    if kind == "warm":
        pause = threading.Event()
        while marked("check-wanted", key):
            if cancel is not None and cancel():
                raise Abandoned("lock")
            pause.wait(SLOT_POLL)
    with open(lock_path, "w") as f, ExitStack() as wanting:
        if kind != "warm":
            wanting.enter_context(marker("check-wanted", key))
        if cancel is None:
            filelock.acquire(f)
        else:
            while True:
                try:
                    filelock.acquire(f, blocking=False)
                    break
                except BlockingIOError:
                    if cancel():
                        raise Abandoned("lock")
                    time.sleep(SLOT_POLL)
        wanting.close()
        if not _still_ours(lock_path, f):   # cull removed it while we waited: lock the new file
            filelock.release(f)
            with _check_lock(repo_root, tree, cmd, cancel, kind=kind) as result_file:
                yield result_file
            return
        try:
            yield lock_dir / f"check-{key}.result"
        finally:
            filelock.release(f)


MAX_FAILURE_CHARS = 4_000


TIMEOUT_VERDICT = "timed out, not a failure"
CHECKS_TIMED_OUT = "Checks timed out, not a failure"   # opens the merge gate's reply for one


def timed_out(out: str) -> bool:
    """Whether a check's output is the verdict of a run that timed out twice."""
    return out.startswith(TIMEOUT_VERDICT)


def summary_timed_out(summary: str) -> bool:
    """Whether a ``check_summary`` has a check that timed out (inconclusive:
    neither passed nor failed)."""
    return any(line.startswith("TIMEOUT `") for line in summary.splitlines())


def summary_failed(summary: str) -> bool:
    """Whether a ``check_summary`` reports a failing check."""
    return any(line.startswith("FAIL `") for line in summary.splitlines())


def rule_summary(db: DB, ws: Workspace) -> str:
    """The worker's rule packs checked against the branch, as PASS/FAIL lines
    in the form of ``check_summary``; empty when the worker has no packs."""
    from brindle import rule_checks

    if db is None:   # no agents to look up a worker in (a bare check run)
        return ""
    result = rule_checks.run(db, ws)
    return result.summary() if result else ""


def check_summary(db: DB, ws: Workspace, cfg: RepoConfig, cancel=None, *,
                  kind: check_share.CheckKind = "review", session_id: str | None = None) -> str:
    """Run the worker's rule packs and each of ``cfg.checks`` (cached by sha)
    in configured order, stopping at the first failed command. Later commands
    are reported as skipped without running or caching them. Produce a short
    pass/fail summary for a reviewer, with output only
    for the ones that failed, capped so one big failure can't blow up the
    reviewer's prompt."""
    rules = rule_summary(db, ws)
    if not cfg.checks:
        return rules
    env = workspaces.workspace_env(ws, cfg)
    lines = [rules] if rules else []
    budget = MAX_FAILURE_CHARS
    failed = False
    opts = {} if cancel is None else {"cancel": cancel}
    if kind != "review":
        opts["kind"] = kind
    if session_id is not None:
        opts["session_id"] = session_id
    with queue_place(time.time()):   # one place in the check queue for all its commands
        for cmd in cfg.checks:
            if failed:
                lines.append(f"SKIP `{cmd}` (skipped: earlier check failed)")
                continue
            ok, out = run_checked(db, ws, cmd, env, cfg.check_timeout, **opts)
            if ok:
                lines.append(f"PASS `{cmd}` ({out})" if out.startswith(check_scope.SKIPPED) else f"PASS `{cmd}`")
                continue
            failed = True
            if timed_out(out):   # inconclusive: neither a pass nor a red check
                lines.append(f"TIMEOUT `{cmd}`\n{out[-budget:]}")
                continue
            # Keep the tail, not the head: run_check's own exit-code marker is the
            # last line, and that's the part a reviewer needs most.
            shown = out if len(out) <= budget else "... (truncated)\n" + out[-budget:]
            lines.append(f"FAIL `{cmd}`\n{shown}")
    return "\n".join(lines)


LOCK_WAIT_S = 1   # seconds a PR gate waits for the checkout lock before reporting it busy


class ChecksFailed(workspaces.WorkspaceError):
    """A PR gate's check failed: ``cmd``, and the message with its output's tail."""

    def __init__(self, cmd: str, out: str) -> None:
        super().__init__(f"checks failed: {cmd}\n{out[-MAX_FAILURE_CHARS:]}")
        self.cmd = cmd


@contextmanager
def pr_checked(db: DB, ws: Workspace, progress=None, passed: tuple[str, list[str]] | None = None,
               checked: list[str] | None = None, *, root_id: str | None = None):
    """Hold ``ws``'s branch (the base and checkout locks a session edit or a
    merge into it also take) while it is checked for a PR, and yield the
    verified sha: the push inside the ``with`` must publish exactly that.
    Every check configured now runs on a clean checkout of that HEAD, scoped
    like a worker's branch to what the branch changes since it left the PR's
    base (``check_scope.pr_diff``; CI runs the full suite on the PR), or in
    full with the repo's ``pre_pr_full`` (for a repo without CI)
    (a tree that already passed counts, as does a command ``passed``, (sha,
    commands), recorded passing on this very HEAD: a check configured since
    still runs); ``ChecksFailed`` on the first failure, ``WorkspaceError`` if
    the checkout was dirty, busy or moved meanwhile. ``progress(text)`` hears
    about lock contention and each check start; ``checked`` gets each command
    verified, by the time it yields."""
    from brindle import pipeline
    from brindle.config import load_repo_config

    from brindle import session_sync

    cfg = load_repo_config(ws.repo_root, branch=ws.base_branch)
    keeps_up = session_sync.keeps_up(db, ws)
    with ExitStack() as held:
        if keeps_up:
            # Release deferred sync checks after the PR gate has used its milestone claim.
            held.callback(session_sync.start_checks, db, ws)
        try:
            try:
                held.enter_context(pipeline.base_lock(ws.repo_root, ws.branch, wait=False))
            except BlockingIOError:
                if progress:
                    progress(f"waiting for the merge, check or edit on {ws.branch} to finish")
                # A merge can hold the branch through its checks.
                held.enter_context(pipeline.base_lock(ws.repo_root, ws.branch, timeout=cfg.check_timeout))
            # The base lock is reentrant. Sync can now bring in upstream even
            # if another operation held the branch when the PR was requested.
            if keeps_up:
                session_sync.sync(db, ws, checks=False)
            held.enter_context(git.checkout_lock(ws.path, timeout=LOCK_WAIT_S))
        except (BlockingIOError, pipeline.LockTimeout, git.GitError):
            raise workspaces.WorkspaceError(
                f"a merge into or edit of {ws.branch} is under way; try again once it's done") from None
        if dirty := git.dirty_files(ws.path, tracked_only=True):
            raise workspaces.WorkspaceError(
                f"{ws.branch} has uncommitted changes ({', '.join(dirty[:8])}); commit them first.")
        if keeps_up and (behind := session_sync.pr_block(ws)):
            raise workspaces.WorkspaceError(f"not opening a PR: {behind}.")
        sha = head(ws)
        if root_id is None:
            roots = [root for root in session_sync.supervisors(db, ws) if root.workspace_id == ws.id]
            root_id = roots[-1].id if roots else None
        if root_id is not None:
            try:
                autopilot.check_before_session_pr(db, root_id, ws, sha)
            except BlockingIOError as e:
                raise workspaces.WorkspaceError(str(e)) from e
        env = workspaces.workspace_env(ws)
        diff = None if cfg.pre_pr_full else check_scope.pr_diff(ws)   # None: in full
        with queue_place(time.time()):
            reuse = set(passed[1]) if passed and passed[0] == sha else set()
            for n, cmd in enumerate(cfg.checks, 1):
                if cmd not in reuse:
                    if progress:
                        progress(f"check {n}/{len(cfg.checks)}: {cmd}")
                    ok, out = run_checked(db, ws, cmd, env, cfg.check_timeout, full=diff is None, against=diff,
                                          kind="merge_gate", session_id=root_id)
                    if not ok and timed_out(out):
                        raise workspaces.WorkspaceError(
                            f"checks timed out, not a failure: {cmd}; nothing was pushed. "
                            f"Try again once the machine is quieter.\n{out[-MAX_FAILURE_CHARS:]}")
                    if not ok:
                        raise ChecksFailed(cmd, out)
                if checked is not None:
                    checked.append(cmd)
        if head(ws) != sha or git.dirty_files(ws.path, tracked_only=True):
            raise workspaces.WorkspaceError(
                f"{ws.branch} changed while its checks ran; nothing was pushed. Try again.")
        yield sha


def run(db: DB, ws: Workspace, cfg: RepoConfig, *, review_required: bool,
        kind: check_share.CheckKind = "merge_gate", session_id: str | None = None) -> Report:
    r = Report()
    dirty = git.dirty_files(ws.path, tracked_only=True)   # untracked scratch files don't travel with the branch
    if dirty:
        shown = ", ".join(dirty[:8]) + (" ..." if len(dirty) > 8 else "")
        return r.fail(f"{ws.name} has uncommitted changes ({shown}). The worker must commit them first.")

    sha = r.sha = head(ws)
    if review_required:
        if problem := _review_problem(db, ws, sha):
            return r.fail(problem)
        r.passed.append(f"review approved {sha[:8]}")

    if cfg.pre_commit and (problem := _pre_commit(db, ws, cfg)):
        return r.fail(problem)
    if cfg.pre_commit and _has_pre_commit(ws) and shutil.which("pre-commit"):
        r.passed.append("pre-commit passed")

    from brindle import rule_checks

    rules = rule_checks.run(db, ws)
    if problem := rule_checks.gate_problem(rules, ws.branch):
        return r.fail(problem)
    if rules:
        r.passed.append("rules passed (" + ", ".join(rules.packs) + ")")

    env = workspaces.workspace_env(ws, cfg)
    with queue_place(time.time()):
        for cmd in cfg.checks:
            ok, out = run_checked(db, ws, cmd, env, cfg.check_timeout, kind=kind, session_id=session_id)
            if not ok and timed_out(out):
                return r.fail(f"{CHECKS_TIMED_OUT}, in {ws.branch}:\n{out}\n"
                              "Nothing is merged; merge again once the machine is quieter.")
            if not ok:
                return r.fail(f"Check failed in {ws.branch}:\n{out}\nSend this to the worker to fix.")
            r.passed.append(f"`{cmd}` passed")
    # A verdict recorded while the checks ran (a second reviewer's, #216)
    # counts as much as one recorded before them.
    if review_required and (problem := _review_problem(db, ws, sha)):
        return r.fail(problem)
    return r


def standing_reviews(db: DB, ws_id: str, sha: str) -> list:
    """The verdicts on ``sha`` that stand (#216): each reviewer's latest one,
    an approval carried over from the commit before a sync included, less any
    a later reviewer superseded: one started in the same review claim slot
    (``agents._request_review``: the commit's review, or the required second
    review), whatever its profile, after that verdict was recorded, that has
    given its own since. A reviewer with no recorded slot supersedes nothing."""
    reviews = db.reviews_at(ws_id, sha)

    def supersedes(s, r) -> bool:
        return (s.review_slot is not None and s.review_slot == r.review_slot
                and s.reviewer_created_at is not None
                and s.reviewer_created_at > r.created_at and s.created_at > r.created_at)

    return [r for r in reviews if not any(supersedes(s, r) for s in reviews)]


def verdict(db: DB, ws_id: str, sha: str):
    """The review that decides whether ``sha`` may merge: the first standing
    verdict that isn't an approval, else the latest approval, else None."""
    standing = standing_reviews(db, ws_id, sha)
    return next((r for r in standing if not r.approved), standing[-1] if standing else None)


def _review_problem(db: DB, ws: Workspace, sha: str) -> str | None:
    review = verdict(db, ws.id, sha)
    if review is None:
        return (f"{ws.branch} at {sha[:8]} hasn't been reviewed. Call request_review "
                f"(workspace=\"{ws.id}\") and merge once it approves.")
    if not review.approved:
        return (f"The review of {ws.branch} at {sha[:8]} requested changes:\n{review.summary or ''}\n"
                "Send these to the worker, then request another review.")
    return None


review_problem = _review_problem   # for a gate run after ``run`` (brindle.milestone_gate): a verdict meanwhile counts


def _has_pre_commit(ws: Workspace) -> bool:
    from pathlib import Path

    return (Path(ws.path) / ".pre-commit-config.yaml").is_file()


def _pre_commit(db: DB, ws: Workspace, cfg: RepoConfig) -> str | None:
    """Run pre-commit over the files the branch changes. Returns a problem, or None."""
    if not _has_pre_commit(ws) or not shutil.which("pre-commit"):
        return None
    base = workspaces.require_base(ws)
    start = git.merge_base(ws.path, git.base_ref(ws.path, base))
    ok, out = run_checked(
        db, ws, f"pre-commit run --from-ref {start} --to-ref HEAD",
        workspaces.workspace_env(ws, cfg), cfg.check_timeout,
    )
    if ok:
        return None
    return f"pre-commit hooks failed on {ws.branch}:\n{out}\nSend this to the worker to fix."
