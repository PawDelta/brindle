import json
import os
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from brindle import autopilot, check_share, config, gates, spawn, workspaces
from brindle.db import Workspace


@pytest.fixture
def check_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 1)
    monkeypatch.setattr(gates, "_concurrency", lambda ws: 1)
    monkeypatch.setattr(spawn, "check_no_room", lambda root: None)
    path = str(tmp_path)
    return Workspace("ws", path, "worker", "worktree", "feat", "main", path, None, "check", 0,
                     session_root="owner")


@pytest.mark.variant("a merge gate's live ticket must carry its owner, kind, and actual worker width")
def test_merge_gate_records_running_ticket(db, repo, check_workspace, monkeypatch):
    ws = workspaces.create(db, str(repo), "feat", session_root=check_workspace.session_root).workspace
    monkeypatch.setattr(config, "check_xdist_workers", lambda slots: 3)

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
