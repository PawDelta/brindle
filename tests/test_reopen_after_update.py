import asyncio
import threading
from types import SimpleNamespace

import pytest

from brindle.daemon import events, lifecycle
from brindle.db import Agent, Workspace


@pytest.mark.variant("background checks must not compete with the sessions coming back after an update")
def test_readiness_sweep_waits_until_session_recovery_finishes(monkeypatch):
    recovery = lifecycle.Recovery()
    recovery.sweeps_ready.clear()
    activity = lifecycle.Activity(SimpleNamespace(state=SimpleNamespace()))
    activity.state.recovery = recovery
    readiness_runs = []
    ticks = 0

    async def wait(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            recovery.sweeps_ready.set()

    def readiness(self):
        readiness_runs.append(ticks)

    changed = iter((False, True))
    monkeypatch.setattr("brindle.daemon.session_review.ReadinessWatch.sweep_safely", readiness)
    monkeypatch.setattr(lifecycle, "_purge_typed_words", lambda: None)
    monkeypatch.setattr(lifecycle, "_sync_shared_docs", lambda: None)
    monkeypatch.setattr(lifecycle, "_send_share_invites", lambda: None)
    monkeypatch.setattr(lifecycle.upgrade.InstallWatch, "changed", lambda self: next(changed))
    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(lifecycle, "_restart_on_update", lambda *args: setattr(server, "should_exit", True))
    asyncio.run(lifecycle._watch(server, activity, False, wait=wait, clock=lambda: 0))

    assert readiness_runs == [2]


def test_git_sweep_waits_for_recovery_then_processes_open_session_first_in_batches(db, tmp_path, monkeypatch):
    from brindle import status_cache, view

    names = ["one", "two", "three", "four", "five"]
    for name in names:
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main",
                                   str(tmp_path / name), None, name, 0))
    db.add_agent(Agent("lead", "five", "supervisor", "claude", None, "interactive", "paused", "", None, 0))
    recovery = lifecycle.Recovery()
    recovery.lead_id = "lead"
    recovery.sweeps_ready.clear()
    read_order = []
    monkeypatch.setattr(status_cache, "upstream_ref_names", lambda *args: ())
    monkeypatch.setattr(events, "_checkout_marker", lambda *args: None)
    monkeypatch.setattr(events, "_read_status", lambda shared, status, ws, now, marker:
                        read_order.append(ws.id) or {"ahead": 0, "behind": 0, "dirty": 0})
    monkeypatch.setattr(view, "store_counts", lambda *args: None)
    feed = events.Feed(db, panes=list, recovery=recovery)

    assert feed._git_sweep(0) == []
    assert read_order == []

    recovery.sweeps_ready.set()
    feed._git_sweep(0)
    assert read_order == ["five", "one", "two", "three"]
    feed._git_sweep(0)

    assert read_order == ["five", "one", "two", "three", "four"]
    feed._git_sweep(events.GIT_SECONDS)     # only the startup sweep is batched
    assert len(read_order) == 10


@pytest.mark.variant("a sweep in batches must not forget the workspaces outside its batch")
def test_git_observations_survive_batched_sweeps_for_idle_workspaces(db, tmp_path, monkeypatch):
    from brindle import status_cache

    for name in ["w", "x", "y", "z", "last"]:     # one more than a batch
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main",
                                   str(tmp_path / name), None, name, 0))
    marker = events._CheckoutMarker(None, (), None)
    reads = []
    monkeypatch.setattr(status_cache, "upstream_ref_names", lambda *args: ())
    monkeypatch.setattr(events, "_checkout_marker", lambda *args: marker)
    monkeypatch.setattr(events, "_read_status", lambda shared, status, ws, now, seen:
                        reads.append(now) or {"ahead": 0, "behind": 0, "dirty": 0})

    feed = events.Feed(db, panes=list, recovery=lifecycle.Recovery())
    feed._git_sweep(0)
    feed._git_sweep(0)
    feed._git_sweep(5)

    assert reads == [0] * 5
    assert "w" in feed._changes.observed
    assert db.delete_workspace("w")
    feed._git_sweep(10)
    assert "w" not in feed._changes.observed


@pytest.mark.variant("a stuck recovery write must neither block the checks nor hold them past the deadline")
def test_watch_and_git_feed_do_not_wait_on_recovery_record_write(db, tmp_path, monkeypatch):
    db.add_workspace(Workspace("w", "/repo", "w", "worktree", "w", "main", str(tmp_path), None, "w", 0))
    recovery = lifecycle.Recovery()
    activity = lifecycle.Activity(SimpleNamespace(state=SimpleNamespace(recovery=recovery)))
    entered, release = threading.Event(), threading.Event()
    attempted = []

    released_by_test = []

    def blocked_record(_entries):
        entered.set()
        # Bounded: a caller that takes the recovery lock would otherwise hang the test.
        released_by_test.append(release.wait(5))
        return False

    def resume(rec):
        rec.record = [{"id": "lead", "tries": 0}]
        attempted.append(rec.trying(rec.record[0]))

    async def tick(_seconds):
        return None

    monkeypatch.setattr(lifecycle, "_recover_jobs", lambda: None)
    monkeypatch.setattr(lifecycle, "_record_resume", blocked_record)
    monkeypatch.setattr(lifecycle, "resume_after_start", resume)
    monkeypatch.setattr(lifecycle, "_purge_typed_words", lambda: None)
    monkeypatch.setattr(lifecycle, "_sync_shared_docs", lambda: None)
    monkeypatch.setattr(lifecycle, "_send_share_invites", lambda: None)

    async def check_gates():
        task = await lifecycle._recover_after_start(activity, recovery, idle_exit=True)
        assert task is not None
        assert await asyncio.to_thread(entered.wait, 5)
        batches = []
        monkeypatch.setattr(events, "_sweep_git", lambda *args, **kwargs: batches.append(args[-1]))
        feed = events.Feed(db, panes=list, recovery=recovery)
        try:
            assert not recovery.sweeps_ready.is_set()
            assert feed._git_sweep(0) == []
            assert batches == []
            server = SimpleNamespace(should_exit=False)
            monkeypatch.setattr(lifecycle.upgrade.InstallWatch, "changed", lambda self: True)
            monkeypatch.setattr(lifecycle, "_restart_on_update",
                                lambda *args: setattr(server, "should_exit", True))
            readiness_runs = []
            monkeypatch.setattr("brindle.daemon.session_review.ReadinessWatch.sweep_safely",
                                lambda self: readiness_runs.append(True))
            await lifecycle._watch(server, activity, False, wait=tick, clock=lambda: 0)
            assert server.should_exit and readiness_runs == []

            # Still stuck at the deadline: both callers run their checks anyway.
            deadline = recovery.born + lifecycle.RESUME_STALL
            feed._git_sweep(deadline)
            assert len(batches) == 1
            server.should_exit = False
            await lifecycle._watch(server, activity, False, wait=tick, clock=lambda: deadline)
            assert readiness_runs == [True]
            assert not task.done()
        finally:
            release.set()
        await task

    asyncio.run(check_gates())

    assert released_by_test == [True]
    assert attempted == [False]
    assert recovery.sweeps_ready.is_set()
