import json
import os
import shlex
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import autopilot, check_scope, check_share, config, filelock, gates, spawn, workspaces
from brindle.db import DB, Workspace
from portable import PYTHON


@pytest.fixture
def order_queue(brindle_home):
    queue = brindle_home / "locks" / "check-queue"
    queue.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        def enqueue(session, kind, arrival):
            ticket = gates._enqueue(queue, arrival, 1, session_id=session, kind=kind)
            cleanup.callback(gates._dequeue, ticket)
            return ticket

        yield queue, enqueue


@pytest.mark.variant("when live counts tie, the session that started longest ago beats six earlier arrivals")
def test_order_single_waiter_among_six(order_queue):
    queue, enqueue = order_queue
    with gates._check_slot(1, width=1, session_id="single"):
        pass
    # Give the first start a distinct timestamp even on a coarse filesystem.
    os.utime(check_share.last_start_marker(queue.parent, "single"), (1, 1))
    with gates._check_slot(1, width=1, session_id="busy"):
        for arrival in range(1, 7):
            enqueue("busy", "review", arrival)
        single = enqueue("single", "review", 7)
        assert gates._waiting_ahead(queue, single.name) == []
    # Both sessions now have zero live runs. The earlier start wins the tie.
    assert gates._waiting_ahead(queue, single.name) == []
    with check_share.running_ticket(queue.parent, width=2, session_id="single", kind="review"):
        assert gates._waiting_ahead(queue, single.name) == [1] * 6


@pytest.mark.variant("an aged later review must not pass the next command of an earlier review")
def test_review_continuation_keeps_its_age_within_session(order_queue, monkeypatch):
    queue, enqueue = order_queue
    now = 100
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    with gates.queue_place(now):
        with gates._check_slot(1, session_id="owner"):
            pass
        now += 10
        enqueue("owner", "review", now)
        now += 130
        with gates._check_slot(1, lambda: True, session_id="owner", width=1):
            assert len(check_share.running_tickets()) == 1


@pytest.mark.variant("a long run's later commands must not hold up another session or a fresh merge gate")
@pytest.mark.parametrize("runs, latest", [
    # (session, kind, arrival, commands, seconds each); the last run must start by ``latest``.
    ([("a", "review", 0, 8, 180), ("a", "review", 30, 1, 180), ("b", "review", 40, 1, 180)], 360),
    ([("a", "review", 0, 6, 100), ("a", "merge_gate", 250, 1, 10)], 300),
    ([("a", "warm", 0, 6, 100), ("a", "merge_gate", 250, 1, 10)], 300),
], ids=["other-session", "review-then-gate", "warm-then-gate"])
def test_a_long_run_gives_way_between_its_commands(order_queue, monkeypatch, runs, latest):
    queue, enqueue = order_queue
    now = 0
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    arriving, waiting, started = list(enumerate(runs)), [], {}
    while len(runs) - 1 not in started:
        while arriving and arriving[0][1][2] <= now:
            n, (session, kind, arrival, commands, _) = arriving.pop(0)
            slot_wait_from, now = now, arrival
            waiting.append((enqueue(session, kind, arrival), n, commands))
            now = slot_wait_from
        turn = next(w for w in waiting if not gates._waiting_ahead(queue, w[0].name))
        waiting.remove(turn)
        ticket, n, commands = turn
        session, kind, arrival, _, seconds = runs[n]
        marker = check_share.last_start_marker(queue.parent, session)
        marker.touch()
        os.utime(marker, (now, now))
        gates._dequeue(ticket)
        started.setdefault(n, now)
        now += seconds
        if commands > 1:
            waiting.append((enqueue(session, kind, arrival), n, commands - 1))
    assert started[len(runs) - 1] <= latest


@pytest.mark.variant("waiters that rank by different rules must not each wait for the other (an upgrade mid-queue)")
@pytest.mark.parametrize("other", ["unversioned", "next"])
def test_waiters_of_mixed_versions_go_in_arrival_order(order_queue, monkeypatch, other):
    queue, enqueue = order_queue
    now, version = 40, gates.RANKING_VERSION
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    if other == "next":
        monkeypatch.setattr(gates, "RANKING_VERSION", version + 1)
    theirs = enqueue("b", "review", 40)
    if other == "unversioned":
        theirs.file.seek(0)
        theirs.file.truncate()
        json.dump(["b", "review", now], theirs.file)
        theirs.file.flush()
    monkeypatch.setattr(gates, "RANKING_VERSION", version)
    now = 180
    # By this version's own order the run's next command waits for ``theirs``.
    ours = enqueue("a", "review", 0)
    now = 36_000
    assert gates._waiting_ahead(queue, ours.name) == []
    if other == "next":   # it sees our ticket as another version's too, and agrees
        monkeypatch.setattr(gates, "RANKING_VERSION", version + 1)
        assert gates._waiting_ahead(queue, theirs.name) == [1]
    else:                 # it reads three fields, and skips a ticket with more
        with pytest.raises(ValueError):
            _session, _kind, _queued = json.loads(ours.path.read_text())


@pytest.mark.variant("a wall-clock jump (laptop suspend, NTP) must not age waiters past a merge gate")
def test_a_wall_clock_jump_keeps_kind_priority(order_queue, monkeypatch):
    queue, enqueue = order_queue
    wall = 100
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: wall, monotonic=lambda: 0))
    warm = enqueue("owner", "warm", 100)
    gate = enqueue("owner", "merge_gate", 101)
    wall += 3600
    assert gates._waiting_ahead(queue, gate.name) == []
    assert gates._waiting_ahead(queue, warm.name) == [1]


def test_order_kind_then_arrival_and_dead_waiter(order_queue, monkeypatch):
    queue, enqueue = order_queue
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: 4, monotonic=lambda: 4))
    dead = enqueue("owner", "merge_gate", 1)
    dead.file.close()  # process exit releases the lock and leaves the file
    warm = enqueue("owner", "warm", 2)
    later = enqueue("owner", "merge_gate", 4)
    # Its next command re-enters later but retains the run's original place.
    with gates.queue_place(3), gates._check_slot(1, lambda: True, session_id="owner", kind="merge_gate"):
        assert gates._waiting_ahead(queue, later.name) == []
        assert gates._waiting_ahead(queue, warm.name) == [1]
    assert not dead.path.exists()


@pytest.mark.variant("an older warm check outranks a fresh review in its session, never a fresh milestone or merge gate")
def test_order_warm_ages_past_reviews_but_never_a_milestone_or_merge_gate(order_queue, monkeypatch):
    queue, enqueue = order_queue
    now = 0
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    enqueue("owner", "warm", now)
    now = 119
    review = enqueue("owner", "review", now)
    assert gates._waiting_ahead(queue, review.name) == [1]
    gates._dequeue(review)
    for now in (130, 600):
        for kind in ("milestone", "merge_gate"):
            gate = enqueue("owner", kind, now)
            assert gates._waiting_ahead(queue, gate.name) == []
            gates._dequeue(gate)


@pytest.mark.variant("a session with a live run must eventually precede newly arriving idle sessions")
def test_order_busy_session_ages_among_new_sessions(order_queue, monkeypatch):
    queue, enqueue = order_queue
    now = 0
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    with check_share.running_ticket(queue.parent, width=1, session_id="busy", kind="review"):
        busy = enqueue("busy", "merge_gate", 1)
        for now in (1, 20, 59):
            with gates._check_slot(1, lambda: True, session_id=f"new-{now}", kind="warm"):
                pass
        now = 60
        enqueue("another", "merge_gate", now)
        assert gates._waiting_ahead(queue, busy.name) == []


@pytest.fixture
def check_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 1)
    monkeypatch.setattr(gates, "_concurrency", lambda ws: 1)
    monkeypatch.setattr(spawn, "check_no_room", lambda root: None)
    path = str(tmp_path)
    return Workspace("ws", path, "worker", "worktree", "feat", "main", path, None, "check", 0,
                     session_root="owner")


@pytest.mark.parametrize("utilization, steps", [
    pytest.param(1.5, [(1, [((), 0)], 6, 0)], id="lone-run",
                 marks=pytest.mark.variant("clamp above-capacity utilization before giving a lone run half the budget")),
    pytest.param(1.0, [(2, [((0, 0), 0)], 3, 0), (2, [((3, 0), 3)], 3, 0),
                  (1, [((3, 3, 0), 6)], 3, 0), (1, [((3, 3, 3), 9)], 3, 0)],
                 id="four-arrivals", marks=pytest.mark.variant("queued runs divide a shared CPU budget")),
    pytest.param(1.0, [(1, [((), 0)], 6, 0), (1, [((6,), 6)], 6, 0),
                  (1, [((6, 6), 12), ((6, 6), 12)], 1, 0)],
                 id="one-at-a-time", marks=pytest.mark.variant("a full reservation waits and eventually starts at width one")),
    pytest.param(1.0, [(2, [((6, 6), 12), ((6,), 6)], 3, 0)], id="run-finishes",
                 marks=pytest.mark.variant("a waiting run adjusts its width when another run releases budget")),
    pytest.param(1.0, [(1, [((-12,), 0)], 6, 0)], id="dead-ticket",
                 marks=pytest.mark.variant("a stale running ticket cannot consume the budget")),
    pytest.param(1.0, [(1, [((), None)], 5, 0)], id="windows",
                 marks=pytest.mark.variant("reserve CPU for other work when kernel ticks are unavailable")),
    pytest.param(0.25, [(1, [((), None)], 1, 0)], id="small-host",
                 marks=pytest.mark.variant("a lone run that fits a budget under 2 starts at width 1, not after the wait")),
    pytest.param(1.0, [(2, [((6,), 11.5), ((6,), 11.5)], 1, 1)], id="fractional-free-budget",
                 marks=pytest.mark.variant("count waiting while free budget is positive and too small to admit a run")),
    pytest.param(1.0, [(1, [((6, 6), 12), ((6, 6), 12)], None, 0)], id="cancelled-wait",
                 marks=pytest.mark.variant("cancellation during a budget wait releases the slot and never launches")),
])
def test_check_width(db, check_workspace, brindle_home, monkeypatch, utilization, steps):
    monkeypatch.setattr(spawn.os, "cpu_count", lambda: 12)
    monkeypatch.setattr(config, "user_settings", lambda: {"check_utilization": utilization})
    monkeypatch.setattr(gates, "ROOM_WAIT_MAX", 1.0)
    clock = [0.0]
    waits = []

    def advance(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(gates, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(gates, "threading", SimpleNamespace(Event=lambda: SimpleNamespace(wait=advance)))
    locks = brindle_home / "locks"
    queue = locks / "check-queue"
    queue.mkdir(parents=True)
    dead_pid = os.getpid() + 1
    config_keys = ("BRINDLE_CHECK_CPUS", "PYTEST_XDIST_AUTO_NUM_WORKERS", "VITEST_MAX_WORKERS")
    holders = []

    for i, (waiting, snapshots, expected, idle_wait) in enumerate(steps):
        waits.clear()
        samples = iter(snapshots)
        with ExitStack() as fake_tickets:
            def measure():
                [own_ticket] = [t for t in check_share.running_tickets() if t.session_id == "owner"]
                assert own_ticket.width == 0
                if not waits:
                    for _ in range(waiting - 1):
                        queued = gates._enqueue(queue, time.time(), 1)
                        fake_tickets.callback(gates._dequeue, queued)
                widths, load = next(samples)
                while holders:
                    holders.pop().close()
                for path in locks.glob("check-running-fake-*"):
                    path.unlink()
                for j, width in enumerate(widths):
                    path = locks / f"check-running-fake-{j}.json"
                    path.write_text(json.dumps({
                        "pid": dead_pid if width < 0 else os.getpid(), "width": abs(width),
                        "started_at": time.time(), "session_id": "fake", "kind": "review",
                    }), encoding="utf-8")
                    lock = open(path.with_suffix(".lock"), "a")
                    if width >= 0:       # a negative width is a dead holder's: its lock is free
                        filelock.acquire(lock, blocking=False)
                    holders.append(lock)
                return load

            def check(cmd, cwd, env, cap):
                [own_ticket] = [t for t in check_share.running_tickets() if t.session_id == "owner"]
                assert own_ticket.width == expected
                assert {int(env[key]) for key in config_keys} == {expected}
                return True, "ok"

            monkeypatch.setattr(spawn, "_check_load", measure)
            monkeypatch.setattr(autopilot, "run_check", check)
            if expected is None:
                with pytest.raises(gates.Abandoned):
                    gates._run_queued(db, check_workspace, f"suite-{i}", {}, 30,
                                      cancel=lambda: bool(waits), session_id="owner")
                with gates._check_slot(1, cancel=lambda: True):
                    assert all(t.session_id != "owner" for t in check_share.running_tickets())
            else:
                assert gates._run_queued(db, check_workspace, f"suite-{i}", {}, 30, session_id="owner") == (True, "ok")
        assert len(waits) == len(snapshots) - 1
    [recorded_idle_wait] = db.conn.execute("SELECT COALESCE(SUM(idle_budget_wait_seconds), 0) "
                                           "FROM check_share_counters").fetchone()
    assert recorded_idle_wait == sum(step[3] for step in steps)


@pytest.mark.variant("a merge gate's live ticket must carry its owner, kind, and actual worker width")
def test_merge_gate_records_running_ticket(db, repo, check_workspace, monkeypatch):
    ws = workspaces.create(db, str(repo), "feat", session_root=check_workspace.session_root).workspace

    def check(cmd, cwd, env, cap):
        [ticket] = check_share.running_tickets()
        assert ticket.session_id == "owner"
        assert ticket.kind == "merge_gate"
        assert ticket.pid == os.getpid()
        assert ticket.width == int(env["BRINDLE_CHECK_CPUS"])
        assert ticket.started_at <= time.time()
        return True, "ok"

    monkeypatch.setattr(autopilot, "run_check", check)
    cfg = config.RepoConfig(checks=["suite"], pre_commit=False)

    assert gates.run(db, ws, cfg, review_required=False).ok
    assert check_share.running_tickets() == []


@pytest.mark.variant("a dead holder's ticket stays dead even when its pid now belongs to a live process")
def test_ticket_of_dead_holder_is_ignored_and_removed(brindle_home):
    locks = brindle_home / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    abandoned = locks / "check-running-dead.json"
    abandoned.write_text(json.dumps({
        "pid": os.getpid(), "width": 2, "started_at": time.time(), "session_id": "old", "kind": "review",
    }), encoding="utf-8")
    abandoned.with_suffix(".lock").touch()     # its holder died: nobody holds the lock
    with check_share.running_ticket(locks, width=2, kind="review", session_id="live"):
        assert [ticket.session_id for ticket in check_share.running_tickets()] == ["live"]
    assert not abandoned.exists() and not abandoned.with_suffix(".lock").exists()
    assert list(locks.glob("check-running-*")) == []


@pytest.mark.parametrize("error", [
    pytest.param(RuntimeError, marks=pytest.mark.variant("a command exception must remove the live ticket")),
    pytest.param(gates.Abandoned, marks=pytest.mark.variant("cancellation removes the running ticket too")),
])
def test_ticket_removed_when_run_raises(db, check_workspace, monkeypatch, error):
    def check(*args):
        assert len(check_share.running_tickets()) == 1
        raise error("abandoned run")

    monkeypatch.setattr(autopilot, "run_check", check)

    with pytest.raises(error):
        gates._run_queued(db, check_workspace, "suite", {}, 30)
    assert check_share.running_tickets() == []


@pytest.mark.variant("repeated runs must accumulate attempts, timeout reruns, and slot wait in one row per kind")
def test_counters_aggregate_attempts_and_slot_wait_by_kind(db, check_workspace, monkeypatch):
    clock = [0.0]
    slot = gates._check_slot

    @contextmanager
    def delayed_slot(*args, **kwargs):
        with slot(*args, **kwargs) as publish:
            clock[0] += 2.5
            yield publish

    monkeypatch.setattr(gates, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    monkeypatch.setattr(gates, "_check_slot", delayed_slot)
    kinds = ("merge_gate", "milestone", "review", "warm")
    results = iter([(False, autopilot.TIMED_OUT), (False, "failed")] * 8 * len(kinds))
    monkeypatch.setattr(autopilot, "run_check", lambda *args: next(results))

    for kind in kinds:
        for _ in range(8):
            gates._run_queued(db, check_workspace, "suite", {}, 30, kind=kind)

    rows = db.conn.execute("SELECT * FROM check_share_counters").fetchall()
    assert {tuple(row) for row in rows} == {(kind, 16, 8, 40.0, 0.0) for kind in kinds}


def test_counter_write_failure_preserves_check_result(db, check_workspace, monkeypatch):
    db.conn.execute("DROP TABLE check_share_counters")
    monkeypatch.setattr(autopilot, "run_check", lambda *args: (False, "failed"))

    assert gates._run_queued(db, check_workspace, "suite", {}, 30) == (False, "failed")


@pytest.mark.parametrize(("cores", "reserved", "starts"), [
    pytest.param(2, 0, True, marks=pytest.mark.variant("a 2-core host's guessed reserve exceeds the budget; "
                                                       "a 12-core one never reaches this"),
                 id="lone-run-starts"),
    pytest.param(3, 1, False, marks=pytest.mark.variant("with another run holding cores, the guessed reserve still holds"),
                 id="busy-small-host-waits"),
])
def test_unmeasured_small_host_width(cores, reserved, starts):
    # Windows has no CPU reading (measured=None); a 2-3 core host's guessed
    # reserve leaves under one core of budget.
    _, width = check_share.worker_width(cores, 0.8 * cores, None, reserved, reserved, 1, reserved)
    assert (width >= 1) is starts


@pytest.mark.variant("a run sized moments ago must not cancel its own reservation against load it hasn't made yet")
def test_width_keeps_a_just_sized_run_reserved_before_its_load_shows():
    def ticket(sized_at):
        return check_share.RunningTicket(1, 6, 0.0, "s", "review", sized_at)

    now = 1000.0
    # 4 cores of other load measured; a run sized at 6 a moment ago hasn't loaded yet.
    fresh = [ticket(now - 1)]
    loaded = check_share.loaded_width(fresh, now)
    assert loaded == 0
    assert check_share.worker_width(12, 12.0, 4.0, 6, 1, 1, loaded) == (2.0, 2)
    # Once its workers show in the measurement, its reservation comes off the load.
    settled = [ticket(now - check_share.LOAD_RAMP_SECONDS)]
    assert check_share.loaded_width(settled, now) == 6
    assert check_share.worker_width(12, 12.0, 10.0, 6, 1, 1, 6) == (2.0, 2)


@pytest.mark.variant("two sessions' runs through the real slot, budget and order code get the planned widths and order")
def test_two_sessions_share_checks_end_to_end(db, check_workspace, brindle_home, monkeypatch):
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 2)
    monkeypatch.setattr(gates, "_concurrency", lambda ws: 2)
    monkeypatch.setattr(gates, "SLOT_POLL", 0.01)
    monkeypatch.setattr(spawn.os, "cpu_count", lambda: 12)
    monkeypatch.setattr(spawn, "_check_load", lambda: 0.0)
    monkeypatch.setattr(config, "user_settings", lambda: {"check_utilization": 1.0})
    names = ("a1", "a2", "a3", "b1")
    started = {name: threading.Event() for name in names}
    release = {name: threading.Event() for name in names}
    order, widths, errors = [], {}, []

    def check(cmd, path, env, *args, **kwargs):
        order.append(cmd)
        widths[cmd] = int(env["BRINDLE_CHECK_CPUS"])
        started[cmd].set()
        release[cmd].wait(10)
        return True, "ok"

    monkeypatch.setattr(autopilot, "run_check", check)

    def run(name, session, kind):
        ws = Workspace(f"ws-{name}", check_workspace.path, "worker", "worktree", name, "main",
                       check_workspace.path, None, "check", 0, session_root=session)
        own = DB(db.path)
        try:
            gates._run_queued(own, ws, name, {}, 30, kind=kind, session_id=session)
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(exc)
        finally:
            own.conn.close()

    def start(name, session, kind):
        thread = threading.Thread(target=run, args=(name, session, kind), daemon=True)
        thread.start()
        return thread

    def until(predicate):
        deadline = time.monotonic() + 10
        pause = threading.Event()
        while not predicate():
            assert time.monotonic() < deadline
            pause.wait(0.01)

    queued = lambda: check_share.queued_count(brindle_home / "locks")  # noqa: E731
    threads = [start("a1", "A", "merge_gate")]
    assert started["a1"].wait(10)
    threads.append(start("a2", "A", "warm"))
    assert started["a2"].wait(10)
    threads.append(start("a3", "A", "milestone"))
    until(lambda: queued() == 1)
    threads.append(start("b1", "B", "warm"))
    until(lambda: queued() == 2)

    # Session B has nothing running, so its later, lower-kind run goes before A's milestone.
    release["a1"].set()
    assert started["b1"].wait(10)
    assert not started["a3"].is_set()
    release["a2"].set()
    assert started["a3"].wait(10)
    release["b1"].set()
    release["a3"].set()
    for thread in threads:
        thread.join(10)

    assert errors == []
    assert order == ["a1", "a2", "b1", "a3"]
    assert widths == {"a1": 6, "a2": 6, "b1": 3, "a3": 6}
    assert check_share.running_tickets() == []


GIB = 2**30


class MemoryMachine:
    """Check runs on their own threads, on a 10 GB machine (so 1 GB of margin)
    with ``free`` GB available. A run ends when it is released."""

    def __init__(self, db, ws, monkeypatch):
        self.db, self.ws = db, ws
        self.free: float | None = 10
        self.width = 1     # the workers the CPU budget gives a run
        self.pids: dict[str, int] = {}     # the runs whose processes are sampled
        self.widths, self.looks, self.started, self.released, self.threads, self.errors = {}, {}, {}, {}, [], []
        monkeypatch.setattr(check_share, "worker_width", lambda *args: (float(self.width), self.width))
        monkeypatch.setattr(config, "host_check_concurrency", lambda: 4)
        monkeypatch.setattr(gates, "_concurrency", lambda ws: 4)
        monkeypatch.setattr(gates, "SLOT_POLL", 0.01)
        monkeypatch.setattr(config, "_memory_gb", lambda: 10)
        monkeypatch.setattr(spawn, "available_memory", self.available)
        monkeypatch.setattr(autopilot, "run_check", self.check)

    def available(self):
        name = threading.current_thread().name
        self.looks[name] = self.looks.get(name, 0) + 1
        return None if self.free is None else int(self.free * GIB)

    def check(self, cmd, cwd, env, *args, **kwargs):
        self.widths[cmd] = int(env["PYTEST_XDIST_AUTO_NUM_WORKERS"])
        if cmd in self.pids:
            check_share.started(SimpleNamespace(pid=self.pids[cmd]))
        self.started[cmd].set()
        self.released[cmd].wait(10)
        return True, "ok"

    def start(self, name, size):
        """Start a run whose last one-worker run held ``size`` GB (None: never measured)."""
        self.started[name], self.released[name] = threading.Event(), threading.Event()
        if size is not None:
            self.db.set_check_memory(self.ws.repo_root, name, size * GIB, 1)

        def run():
            own = DB(self.db.path)
            try:
                gates._run_queued(own, self.ws, name, {}, 30, session_id=name)
            except Exception as exc:  # noqa: BLE001 - surfaced when the test ends
                self.errors.append(exc)
            finally:
                own.conn.close()

        self.threads.append(threading.Thread(target=run, name=name, daemon=True))
        self.threads[-1].start()

    def runs(self, name):
        return self.started[name].wait(10)

    def waits(self, name):
        """Whether ``name`` was refused: it looks at the memory again only after that."""
        seen, pause, deadline = self.looks.get(name, 0), threading.Event(), time.monotonic() + 10
        while self.looks.get(name, 0) < seen + 2 and time.monotonic() < deadline:
            pause.wait(0.01)
        return self.looks.get(name, 0) >= seen + 2 and not self.started[name].is_set()

    def finish(self):
        for event in self.released.values():
            event.set()
        for thread in self.threads:
            thread.join(10)
        assert self.errors == [] and not any(thread.is_alive() for thread in self.threads)


@pytest.fixture
def memory_machine(db, check_workspace, monkeypatch):
    machine = MemoryMachine(db, check_workspace, monkeypatch)
    yield machine
    machine.finish()


@pytest.mark.variant("each run is held to its own recorded size: a big one's wait must not hold a small one")
def test_memory_run_too_big_for_free_memory_waits_while_a_smaller_one_starts(memory_machine):
    memory_machine.start("running", 2)
    assert memory_machine.runs("running")
    memory_machine.free = 5     # 1 is margin and 2 is the running check's, which it doesn't hold yet
    memory_machine.start("big", 4)
    assert memory_machine.waits("big")
    memory_machine.start("small", 1)
    assert memory_machine.runs("small")
    assert memory_machine.waits("big")
    memory_machine.free = 8     # with both others still running
    assert memory_machine.runs("big")


@pytest.mark.parametrize("cmd, recorded, free, workers", [
    pytest.param("pytest -n auto", None, 3.75, 1,
                 marks=pytest.mark.variant("a narrower run that fits must start, not wait for the CPU's width")),
    pytest.param("pytest -n auto", None, 4.1, 2,
                 marks=pytest.mark.variant("narrowing stops at the widest run that fits")),
    pytest.param("cargo build", (3 * GIB, 8), 5, None,     # None: it waits
                 marks=pytest.mark.variant("a command that ignores the width must not be sized down by it")),
])
def test_memory_run_starts_narrower_rather_than_wait(memory_machine, cmd, recorded, free, workers):
    memory_machine.start("running", None)     # one worker, never measured
    assert memory_machine.runs("running")
    memory_machine.free, memory_machine.width = free, 4
    if recorded:
        memory_machine.db.set_check_memory(memory_machine.ws.repo_root, cmd, *recorded)
    memory_machine.start(cmd, None)
    if workers is None:
        assert memory_machine.waits(cmd)
    else:
        assert memory_machine.runs(cmd)
        assert memory_machine.widths[cmd] == workers


@pytest.mark.variant("every running check's memory comes from one sampler's listing, not a ps each")
def test_memory_one_sampler_looks_at_all_running_checks(memory_machine, monkeypatch):
    lookers = set()

    def processes():
        lookers.add(threading.get_ident())
        return {11: (1, 11, GIB), 22: (1, 22, 2 * GIB)}

    monkeypatch.setattr(check_share, "process_memory", processes)
    monkeypatch.setattr(check_share, "MEMORY_SAMPLE_SECONDS", 0.01)
    memory_machine.pids = {"a": 11, "b": 22}
    memory_machine.start("a", 1)
    memory_machine.start("b", 1)
    assert memory_machine.runs("a") and memory_machine.runs("b")
    held, pause, deadline = {}, threading.Event(), time.monotonic() + 10
    while held != {"a": GIB, "b": 2 * GIB} and time.monotonic() < deadline:
        held = {ticket.session_id: ticket.used for ticket in check_share.running_tickets()}
        pause.wait(0.01)
    assert held == {"a": GIB, "b": 2 * GIB}
    assert len(lookers) == 1


@pytest.mark.parametrize("free", [
    pytest.param(0,marks=pytest.mark.variant("a check bigger than the free memory must still run, alone")),
    pytest.param(None, marks=pytest.mark.variant("memory that can't be read must not read as plenty")),
])
def test_memory_too_short_for_any_check_runs_them_one_at_a_time(memory_machine, free):
    memory_machine.free = free
    memory_machine.start("first", 1)
    assert memory_machine.runs("first")
    memory_machine.start("second", 1)
    assert memory_machine.waits("second")
    memory_machine.released["first"].set()
    assert memory_machine.runs("second")


@pytest.mark.variant("small runs must not go on taking the memory that a big one has waited its longest for")
def test_memory_wait_past_its_limit_is_not_passed_by_a_later_run(memory_machine, monkeypatch):
    monkeypatch.setattr(gates, "ROOM_WAIT_MAX", 0.0)
    memory_machine.start("running", 2)
    assert memory_machine.runs("running")
    memory_machine.free = 5
    memory_machine.start("big", 4)
    assert memory_machine.waits("big")
    memory_machine.start("small", 1)     # fits beside the running check, as above
    assert memory_machine.waits("small")
    memory_machine.released["running"].set()
    assert memory_machine.runs("big")
    assert memory_machine.waits("small")
    memory_machine.released["big"].set()
    assert memory_machine.runs("small")


@contextmanager
def older_brindle_ticket(name, width):
    """A live ticket as a brindle from before the memory budget writes it."""
    path = config.brindle_home() / "locks" / f"check-running-{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as held:
        filelock.acquire(held, blocking=False)
        path.write_text(json.dumps({"pid": os.getpid(), "width": width, "started_at": time.time(),
                                    "session_id": name, "kind": "review", "sized_at": time.time()}), encoding="utf-8")
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


@pytest.mark.variant("during an upgrade, runs of the old version must neither go uncounted nor stall one for good")
def test_memory_wait_beside_an_older_brindles_runs_ends(memory_machine, monkeypatch):
    memory_machine.free = 4     # 1 is margin; the old run's 6 workers count 2.8
    with older_brindle_ticket("waiting", 0):
        with older_brindle_ticket("running", 6):
            memory_machine.start("new", 1)
            assert memory_machine.waits("new")
            monkeypatch.setattr(gates, "ROOM_WAIT_MAX", 0.0)
            memory_machine.start("waited out", 1)
            assert memory_machine.runs("waited out")     # though the old run never ends
            memory_machine.released["waited out"].set()
            assert memory_machine.waits("new")
        assert memory_machine.runs("new")     # an old run that itself waits holds up nothing


@pytest.mark.variant("cancelling a wait for memory, not CPU, must leave neither a slot nor a reservation behind")
def test_memory_wait_cancelled_frees_its_slot_and_ticket(memory_machine, monkeypatch):
    monkeypatch.setattr(gates, "ROOM_WAIT_MAX", 0.0)     # so it has reserved its memory when it is cancelled
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 2)
    memory_machine.start("running", 2)
    assert memory_machine.runs("running")
    memory_machine.free = 0
    here = threading.current_thread().name
    with pytest.raises(gates.Abandoned):
        gates._run_queued(memory_machine.db, memory_machine.ws, "cancelled", {}, 30, session_id="cancelled",
                          cancel=lambda: memory_machine.looks.get(here, 0) > 0)
    assert [ticket.session_id for ticket in check_share.running_tickets()] == ["running"]
    with gates._check_slot(2, cancel=lambda: True):
        pass


@pytest.mark.variant("what a check holds is already gone from the available memory; only its unused part comes off")
def test_memory_a_running_check_holds_is_not_reserved_twice():
    def ticket(**changes):
        return check_share.RunningTicket(1, started_at=1.0, session_id="s", kind="review", **changes)

    running, mine = ticket(width=6, memory=3 * GIB, used=GIB), ticket(width=0)
    # 6 GB available, 1 of margin, and 2 the running check may still grow by.
    assert check_share.memory_fits(3 * GIB, 6 * GIB, 10 * GIB, [running, mine], mine)
    assert not check_share.memory_fits(3 * GIB + 1, 6 * GIB, 10 * GIB, [running, mine], mine)


@pytest.fixture
def scoped_workspace(db, repo, check_workspace, monkeypatch):
    """A branch whose scoped check selects tests/test_new.py: twelve cases of one test."""
    ws = workspaces.create(db, str(repo), "feat").workspace
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 4)
    monkeypatch.setattr(gates, "_concurrency", lambda ws: 4)
    monkeypatch.setattr(check_scope, "pytest_targets", lambda *args: ["tests/test_new.py"])
    (Path(ws.path) / "tests").mkdir()
    (Path(ws.path) / "tests/test_new.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', range(12))\ndef test_case(n):\n    pass\n", encoding="utf-8")
    return ws


@pytest.mark.variant("the gate must size a scoped run by what its tests took in earlier runs")
def test_memory_scoped_run_starts_the_workers_its_tests_are_worth(db, scoped_workspace, monkeypatch):
    monkeypatch.setattr(check_share, "worker_width", lambda *args: (8.0, 8))
    widths, each = [], [0.0]

    def check(cmd, cwd, env, cap):
        width = int(env["PYTEST_XDIST_AUTO_NUM_WORKERS"])
        widths.append(width)
        cases = "".join(f'<testcase classname="tests.test_new" name="test_case[{n}]" time="{each[0]}"/>'
                        for n in range(12))
        took = 1 + max(12 * each[0] / width, each[0])     # a worker costs a second to start
        for option in shlex.split(env.get("PYTEST_ADDOPTS", "")):
            if option.startswith("--junit-xml="):
                Path(option.partition("=")[2]).write_text(
                    f'<testsuites><testsuite time="{took}">{cases}</testsuite></testsuites>', encoding="utf-8")
        return True, "ok"

    def run(seconds, limit=30):
        each[0] = seconds
        against = ("main", ["tests/test_new.py"])
        # The outer check may already have its own JUnit report in PYTEST_ADDOPTS.
        assert gates.run_checked(db, scoped_workspace, "pytest -n auto", {"PYTEST_ADDOPTS": ""},
                                 limit, against=against)[0]
        return widths[-1]

    monkeypatch.setattr(autopilot, "run_check", check)
    assert run(2) == 8     # never timed, and the scan sees one test: every thread
    assert run(2) == 5     # 24 s of tests: a sixth worker would save less than it costs
    run(1190 / 12)     # now timed at 1190 s in all
    waiter = gates._enqueue(config.brindle_home() / "locks" / "check-queue", time.time() + 3600, 1)
    try:
        assert run(1190 / 12, 600) == 8     # others wait: the limit must not cut it to the two that fit in it
    finally:
        gates._dequeue(waiter)
    run(0.01)
    assert run(0.01) == 1


@pytest.mark.variant("a command that names its workers starts that many, whatever its tests or the CPU budget")
def test_memory_named_workers_are_reserved(db, scoped_workspace, monkeypatch):
    monkeypatch.setattr(check_share, "worker_width", lambda *args: (2.0, 2))
    reserved = []
    monkeypatch.setattr(autopilot, "run_check", lambda *args: (
        reserved.extend((t.width, t.memory) for t in check_share.running_tickets()), (True, "ok"))[1])
    gates.run_checked(db, scoped_workspace, "pytest -n 4", {}, 30, against=("main", ["tests/test_new.py"]))
    assert reserved == [(4, check_share.memory_size(4, None))]


def test_memory_a_real_pytest_run_records_its_tests(db, repo, check_workspace):
    ws = workspaces.create(db, str(repo), "feat").workspace
    (Path(ws.path) / "tests").mkdir()
    (Path(ws.path) / "tests/test_t.py").write_text("class TestC:\n    def test_a(self):\n        pass\n",
                                                   encoding="utf-8")
    ok, out = gates.run_checked(db, ws, f"{PYTHON} -m pytest -q -p no:cacheprovider tests",
                                {"PYTEST_ADDOPTS": ""}, 30, full=True)
    assert ok, out
    assert list(db.test_durations(ws.repo_root, ["tests/test_t.py"])) == ["tests/test_t.py::TestC::test_a"]


@pytest.mark.parametrize("selected, history, workers", [
    pytest.param({"tests/test_a.py": 21}, {}, 3,
                 marks=pytest.mark.variant("an exact count never timed takes a worker for each ten tests")),
    pytest.param({"tests/test_a.py": 2, "tests/test_b.py": 6},
                 {"tests/test_a.py::test_x": 4.0, "tests/test_a.py::test_y": 4.0}, 6,
                 marks=pytest.mark.variant("tests never timed count at the mean of the rest, not as nothing")),
    pytest.param({"tests/test_a.py": 8},
                 {"tests/test_a.py::test_slow": 40.0, **{f"tests/test_a.py::test_{n}": 0.01 for n in range(7)}},
                 1, marks=pytest.mark.variant("more workers can't shorten the longest test")),
])
def test_memory_workers_for_a_runs_tests(selected, history, workers):
    assert check_share.workers_for(selected, 8, history, 1.0, estimated=False) == workers


@pytest.mark.variant("each worker more or fewer than measured moves the size, never below the floor")
def test_memory_size_follows_the_workers_a_run_gets():
    assert check_share.memory_size(9, None) > check_share.memory_size(1, None)
    measured = (2 * GIB, 4)
    assert check_share.memory_size(8, measured) > check_share.memory_size(4, measured) == 2 * GIB
    assert 2 * GIB > check_share.memory_size(2, measured) > check_share.MEMORY_LEAST
    assert check_share.memory_size(1, (GIB // 2, 8)) == check_share.MEMORY_LEAST
