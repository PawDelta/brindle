import asyncio
import threading
from types import SimpleNamespace

from brindle.daemon import events, lifecycle
from brindle.db import Agent, Workspace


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
    names = ["one", "two", "three", "four", "five"]
    for name in names:
        db.add_workspace(Workspace(name, "/repo", name, "worktree", name, "main",
                                   str(tmp_path / name), None, name, 0))
    db.add_agent(Agent("lead", "five", "supervisor", "claude", None, "interactive", "paused", "", None, 0))
    recovery = lifecycle.Recovery()
    recovery.lead_id = "lead"
    recovery.sweeps_ready.clear()
    batches = []

    def sweep(shared, db_, now, git_status, alive, panes, workspace_ids=None):
        batches.append(workspace_ids)

    monkeypatch.setattr(events, "_sweep_git", sweep)
    feed = events.Feed(db, panes=list, recovery=recovery)

    assert feed._git_sweep(0) == []
    assert batches == []

    recovery.sweeps_ready.set()
    feed._git_sweep(0)
    feed._git_sweep(0)

    assert batches[0] == ["five", "one", "two", "three"]
    assert batches[1] == ["four"]


def test_watch_and_git_feed_do_not_wait_on_recovery_record_write(db, monkeypatch):
    recovery = lifecycle.Recovery()
    activity = lifecycle.Activity(SimpleNamespace(state=SimpleNamespace(recovery=recovery)))
    entered, release = threading.Event(), threading.Event()
    attempted = []

    def blocked_record(_entries):
        entered.set()
        release.wait()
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
            await lifecycle._watch(server, activity, False, wait=tick, clock=lambda: 0)
            assert server.should_exit
        finally:
            release.set()
        await task

    asyncio.run(check_gates())

    assert attempted == [False]
    assert recovery.sweeps_ready.is_set()
