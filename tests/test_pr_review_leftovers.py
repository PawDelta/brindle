import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from brindle import agents, disk, git, pr_review, procs, tmux
from brindle.db import Agent, DB


@pytest.fixture
def checkout(repo, tmp_path, brindle_home, monkeypatch):
    db = DB(":memory:")
    base = git.head(repo)
    git.run(["commit", "--allow-empty", "-qm", "PR"], repo)
    target = pr_review.Target(str(repo), base, git.head(repo))
    scratch = tmp_path / "brindle-pr-review-test"
    tree = scratch / "tree"
    tree.mkdir(parents=True)
    folders = scratch.stat(), tree.stat()
    excluded = []
    ws = pr_review._workspace(db, target, scratch, excluded)
    db.add_agent(Agent("reviewer", ws.id, "review", "claude", None, "review", "done",
                       "%1", None, ws.created_at, review_sha=target.head_sha))
    db.add_review(ws.id, target.head_sha, "reviewer", True, "Approved")
    pr_review._save_owner(ws.id, [ws.id, ws.path, ws.created_at, pr_review._identity(db.get_agent("reviewer")),
                                 None, {"folders": [pr_review._folder_identity(folder) for folder in folders]}])
    monkeypatch.setattr(tmux, "list_sessions", lambda: [])
    monkeypatch.setattr(tmux, "session_panes", lambda _: [])
    monkeypatch.setattr(tmux, "session_infos", lambda **_: [])
    monkeypatch.setattr(tmux, "session_attached", lambda _: False)
    monkeypatch.setattr(tmux, "kill_session", lambda _: None)
    monkeypatch.setattr(tmux, "server_pid", lambda: None)
    monkeypatch.setattr(tmux, "window_pids", lambda _: [])
    monkeypatch.setattr(procs, "table", lambda: {})
    monkeypatch.setattr(disk, "_cwds", lambda *_: {})
    monkeypatch.setattr(pr_review, "_alive", lambda _: False)
    return db, ws, target, scratch, folders, excluded


def test_verdict_cleanup_stops_reviewers_child(checkout, monkeypatch):
    db, ws, target, scratch, folders, excluded = checkout
    reviewer = db.get_agent("reviewer")
    running = {42: ws.path}
    monkeypatch.setattr(pr_review, "_alive", lambda _: bool(running))
    monkeypatch.setattr(agents, "_stop", lambda *_: running.clear())
    monkeypatch.setattr(agents, "owns_pane", lambda *_: True)
    monkeypatch.setattr(disk, "_cwds", lambda *_: running)
    table = {
        41: procs.Proc(41, 1, "brindle mcp", argv=("brindle", "mcp"),
                       env={"BRINDLE_AGENT_ID": reviewer.id, "BRINDLE_HOME": os.environ["BRINDLE_HOME"]}),
        42: procs.Proc(42, 41, "test-command"),
    }
    monkeypatch.setattr(procs, "table", lambda: table if running else {})

    pr_review._cleanup(db, ws, target, scratch, reviewer, folders, scratch.parent / "owner", None, excluded)

    assert db.get_workspace(ws.id) is None
    assert not scratch.exists()


@pytest.mark.parametrize("removed_tree", [
    False,
    pytest.param(True, marks=pytest.mark.variant("Git removed the tree before scratch cleanup")),
])
def test_sweep_recovers_after_workspace_removal(checkout, monkeypatch, removed_tree):
    db, ws, target, scratch, _, _ = checkout
    # A newer review owns the range marker. Recovery must leave it alone.
    lock = pr_review._range_lock(ws.repo_root, target.base_sha, target.head_sha)
    lock.parent.mkdir(parents=True, exist_ok=True)
    owner = lock.with_suffix(".owner")
    newer = json.dumps(["newer", str(scratch.parent / "newer" / "tree"), ws.created_at, None])
    owner.write_text(newer)
    run = git.run

    def fail_remove(command, cwd, **kwargs):
        if command[:2] == ["worktree", "remove"]:
            assert db.get_workspace(ws.id) is None
            if removed_tree:
                run(command, cwd, **kwargs)
            raise RuntimeError("interrupted worktree removal")
        return run(command, cwd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(git, "run", fail_remove)
        assert not pr_review.sweep_leftovers(db)
    assert db.get_workspace(ws.id) is None
    assert Path(ws.path).is_dir() != removed_tree

    assert pr_review.sweep_leftovers(db)
    assert not scratch.exists()
    assert owner.read_text() == newer


@pytest.mark.parametrize("record_kind,replacement", [
    ("current", True),
    ("legacy", True),
    pytest.param("legacy", False, marks=pytest.mark.variant("creation times prove legacy ownership")),
])
def test_sweep_checkout_identity(checkout, monkeypatch, record_kind, replacement):
    db, ws, target, scratch, folders, _ = checkout
    original_identity = pr_review._folder_identity

    def with_birthtime(folder):
        device, inode, _ = original_identity(folder)
        # The current record must detect even an older folder moved into place.
        original = any(os.path.samestat(folder, old) for old in folders)
        return [device, inode, ws.created_at + (1 if record_kind == "legacy" and not original else -1)]

    monkeypatch.setattr(pr_review, "_folder_identity", with_birthtime)
    record = [ws.id, ws.path, ws.created_at, pr_review._identity(db.get_agent("reviewer"))]
    if record_kind == "current":
        record.extend([None, {"folders": [with_birthtime(folder) for folder in folders]}])
    pr_review._save_owner(ws.id, record)
    if replacement:
        tree = Path(ws.path)
        moved = scratch.parent / "original"
        git.run(["worktree", "move", str(tree), str(moved)], ws.repo_root)
        git.run(["worktree", "add", "--detach", str(tree), target.head_sha], ws.repo_root)

    pr_review.sweep_leftovers(db)

    assert Path(ws.path).is_dir() == replacement
    assert (db.get_workspace(ws.id) is not None) == replacement


@pytest.mark.parametrize("pid", [
    42,
    pytest.param(43, marks=pytest.mark.variant("a reused pane ID does not identify the original shell")),
])
def test_sweep_review_with_recorded_shell(checkout, monkeypatch, tmp_path, pid):
    db, original, target, _, _, _ = checkout
    lock = pr_review._range_lock(original.repo_root, target.base_sha, target.head_sha)
    lock.parent.mkdir(parents=True, exist_ok=True)
    sessions = []
    reviewer = db.get_agent("reviewer")
    scratch = tmp_path / "brindle-pr-review-shell"
    scratch.mkdir()

    def launch(store, _, ws, **kwargs):
        agent = replace(reviewer, id="shell-reviewer", workspace_id=ws.id, created_at=ws.created_at)
        store.add_agent(agent)
        store.add_review(ws.id, target.head_sha, agent.id, True, "Approved")
        pane = tmux.PaneInfo("%shell", 42, ws.path, "bash", False, "", 0)
        sessions.append(tmux.SessionInfo(ws.tmux_session, False, 0, 0, None, [pane]))
        return agent

    monkeypatch.setattr(tmux, "session_infos", lambda **_: sessions)
    monkeypatch.setattr(tmux, "kill_session",
                        lambda name: sessions.clear() if sessions and sessions[0].name == name else None)
    monkeypatch.setattr(agents, "request_review", launch)
    monkeypatch.setattr(agents, "wait_for_result", lambda *_: None)
    with monkeypatch.context() as patch:
        patch.setattr(pr_review, "_cleanup", lambda *_: None)
        patch.setattr(pr_review.private_file, "make_temp_dir", lambda **_: str(scratch))
        pr_review._review(db, target, target.base_sha, lock.with_suffix(".owner"))
    ws = db.get_workspace(db.get_agent("shell-reviewer").workspace_id)
    sessions[0].panes[0] = replace(sessions[0].panes[0], pid=pid)

    pr_review.sweep_leftovers(db)

    assert Path(ws.path).is_dir() == (pid != 42)
    assert (db.get_workspace(ws.id) is not None) == (pid != 42)


@pytest.mark.parametrize("blocker", [
    None,
    pytest.param("dirty", marks=pytest.mark.variant("uncommitted changes block removal")),
    pytest.param("in-use", marks=pytest.mark.variant("a foreign process blocks removal")),
    pytest.param("unreadable", marks=pytest.mark.variant("an unknown process inventory blocks removal")),
    pytest.param("ignored", marks=pytest.mark.variant("unidentified ignored files block removal")),
    pytest.param("probe", marks=pytest.mark.variant("probe files alongside the checkout block removal")),
    pytest.param("reviewer", marks=pytest.mark.variant("the sweep cannot stop a live reviewer")),
    pytest.param("detached-reviewer", marks=pytest.mark.variant("a reviewer process outlives its pane")),
    pytest.param("no-verdict", marks=pytest.mark.variant("a private workspace name alone cannot authorize removal")),
])
def test_sweep_finished_review(checkout, monkeypatch, blocker):
    from brindle import worktree_cleanup

    db, ws, _, scratch, _, _ = checkout
    if blocker == "dirty":
        (Path(ws.path) / "notes.txt").write_text("keep")
    if blocker == "in-use":
        monkeypatch.setattr(disk, "_cwds", lambda *_: {42: ws.path})
    if blocker == "unreadable":
        monkeypatch.setattr(disk, "_cwds", lambda *_: None)
    if blocker == "ignored":
        (Path(ws.repo_root) / ".git" / "info" / "exclude").write_text("ignored.txt\n")
        (Path(ws.path) / "ignored.txt").write_text("keep")
    if blocker == "probe":
        probes = scratch / "probes"
        probes.mkdir()
        (probes / "probe.py").write_text("keep")
    if blocker == "reviewer":
        monkeypatch.setattr(pr_review, "_alive", lambda _: True)
    if blocker == "detached-reviewer":
        process = procs.Proc(42, 1, "brindle mcp", argv=("brindle", "mcp"),
                             env={"BRINDLE_AGENT_ID": "reviewer", "BRINDLE_HOME": os.environ["BRINDLE_HOME"]})
        monkeypatch.setattr(procs, "table", lambda: {42: process})
    if blocker == "no-verdict":
        db.conn.execute("DELETE FROM reviews WHERE workspace_id=?", (ws.id,))

    worktree_cleanup.sweep(db, ws.created_at + 3600)

    assert (db.get_workspace(ws.id) is not None) == bool(blocker)
    assert scratch.exists() == bool(blocker)


def test_sweep_counts_removals_and_resumes_after_budget(checkout, monkeypatch):
    db, ws, target, scratch, _, _ = checkout
    reviewer = db.get_agent("reviewer")
    for number in range(1, 5):
        name = f"pr-review-{number:032x}"
        tree = scratch.parent / f"brindle-{name}" / "tree"
        tree.mkdir(parents=True)
        candidate = replace(ws, id=f"proj/{name}", name=name, path=str(tree))
        db.add_workspace(candidate)
        reviewer_id = f"reviewer-{number}"
        db.add_agent(replace(reviewer, id=reviewer_id, workspace_id=candidate.id))
        db.add_review(candidate.id, target.head_sha, reviewer_id, True, "Approved")
        pr_review._save_owner(candidate.id, [
            candidate.id, candidate.path, candidate.created_at, pr_review._identity(db.get_agent(reviewer_id)),
            None, {"folders": [pr_review._folder_identity(p.stat()) for p in (tree.parent, tree)]},
        ])

    now = 0.0
    attempted = []

    def cleanup(store, candidate, _target, _scratch, agent, *_args, on_leftover_removed):
        nonlocal now
        number = int(agent.id.rsplit("-", 1)[1])
        attempted.append(number)
        if number == 1:
            now += 60
        if number <= 2:
            raise RuntimeError("Checkout kept")
        store.delete_workspace(candidate.id)
        on_leftover_removed()
        if number == 3:
            raise RuntimeError("Scratch cleanup failed after removing the checkout")

    monkeypatch.setattr(pr_review, "_cleanup", cleanup)
    monkeypatch.setattr(pr_review, "_LEFTOVERS_PER_SWEEP", 1)

    assert pr_review.sweep_leftovers(db, clock=lambda: now) == []
    assert attempted == [1]
    assert pr_review.sweep_leftovers(db, clock=lambda: now) == []
    assert attempted == [1, 2, 3]
    assert len(pr_review.sweep_leftovers(db, clock=lambda: now)) == 1
    assert attempted == [1, 2, 3, 4]
