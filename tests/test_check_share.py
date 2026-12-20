import json
import os
import time
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

import pytest

from brindle import autopilot, check_share, config, gates, spawn, workspaces
from brindle.db import Workspace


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


def test_order_kind_then_arrival_and_dead_waiter(order_queue):
    queue, enqueue = order_queue
    dead = enqueue("owner", "merge_gate", 1)
    dead.file.close()  # process exit releases the lock and leaves the file
    warm = enqueue("owner", "warm", 2)
    later = enqueue("owner", "merge_gate", 4)
    # Its next command re-enters later but retains the run's original place.
    with gates.queue_place(3), gates._check_slot(1, lambda: True, session_id="owner", kind="merge_gate"):
        assert gates._waiting_ahead(queue, later.name) == []
        assert gates._waiting_ahead(queue, warm.name) == [1]
    assert not dead.path.exists()


@pytest.mark.variant("an older warm check must eventually outrank fresh gates in its session")
def test_order_warm_ages_under_arriving_merge_gates(order_queue, monkeypatch):
    queue, enqueue = order_queue
    now = 0
    monkeypatch.setattr(gates, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    warm = enqueue("owner", "warm", now)
    for now in (59, 119, 179):
        with gates._check_slot(1, lambda: True, session_id="owner", kind="merge_gate"):
            pass
    review = enqueue("owner", "review", now)
    assert gates._waiting_ahead(queue, review.name) == [1]
    now = 180
    with pytest.raises(gates.Abandoned):
        with gates._check_slot(1, lambda: True, session_id="owner", kind="merge_gate"):
            pytest.fail("a later gate passed the fully aged warm check")
    assert gates._waiting_ahead(queue, warm.name) == []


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
    pytest.param(1.0, [(2, [((6,), 11), ((6,), 11)], 1, 1)], id="fractional-free-budget",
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
    monkeypatch.setattr(check_share.procs, "alive", lambda pid: pid == os.getpid())
    config_keys = ("BRINDLE_CHECK_CPUS", "PYTEST_XDIST_AUTO_NUM_WORKERS", "VITEST_MAX_WORKERS")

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
                for path in locks.glob("check-running-fake-*.json"):
                    path.unlink()
                for j, width in enumerate(widths):
                    path = locks / f"check-running-fake-{j}.json"
                    path.write_text(json.dumps({
                        "pid": dead_pid if width < 0 else os.getpid(), "width": abs(width),
                        "started_at": time.time(), "session_id": "fake", "kind": "review",
                    }), encoding="utf-8")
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


def test_ticket_for_dead_pid_is_ignored(brindle_home, monkeypatch):
    locks = brindle_home / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    dead_pid = os.getpid() + 1
    (locks / "check-running-dead.json").write_text(json.dumps({
        "pid": dead_pid, "width": 2, "started_at": time.time(), "session_id": "old", "kind": "review",
    }), encoding="utf-8")
    probe = check_share.procs.pidctl.probe

    def probe_pid(pid):
        if pid == dead_pid:
            raise ProcessLookupError
        return probe(pid)

    monkeypatch.setattr(check_share.procs.pidctl, "probe", probe_pid)
    with check_share.running_ticket(locks, width=2, kind="review", session_id="live"):
        assert [ticket.session_id for ticket in check_share.running_tickets()] == ["live"]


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
        with slot(*args, **kwargs):
            clock[0] += 2.5
            yield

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
