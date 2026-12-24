"""Hourly cleanup saves worktree changes before removal and archives merged
local branches from closed sessions. It preserves the person's own checkouts."""

import dataclasses
import json
import logging
import os
import sys
import time
from pathlib import Path

import pytest

from brindle import (
    agents, autopilot, claude_scratch, config, cull, disk, git, history, pipeline, services, tmux, workspaces,
    worktree_cleanup,
)
from brindle.db import Agent

LATER = 2 * disk.FRESH   # past the quiet time a finished worktree is left alone for


def _patches() -> list[Path]:
    return sorted((config.brindle_home() / worktree_cleanup.PATCHES_DIR).rglob("*.patch"))


def _agent(db, ws_id: str, **fields) -> None:
    db.add_agent(Agent(fields.pop("id", "w1"), ws_id, "developer", "claude", None, fields.pop("mode", "assign"),
                       fields.pop("status", "done"), "%1", fields.pop("result", "finished"),
                       time.time(), **fields))


@pytest.mark.parametrize("holder", [None, "process", "process-during-save",
                                    pytest.param("edit-during-save", marks=pytest.mark.variant(
                                        "an edit after saving the patch must prevent teardown and worktree deletion")),
                                    "teardown-deletes"])
def test_kept_merged_workspace_goes_once_nothing_is_in_it(db, repo, tmp_path, process_scan, monkeypatch,
                                                          holder):
    """A worker's workspace kept at merge (its branch merged, uncommitted
    changes left) is removed by a later sweep with its changes saved as a
    patch and its branch kept; a process whose folder is in it keeps it,
    and so does one that starts there, or an edit made, while its changes
    are being saved (after the earlier checks passed): then neither its
    teardown nor its services are run. A teardown that deletes saved
    changes keeps the worktree, and the patch, the only copy left."""
    ws = workspaces.create(db, str(repo), "kept-at-merge").workspace
    marker = tmp_path / "torn-down"
    # A teardown runs in the platform's shell (spawn.shell_line): cmd.exe on Windows.
    if sys.platform == "win32":
        teardown = "del notes.txt" if holder == "teardown-deletes" else f'type nul > "{marker}"'
    else:
        teardown = "rm notes.txt" if holder == "teardown-deletes" else f"touch {marker}"
    configured = workspaces.config_for
    monkeypatch.setattr(workspaces, "config_for",
                        lambda *a: dataclasses.replace(configured(*a), teardown=[teardown]))
    downed = []
    monkeypatch.setattr(services, "down", lambda w, cfg: downed.append(w.id))
    path = Path(ws.path)
    (path / "feature.py").write_text("done = True\n")
    git.run(["add", "feature.py"], path)
    git.run(["commit", "-qm", "feature"], path)
    git.run(["merge", "-q", "--no-edit", ws.branch], repo)
    (path / "app.py").write_text("print('edited after the merge')\n")
    (path / "notes.txt").write_text("left behind\n")
    _agent(db, ws.id)
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    if holder == "process":   # a dev server started by hand, still running there
        process_scan[4242] = os.path.realpath(path / "web")
    elif holder in ("process-during-save", "edit-during-save"):
        save = worktree_cleanup.save_patch

        def busy_meanwhile(*args, **kwargs):
            saved = save(*args, **kwargs)
            if holder == "process-during-save":
                process_scan[4242] = os.path.realpath(path)
            else:
                (path / "notes.txt").write_text("written after the patch was saved\n")
            return saved
        monkeypatch.setattr(worktree_cleanup, "save_patch", busy_meanwhile)

    now = time.time()
    if holder is None:
        worktree_cleanup.sweep(db, now)
        assert path.is_dir() and db.get_agent("w1") is not None and not _patches()
    worktree_cleanup.sweep(db, now + LATER)

    if holder == "teardown-deletes":
        assert path.is_dir() and not (path / "notes.txt").exists()
        [patch] = _patches()
        assert "left behind" in patch.read_text()
        return
    if holder:
        assert path.is_dir() and (path / "notes.txt").is_file() and db.get_workspace(ws.id) is not None
        assert not marker.exists() and not downed
        if holder != "edit-during-save":   # (that one's patch has what the edit replaced)
            assert not _patches()
        return
    assert not path.exists() and db.get_workspace(ws.id) is None
    assert git.branch_exists(str(repo), ws.branch) and marker.exists() and downed == [ws.id]
    [patch] = _patches()
    git.run(["apply", "--check", "--binary", str(patch)], repo)   # applies to the merged commit
    assert "left behind" in patch.read_text() and "edited after the merge" in patch.read_text()


@pytest.mark.variant("cleanup must never remove an adopted personal checkout even when merged and idle")
def test_the_persons_own_checkout_is_never_touched(db, repo, tmp_path, monkeypatch):
    """A worktree the person made outside brindle's folders stays, however
    finished and idle it looks: merged, uncommitted changes, nothing in it,
    its workspace row's agents all closed."""
    mine = tmp_path / "my-checkout"
    git.run(["worktree", "add", "-q", "-b", "mine", str(mine), "main"], repo)
    (mine / "scratch.txt").write_text("my own notes\n")
    ws = workspaces.adopt_root(db, str(mine))
    _agent(db, ws.id, dismissed_at=time.time())
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)

    worktree_cleanup.sweep(db, time.time() + 30 * disk.DAY)

    assert (mine / "scratch.txt").read_text() == "my own notes\n"
    assert git.worktree_for_branch(str(repo), "mine") == str(mine) and not _patches()


@pytest.mark.parametrize("status, retention", [
    pytest.param("paused", "forever", marks=pytest.mark.variant("The merged-worktree sweep must preserve a chat left paused")),
    pytest.param("failed", "forever", marks=pytest.mark.variant("The merged-worktree sweep must also preserve a failed chat")),
    pytest.param("paused", "7", marks=pytest.mark.variant("The hourly sweep drops expired chats without a new session")),
])
def test_retention_of_paused_sessions_during_the_hourly_sweep(db, repo, process_scan, monkeypatch, status, retention):
    ws = workspaces.create(db, str(repo), "paused-session").workspace
    now = time.time()
    _agent(db, ws.id, id="boss", mode="interactive", status=status, result=None)
    _agent(db, ws.id, id="old", mode="interactive", status=status, result=None, status_since=now - 8 * disk.DAY)
    config.set_user("paused_session_retention", retention)
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)

    assert disk.sweep_merged(db, now + LATER) == []
    worktree_cleanup.sweep(db, now + LATER)

    assert db.get_agent("boss") is not None and Path(ws.path).is_dir()
    assert (db.get_agent("old") is not None) == (retention == "forever")


@pytest.mark.parametrize("state", [
    pytest.param("closed", marks=pytest.mark.variant("A closed session must go even when paused ones are kept forever")),
    pytest.param("closed-unmerged", marks=pytest.mark.variant(
        "A just-closed unmerged checkout is removed with its changes saved and its branch kept")),
    pytest.param("closed-merged", marks=pytest.mark.variant(
        "A just-closed merged checkout and branch are removed in the same pass")),
    pytest.param("worker-merged", marks=pytest.mark.variant(
        "A closed session's branch can contain only work fast-forwarded from a worker")),
    pytest.param("branch-moved", marks=pytest.mark.variant(
        "A commit made after checkout removal must survive the attempted branch deletion")),
    pytest.param("shared", marks=pytest.mark.variant("A closed chat's rows go while another paused chat keeps their dirty worktree")),
    pytest.param("paused", marks=pytest.mark.variant("A chat the person left paused stays under the same setting")),
    pytest.param("reopened", marks=pytest.mark.variant("Reopening while the patch is saved cancels removal")),
])
def test_closing_a_session_lets_the_hourly_sweep_clear_it(db, repo, process_scan, monkeypatch, state):
    ws = workspaces.create(db, str(repo), "session").workspace
    path = Path(ws.path)
    commit_path = path
    if state == "worker-merged":
        worker = workspaces.create(db, str(repo), "worker", base=ws.branch).workspace
        commit_path = Path(worker.path)
    (commit_path / "changes.txt").write_text("unmerged work\n")
    git.run(["add", "changes.txt"], commit_path)
    git.run(["commit", "-qm", "Unmerged change"], commit_path)
    if state == "worker-merged":
        git.run(["merge", "-q", "--ff-only", worker.branch], path)
    tip = git.out(["rev-parse", "HEAD"], path)
    merged = state in ("closed", "closed-merged", "worker-merged", "branch-moved")
    if merged:
        git.run(["merge", "-q", "--no-edit", ws.branch], repo)
    else:
        (path / "changes.txt").write_text("uncommitted work\n")
    if state == "closed-merged":
        remote_ref = f"refs/remotes/origin/{ws.branch}"
        git.run(["update-ref", remote_ref, tip], repo)
    now = time.time()
    _agent(db, ws.id, id="chat", mode="interactive", status="paused", result=None)
    if state != "paused":
        db.update_agent("chat", dismissed_at=now)
    if state == "shared":
        _agent(db, ws.id, id="other", mode="interactive", status="paused", result=None)
        db.add_autopilot("chat")
        db.update_autopilot("chat", goal="Finish the session's work")
        autopilot.write_goals_file(db, "chat")
        goal_file = autopilot.session_goals_path(db, "chat")
        assert goal_file.is_file()
    config.set_user("paused_session_retention", "forever")
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    if state == "reopened":
        save_patch = worktree_cleanup.save_patch

        def reopen_during_save(*args, **kwargs):
            saved = save_patch(*args, **kwargs)
            db.update_agent("chat", dismissed_at=None)
            return saved

        monkeypatch.setattr(worktree_cleanup, "save_patch", reopen_during_save)
    elif state == "branch-moved":
        remove = workspaces.remove
        tree = git.out(["rev-parse", "HEAD^{tree}"], path)
        new_tip = git.out(["commit-tree", tree, "-p", tip, "-m", "New commit"], repo)

        def move_branch_after_remove(*args, **kwargs):
            removed = remove(*args, **kwargs)
            git.run(["update-ref", f"refs/heads/{ws.branch}", new_tip, tip], repo)
            return removed

        monkeypatch.setattr(workspaces, "remove", move_branch_after_remove)

    if state == "closed":
        # A clean merged checkout is also eligible for the earlier disk and
        # cull passes. Both must leave the closed chat to the guarded sweep.
        with pipeline._file_lock("resume-chat", wait=False):
            cull.prune_retired(db, now + LATER, cautious=True)
            disk.sweep_merged(db, now + LATER, defer_closed=True)
            worktree_cleanup.sweep(db, now + LATER)
        assert db.get_agent("chat") is not None and path.is_dir()

        (path / "changes.txt").write_text("uncommitted work\n")
        child = workspaces.create(db, str(repo), "worker-branch").workspace
        db.add_agent(Agent("worker", child.id, "developer", "claude", "chat", "assign",
                           "paused", "", None, now))
        worker_note = Path(child.path) / "notes.txt"
        worker_note.write_text("unsaved worker changes\n")
        process_scan[4242] = os.path.realpath(child.path)
        worktree_cleanup.sweep(db, now + LATER)
        assert db.get_agent("chat") is not None
        assert (path / "changes.txt").read_text() == "uncommitted work\n"
        assert worker_note.read_text() == "unsaved worker changes\n" and not _patches()
        del process_scan[4242]

    worktree_cleanup.sweep(db, now + LATER if state == "closed" else now)

    if merged or state == "closed-unmerged":
        assert not path.exists() and db.get_agent("chat") is None and db.get_workspace(ws.id) is None
    if merged and state != "branch-moved":
        assert not git.branch_exists(str(repo), ws.branch)
        assert git.out(["rev-parse", f"{disk.ARCHIVE_REF}{ws.branch}"], repo) == tip
        if state == "closed-merged":
            assert git.out(["rev-parse", remote_ref], repo) == tip
    else:
        assert git.out(["rev-parse", ws.branch], repo) == (new_tip if state == "branch-moved" else tip)

    if state == "closed":
        assert db.get_agent("worker") is None and not Path(child.path).exists()
        assert git.out(["rev-parse", child.branch], repo) == tip
        patches = [patch.read_text() for patch in _patches()]
        assert len(patches) == 2
        assert any("+uncommitted work" in patch for patch in patches)
        assert any("+unsaved worker changes" in patch for patch in patches)
    elif state == "closed-unmerged":
        [patch] = _patches()
        assert "+uncommitted work" in patch.read_text()
    elif merged:
        assert not _patches()
        if state == "branch-moved":
            assert not git.ok(["show-ref", "--verify", f"{disk.ARCHIVE_REF}{ws.branch}"], repo)
    elif state == "shared":
        assert db.get_agent("chat") is None and db.get_agent("other") is not None
        archive = db.goal_archive_for(ws.repo_root, ws.branch)
        assert json.loads(archive.goal)["goal"] == "Finish the session's work"
        assert not goal_file.exists()
        assert (path / "changes.txt").read_text() == "uncommitted work\n"
        assert not _patches()
    else:
        assert path.is_dir() and db.get_agent("chat").dismissed_at is None
        assert not _patches()


@pytest.mark.parametrize("pane_opens", [
    pytest.param("before-close", marks=pytest.mark.variant(
        "Closing only the supervisor leaves the worker running and must defer expiry")),
    pytest.param("during-archive", marks=pytest.mark.variant(
        "A worker's pane may open after the first eligibility check while the goal is being archived")),
])
def test_hourly_cleanup_waits_for_a_closed_checkout_chats_worker(db, repo, monkeypatch, pane_opens):
    root = workspaces.adopt_root(db, str(repo))
    worker = workspaces.create(db, str(repo), "working").workspace
    _agent(db, root.id, id="chat", mode="interactive", status="paused", result=None)
    db.add_autopilot("chat")
    db.update_autopilot("chat", goal="Finish the worker's task")
    _agent(db, worker.id, id="worker", status="processing", result=None)
    db.update_agent("worker", parent_id="chat", tmux_window="")
    panes = tmux.PaneSnapshot(tmux.current_server())
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    killed = []
    monkeypatch.setattr(tmux, "kill_window", killed.append)
    archive_goals = db.archive_goals

    def open_worker_pane():
        db.update_agent("worker", tmux_window="%2")
        panes["%2"] = True
        panes.tags["%2"] = {agents.AGENT_TAG: "worker"}

    def archive_and_open_pane(**kwargs):
        archive_goals(**kwargs)
        open_worker_pane()

    if pane_opens == "before-close":
        open_worker_pane()
    else:
        monkeypatch.setattr(db, "archive_goals", archive_and_open_pane)
    agents.close(db, "chat")
    now = time.time()

    worktree_cleanup.sweep(db, now + disk.FRESH)

    assert not killed
    assert db.get_agent("chat") is not None and db.get_agent("worker") is not None
    assert Path(worker.path).is_dir()
    if pane_opens == "before-close":
        assert db.conn.execute("SELECT 1 FROM goal_archives WHERE root_id = 'chat'").fetchone() is None

    panes.clear()
    panes.tags.clear()
    monkeypatch.setattr(db, "archive_goals", archive_goals)
    db.set_status("worker", "paused")
    worktree_cleanup.sweep(db, now + LATER)

    assert db.get_agent("chat") is None and db.get_agent("worker") is None
    assert not killed


@pytest.mark.variant("An unreported processless subagent cannot run independently or keep its closed chat")
def test_hourly_cleanup_clears_a_closed_checkout_chat_with_a_processless_subagent(db, repo):
    root = workspaces.adopt_root(db, str(repo))
    _agent(db, root.id, id="chat", mode="interactive", status="paused", result=None)
    db.add_agent(Agent("worker", root.id, "subagent", "subagent", "chat", "assign",
                       "processing", "", None, time.time()))
    agents.close(db, "chat")

    worktree_cleanup.sweep(db, time.time() + disk.FRESH)

    assert db.get_agent("chat") is None and db.get_agent("worker") is None


@pytest.mark.parametrize("sweep", [
    disk.sweep_merged,
    pytest.param(cull.prune_retired, marks=pytest.mark.variant("Retired workspace teardown can also reopen a chat")),
], ids=["merged", "retired"])
def test_merged_cleanup_keeps_a_chat_reopened_during_teardown(db, repo, process_scan, monkeypatch, sweep):
    ws = workspaces.create(db, str(repo), "finished-session").workspace
    _agent(db, ws.id, id="chat", mode="interactive", status="failed", result=None)
    now = time.time()
    db.update_agent("chat", dismissed_at=now)
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    monkeypatch.setattr(services, "down", lambda *_: db.update_agent("chat", dismissed_at=None))

    sweep(db, now + LATER)

    assert Path(ws.path).is_dir() and db.get_agent("chat").dismissed_at is None
    assert git.branch_exists(str(repo), ws.branch)


@pytest.mark.parametrize("change", [
    pytest.param("joined", marks=pytest.mark.variant("A chat that joins the worktree during teardown must keep its row")),
    pytest.param("joined-shared-path", marks=pytest.mark.variant(
        "A worktree shared with a stale row still needs the guard before deleting its workspace row")),
    pytest.param("reopened", marks=pytest.mark.variant("A reopened chat must keep its checkout and records")),
    pytest.param("resumed", marks=pytest.mark.variant("A member may start running again during teardown")),
])
def test_session_expiry_rechecks_worktree_members_during_teardown(db, repo, process_scan, monkeypatch, change):
    ws = workspaces.create(db, str(repo), "shared-session").workspace
    now = time.time()
    _agent(db, ws.id, id="old", mode="interactive", status="paused", result=None,
           status_since=now - 8 * disk.DAY)
    db.update_agent("old", dismissed_at=now)
    monkeypatch.setattr(agents, "is_alive", lambda a, *args, **kw: a.status == "idle")
    joined = change in ("joined", "joined-shared-path")

    def change_membership(*_):
        if joined:
            _agent(db, ws.id, id="new", mode="interactive", status="paused", result=None)
        elif change == "reopened":
            db.update_agent("old", dismissed_at=None, status_since=now)
        else:
            db.set_status("old", "idle")

    if change == "joined-shared-path":
        db.add_workspace(dataclasses.replace(ws, id="proj/stale", name="stale", tmux_session="stale"))
        monkeypatch.setattr(workspaces, "_rescue_sidebar", change_membership)
    else:
        monkeypatch.setattr(services, "down", change_membership)

    worktree_cleanup.sweep(db, now)

    if joined:
        assert db.get_agent("old") is None
        assert db.get_agent("new") is not None
    else:
        assert db.get_agent("old") is not None
    assert db.get_workspace(ws.id) is not None and Path(ws.path).is_dir()


@pytest.mark.parametrize("layout", ["long", pytest.param("short", marks=pytest.mark.variant(
    "the short layout names a session by a number, which was compared with its id: never swept"))])
def test_scratchpad_worktree_goes_only_after_its_session_ends(db, repo, tmp_path, monkeypatch, layout):
    """A worktree an agent made by hand in its session's scratchpad stays
    while that session runs, and goes (changes saved) once it has ended.
    The short layout names the session by a number made from its id."""
    base = tmp_path / "cc-tmp"
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(base))
    where = {"long": ("-Users-someone-proj", "sess-123"),
             "short": (claude_scratch.SHORT, claude_scratch.session_folder("sess-123"))}[layout]
    pad = base / claude_scratch.folder_name() / where[0] / where[1] / "scratchpad"
    pad.mkdir(parents=True)
    probe = pad / "probe"
    git.run(["worktree", "add", "-q", "--detach", str(probe), "HEAD"], repo)
    (probe / "trial.txt").write_text("an experiment\n")
    ws = workspaces.adopt_root(db, str(repo))
    _agent(db, ws.id, mode="interactive", status="processing", result=None, session_ref="sess-123")
    running = [True]
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: running[0])

    worktree_cleanup.sweep(db)
    assert (probe / "trial.txt").is_file() and not _patches()

    running[0] = False
    db.update_agent("w1", status="paused")
    worktree_cleanup.sweep(db)
    assert (probe / "trial.txt").is_file() and not _patches()

    db.update_agent("w1", status="done", result="finished")
    worktree_cleanup.sweep(db)

    assert not probe.exists()
    [patch] = _patches()
    assert "an experiment" in patch.read_text()


@pytest.mark.parametrize("record", ["none", "archived", pytest.param("archived-short", marks=pytest.mark.variant(
    "an archived session is looked up by its short-layout number, which no archived line holds as text"))])
def test_scratchpad_worktree_of_a_session_without_rows(db, repo, tmp_path, monkeypatch, record):
    """A session whose agent rows are gone counts as ended only when brindle
    archived them with their removed workspace: a session it has no record
    of (here one started in a folder of a workspace that still exists)
    keeps its scratchpad worktree."""
    base = tmp_path / "cc-tmp"
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(base))
    ws = workspaces.create(db, str(repo), "still-here").workspace
    project = claude_scratch.project_names(os.path.join(ws.path, "sub"))[0]
    pad = base / claude_scratch.folder_name() / project / "sess-456" / "scratchpad"
    if record == "archived-short":
        pad = base / claude_scratch.folder_name() / claude_scratch.SHORT / claude_scratch.session_folder("sess-456") \
            / "scratchpad"
    pad.mkdir(parents=True)
    probe = pad / "probe"
    git.run(["worktree", "add", "-q", "--detach", str(probe), "HEAD"], repo)
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    if record != "none":
        gone = workspaces.adopt_root(db, str(repo))
        _agent(db, gone.id, id="w9", session_ref="sess-456")
        assert history.archive(db, gone, db.list_agents(gone.id), "workspace removed")
        db.delete_workspace(gone.id)
        assert not [a for a in db.list_agents() if a.session_ref == "sess-456"]

    worktree_cleanup.sweep(db)

    assert probe.exists() == (record == "none")


def test_sweep_skips_a_repo_root_removed_after_discovery_and_still_sweeps_the_others(
        db, repo, tmp_path, monkeypatch, caplog):
    """A repo root that is listed as known but whose folder is removed before
    the sweep reaches it is skipped quietly: nothing is logged above DEBUG
    about it, nothing is created or deleted there, and the other repo's
    finished scratchpad worktree still goes."""
    base = tmp_path / "cc-tmp"
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(base))
    pad = base / claude_scratch.folder_name() / "-Users-someone-proj" / "sess-789" / "scratchpad"
    pad.mkdir(parents=True)
    probe = pad / "probe"
    git.run(["worktree", "add", "-q", "--detach", str(probe), "HEAD"], repo)
    ws = workspaces.adopt_root(db, str(repo))
    _agent(db, ws.id, session_ref="sess-789")
    gone = tmp_path / "bench"
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    roots = sorted([str(gone), str(repo)])
    monkeypatch.setattr(disk, "_repos", lambda db, here: roots)

    with caplog.at_level(logging.DEBUG, logger="brindle"):
        worktree_cleanup.sweep(db)

    about_gone = [r for r in caplog.records if str(gone) in r.getMessage()]
    assert all(r.levelno <= logging.DEBUG for r in about_gone)
    assert not gone.exists()
    assert not probe.exists()
