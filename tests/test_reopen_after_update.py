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


def test_git_observations_survive_batched_sweeps_for_idle_workspaces(db, tmp_path, monkeypatch):
    from brindle import status_cache

    db.add_workspace(Workspace("w", "/repo", "w", "worktree", "w", "main", str(tmp_path), None, "w", 0))
    marker = events._CheckoutMarker(None, (), None)
    reads = []
    monkeypatch.setattr(status_cache, "upstream_ref_names", lambda *args: ())
    monkeypatch.setattr(events, "_checkout_marker", lambda *args: marker)
    monkeypatch.setattr(events, "_read_status", lambda shared, status, ws, now, seen:
                        reads.append(now) or {"ahead": 0, "behind": 0, "dirty": 0})

    feed = events.Feed(db, panes=list)
    feed._git_sweep(0)
    feed._git_sweep(5)

    assert reads == [0]
    assert "w" in feed._changes.observed
    assert db.delete_workspace("w")
    feed._git_sweep(10)
    assert "w" not in feed._changes.observed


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


def test_git_sweep_is_released_when_recovery_gives_up_on_a_hung_session(db, tmp_path, monkeypatch):
    import contextlib
    import time
    from brindle import agents, bus, pipeline, procs, spawn, tasks, tmux
    from brindle import db as db_module

    server_id = tmux.current_server()
    for session_id in ("lead", "peer"):
        path = tmp_path / session_id
        path.mkdir()
        workspace_id = f"w-{session_id}"
        db.add_workspace(Workspace(workspace_id, str(tmp_path), session_id, "worktree", session_id, "main",
                                   str(path), None, session_id, 0))
        db.add_agent(Agent(session_id, workspace_id, "supervisor", "claude", None, "interactive", "paused", "",
                           None, time.time(), tmux_server=server_id))
    lifecycle._record_resume([{"id": "lead", "server": server_id}, {"id": "peer", "server": server_id}])
    lifecycle.record_viewed("lead")

    recovery = lifecycle.Recovery()
    activity = lifecycle.Activity(SimpleNamespace(state=SimpleNamespace(recovery=recovery)))
    entered, release = threading.Event(), threading.Event()
    clock = [100.0]
    real_db = db_module.DB
    real_join = threading.Thread.join
    monkeypatch.setattr(db_module, "DB", lambda path=None: real_db(path or db.path))
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(lifecycle, "RESUME_STALL", 2.0)
    monkeypatch.setattr(lifecycle, "_recover_jobs", lambda: None)
    monkeypatch.setattr(agents, "shared_launch_checks", contextlib.nullcontext)
    monkeypatch.setattr(agents, "warm_launch_profiles", lambda *args: [])
    monkeypatch.setattr(spawn, "wait_for_room", lambda *args, **kwargs: None)
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: 0)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *args, **kwargs: None)

    def blocked_record(_entries):
        entered.set()
        release.wait()
        return False

    def fast_join(thread, seconds=None):
        if thread.name.startswith("brindle-resume-"):
            assert entered.wait(5)
            clock[0] += seconds or 0
            return real_join(thread, 0)
        return real_join(thread, seconds)

    monkeypatch.setattr(lifecycle, "_record_resume", blocked_record)
    monkeypatch.setattr(threading.Thread, "join", fast_join)
    batches = []
    monkeypatch.setattr(events, "_sweep_git", lambda *args, **kwargs: batches.append(args[-1]))

    async def check_cutoff():
        task = await lifecycle._recover_after_start(activity, recovery, idle_exit=True)
        assert task is not None
        assert await asyncio.to_thread(recovery.sweeps_ready.wait, 5)
        assert entered.is_set() and not release.is_set()
        assert not task.done()
        feed = events.Feed(db, panes=list, recovery=recovery)
        feed._git_sweep(clock[0])
        assert batches == [["w-lead", "w-peer"]]
        release.set()
        await task

    try:
        asyncio.run(check_cutoff())
    finally:
        release.set()

    assert recovery.idle.is_set()
