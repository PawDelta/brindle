from dataclasses import replace
from types import SimpleNamespace

import pytest

from brindle import tmux
from brindle.daemon import routes_read, session_review as review
from brindle.db import Agent, DB, Task, Workspace


@pytest.mark.variant("another session's queued task must be neither loaded nor counted")
def test_readiness_reads_only_its_own_queue(monkeypatch, tmp_path):
    db = DB(":memory:")
    ws = Workspace("ws", str(tmp_path), "session", "worktree", "session", "main",
                   str(tmp_path), None, "brindle-session", 1)
    root = Agent("root", ws.id, "lead", "codex", None, "session", "idle", "", None, 1)
    db.add_workspace(ws)
    db.add_agent(root)
    db.add_agent(replace(root, id="worker", parent_id=root.id, status="done"))
    db.add_agent(replace(root, id="nested", parent_id="worker", status="done"))
    db.add_autopilot(root.id)
    db.update_autopilot(root.id, state="done")
    task = Task("unrelated", str(tmp_path), None, "other", ws.id, "developer", "work", "assign",
                1, None, None, None, None, "pending", 1)
    db.add_task(task)
    monkeypatch.setattr(review.workspaces, "refresh_branch", lambda _, ws: ws)
    monkeypatch.setattr(review.status_cache, "tracked_dirty", lambda _: [])
    monkeypatch.setattr(review, "has_pr_target", lambda _: True)
    monkeypatch.setattr(review.session_sync, "pr_block", lambda _: None)

    queue_reads = []
    original = db.list_tasks

    def counted(*args, **kwargs):
        queue_reads.append(None)
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "list_tasks", counted)
    request = SimpleNamespace(path_params={"root": root.id})
    read = routes_read.session_readiness.__wrapped__
    assert read(db, request)["ready"]
    assert read(db, request)["ready"]
    db.add_task(replace(task, id="nested-work", caller_id="nested", state="held"))
    assert not read(db, request)["ready"]
    assert len(queue_reads) == 0


@pytest.mark.parametrize("listing_fails", [
    pytest.param(False, id="snapshot", marks=pytest.mark.variant("a successful listing avoids all per-worker probes")),
    pytest.param(True, id="fallback"),
])
def test_readiness_batches_worker_panes(monkeypatch, tmp_path, listing_fails):
    db = DB(":memory:")
    ws = Workspace("ws", str(tmp_path), "session", "worktree", "session", "main",
                   str(tmp_path), None, "brindle-session", 1)
    root = Agent("root", ws.id, "lead", "codex", None, "interactive", "idle", "", None, 1)
    db.add_workspace(ws)
    db.add_agent(root)
    worker = replace(root, id="worker", parent_id=root.id, mode="assign", status="processing",
                     tmux_window="%1", tmux_server="readiness")
    db.add_agent(worker)
    db.add_agent(replace(worker, id="nested", parent_id=worker.id, tmux_window="%2"))
    db.add_autopilot(root.id)
    db.update_autopilot(root.id, state="done")
    monkeypatch.setattr(review.status_cache, "tracked_dirty", lambda _: [])
    monkeypatch.setattr(review, "has_pr_target", lambda _: True)
    monkeypatch.setattr(review.session_sync, "pr_block", lambda _: None)
    snapshots = []
    individual = []

    def panes(server):
        snapshots.append(None)
        if listing_fails:
            raise tmux.PanesUnknown("incomplete synthetic pane listing", {})
        live = tmux.PaneSnapshot(server)
        live.outcome = {"exit": 0}
        live.update({"%1": True, "%2": True})
        return live

    monkeypatch.setattr(tmux, "list_panes", panes)
    monkeypatch.setattr(tmux, "DIALECT", SimpleNamespace())
    monkeypatch.setattr(tmux, "window_alive", lambda *_, **__: individual.append(None) or True)
    assert review.reasons(db, root, ws)
    assert len(snapshots) == 1
    assert len(individual) == (2 if listing_fails else 0)

    db.set_status("worker", "done")
    db.set_status("nested", "done")
    assert not review.reasons(db, root, ws)
    assert len(snapshots) == 1
