import asyncio
from types import SimpleNamespace

from brindle.daemon import events, lifecycle
from brindle.db import Agent, Workspace


def test_readiness_sweep_waits_until_session_recovery_finishes(monkeypatch):
    recovery = SimpleNamespace(progress=lambda: {"pending": 1})
    activity = lifecycle.Activity(SimpleNamespace(state=SimpleNamespace()))
    activity.state.recovery = recovery
    readiness_runs = []
    ticks = 0

    async def wait(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            activity.state.recovery = None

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
    active = True
    recovery = SimpleNamespace(lead_id="lead", progress=lambda: {"pending": ["lead"]} if active else None)
    batches = []

    def sweep(shared, db_, now, git_status, alive, panes, workspace_ids=None):
        batches.append(workspace_ids)

    monkeypatch.setattr(events, "_sweep_git", sweep)
    feed = events.Feed(db, panes=list, recovery=recovery)

    assert feed._git_sweep(0) == []
    assert batches == []

    active = False
    feed._git_sweep(0)
    feed._git_sweep(0)

    assert batches[0] == ["five", "one", "two", "three"]
    assert batches[1] == ["four"]
