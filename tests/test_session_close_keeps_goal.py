"""A session's goal outlives the session's rows: closing a paused supervisor
and then losing its rows used to erase its goal, milestones and results
permanently (2026-11-18, a 40-milestone goal). Cleanup now archives them,
and a session started again on the branch takes them back."""

import contextlib
import json
import threading
import time
from pathlib import Path

import pytest

from brindle import agents, autopilot as pilot, config, disk, git, pipeline, pool, sessions, workspaces, worktree_cleanup
from brindle.db import DB, Agent, GoalArchiveError, Workspace
from brindle.service import sessions as service

BRANCH = "brindle/session-18"
MILESTONES = [("Archive the goal", "true", None), ("Restore it on reopen", "false", "on the same branch")]
EDITED = "on the same branch, as edited by hand"


def _supervisor(db, ws, root_id: str) -> None:
    db.add_agent(Agent(root_id, ws.id, agents.SUPERVISOR, "claude", None, "interactive", "idle", "",
                       None, time.time()))
    pilot.enable(db, root_id, ws)


def _session_with_goal(db, repo, *, on_main: bool = False, commit: bool = True):
    if on_main:
        ws = workspaces.adopt_root(db, str(repo))
    else:
        ws = workspaces.create(db, str(repo), BRANCH, apply_prefix=False).workspace
        if commit:
            (Path(ws.path) / "session-work.txt").write_text("unmerged session work\n")
            git.run(["add", "session-work.txt"], ws.path)
            git.run(["commit", "-qm", "session work"], ws.path)
    (Path(ws.path) / ".brindle").mkdir(exist_ok=True)   # the checkout's own config: its goal file sits in it
    _supervisor(db, ws, "c497329d")
    pilot.set_goal(db, "c497329d", "Keep goals when sessions close", MILESTONES, "the detail")
    first = db.milestones("c497329d")[0]
    db.record_check(first.id, True, "ok (exit 0)", "abc123")
    path = pilot.session_goals_path(db, "c497329d")
    assert path.is_relative_to(ws.path)
    # The person edits the file; the session takes that up on its next resume.
    path.write_text(path.read_text().replace("on the same branch", EDITED))
    return ws


@pytest.mark.slow("real git reflog and cleanup work per row; over 10s under heavy load on main too")
@pytest.mark.parametrize("case", [
    pytest.param("retention", marks=pytest.mark.variant("retention must leave a closed worktree for the hourly sweep")),
    pytest.param("sweep", marks=pytest.mark.variant("the hourly sweep is the close path that lost session 18's goal")),
    pytest.param("kill", marks=pytest.mark.variant("killing a supervisor is a separate close path that must archive too")),
    pytest.param("sweep-no-commits", marks=pytest.mark.variant("a branch with no commits of its own must still be told apart on reopen")),
    pytest.param("sweep-claimed", marks=pytest.mark.variant("rebinding a pooled worktree can advance the branch before the session commits")),
    pytest.param("reflog-expired", marks=pytest.mark.variant("keep a merged branch and restore its goal when the reflog is gone")),
    pytest.param("main", marks=pytest.mark.variant("the hourly pass clears a closed chat in the person's checkout without changing their work")),
    "config-locked",
])
def test_a_closed_sessions_goal_comes_back_when_its_branch_is_reopened(db, repo, monkeypatch, case):
    """Close a paused supervisor with milestones, then sweep, expire or kill it.
    Started again on the same branch (one with no commits of its own, one
    whose reflog has since expired, the default branch in the person's own
    checkout), the session has its goal back: the same milestones, checks
    and results, and its goal file with the person's edit, though that file
    was in the removed worktree. Cleanup that can't mark the branch (its git
    config locked) keeps the session for a later one."""
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    monkeypatch.setattr(pool, "fill_in_background", lambda *_: None)
    if case == "sweep-claimed":
        entry = pool.fill_one(db, str(repo))
        assert entry is not None
        git.run(["commit", "-q", "--allow-empty", "-m", "Advance the base"], repo)
    ws = _session_with_goal(db, repo, on_main=case == "main", commit=case not in ("sweep-no-commits", "sweep-claimed"))
    if case == "sweep-claimed":
        assert ws.path == entry.path and git.head(ws.path) == git.head(str(repo)) != entry.base_sha
    agents.pause(db, "c497329d", stop_procs=False, stop_local_models=False)
    service.close_session(db, "c497329d")
    if case == "reflog-expired":
        git.run(["merge", "-q", "--no-edit", BRANCH], repo)
        git.run(["reflog", "expire", "--expire=all", f"refs/heads/{BRANCH}"], repo)
    now = time.time()
    sweep_time = now + 2 * disk.FRESH
    if case == "config-locked":
        lock = Path(repo) / ".git" / "config.lock"
        lock.write_text("")
        worktree_cleanup.sweep_workspaces(db, sweep_time)
        assert Path(ws.path).is_dir() and db.get_workspace(ws.id) and db.get_autopilot("c497329d").goal
        with pytest.raises(workspaces.WorkspaceError) as refused:   # any other removal refuses too
            workspaces.remove(db, ws, force=True, delete_branch=False, stop=())
        assert isinstance(refused.value.__cause__, GoalArchiveError)
        assert Path(ws.path).is_dir() and db.get_workspace(ws.id) and db.get_autopilot("c497329d").goal
        lock.unlink()
    if case == "kill":
        agents.kill(db, "c497329d")
    elif case == "main":
        config.set_user("paused_session_retention", "forever")
        (repo / "app.py").write_text("print('uncommitted work')\n")
        goal_file = pilot.session_goals_path(db, "c497329d")
        goal_text = goal_file.read_text()
        tip = git.head(str(repo))
        worktree_cleanup.sweep(db, now + disk.FRESH)
        assert db.get_workspace(ws.id) is not None and git.head(str(repo)) == tip
        assert (repo / "app.py").read_text() == "print('uncommitted work')\n"
        assert goal_file.read_text() == goal_text
    else:
        if case == "retention":
            assert sessions.enforce(db, ws.repo_root, now=now + 8 * disk.DAY) == 0
            assert db.get_agent("c497329d") is not None and Path(ws.path).is_dir()
        worktree_cleanup.sweep_workspaces(db, sweep_time)
        assert db.get_workspace(ws.id) is None and not Path(ws.path).exists()
    assert db.get_agent("c497329d") is None and git.branch_exists(str(repo), ws.branch)

    reopened = workspaces.checkout_for(db, str(repo), branch=ws.branch)
    _supervisor(db, reopened, "7760dd04")

    ap = db.get_autopilot("7760dd04")
    assert ap.goal == "Keep goals when sessions close" and ap.detail == "the detail"
    ms = db.milestones("7760dd04")
    assert [(m.title, m.check_cmd, m.detail) for m in ms] == [MILESTONES[0], (*MILESTONES[1][:2], EDITED)]
    assert [(m.status, m.output, m.checked_sha) for m in ms] == [("passed", "ok (exit 0)", "abc123"),
                                                                ("pending", None, None)]
    assert pilot.parse_goals(pilot.session_goals_path(db, "7760dd04").read_text()) == pilot._db_plan(db, "7760dd04")
    # Taken back once: a second session on the branch starts without it.
    _supervisor(db, reopened, "second00")
    assert db.get_autopilot("second00").goal is None


@pytest.mark.variant("a reused branch name must not inherit an old session's goal")
def test_a_new_branch_that_only_reuses_the_name_starts_without_the_goal(db, repo, monkeypatch):
    """A session branch merged and deleted frees its name; a new session cut
    from the default branch under that name is not the old one reopened,
    even once nothing in its reflog says it was made since."""
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    ws = _session_with_goal(db, repo)
    git.run(["merge", "-q", "--no-edit", BRANCH], repo)
    agents.kill(db, "c497329d")
    workspaces.remove(db, ws, force=True, delete_branch=True)
    assert not git.branch_exists(str(repo), BRANCH)

    fresh = workspaces.checkout_for(db, str(repo), branch=BRANCH)
    git.run(["reset", "-q", "--hard", "main"], fresh.path)
    git.run(["reflog", "expire", "--expire=all", f"refs/heads/{BRANCH}"], repo)
    _supervisor(db, fresh, "7760dd04")

    assert db.get_autopilot("7760dd04").goal is None and not db.milestones("7760dd04")


@pytest.mark.variant("two concurrent deletes of one branch's sessions must share one mark")
def test_two_sessions_of_a_branch_deleted_at_once_get_its_one_mark(db, repo, monkeypatch):
    """Two sessions of one branch deleted at the same time: the second's
    archive happens while the first is between reading that the branch has
    no mark and writing one. Both archives end up with the mark the branch
    keeps, so either can be taken back."""
    ws = workspaces.create(db, str(repo), BRANCH, apply_prefix=False).workspace
    for root in ("c497329d", "other000"):
        _supervisor(db, ws, root)
        pilot.set_goal(db, root, f"goal of {root}", MILESTONES)
    real_run, real_lock = git.run, pipeline._reentrant_lock
    other_started = threading.Event()
    first_read: list[bool] = []

    def delete_other() -> None:
        try:
            DB(db.path).delete_agent("other000")
        finally:
            other_started.set()

    other = threading.Thread(target=delete_other)

    def run(args, *a, **kw):
        out = real_run(args, *a, **kw)
        if args[:2] == ["config", "--get"] and threading.current_thread() is not other and not first_read:
            first_read.append(True)   # the first archive has read "no mark yet": the second starts now
            other.start()
            other_started.wait()
        return out

    @contextlib.contextmanager
    def lock(name, *a, **kw):
        if threading.current_thread() is other:
            other_started.set()   # it waits for the lock from here
        with real_lock(name, *a, **kw):
            yield

    monkeypatch.setattr(git, "run", run)
    monkeypatch.setattr(pipeline, "_reentrant_lock", lock)
    db.delete_agent("c497329d")
    other.join()

    mark = pilot._branch_mark(str(repo), BRANCH)
    marks = dict(db.conn.execute("SELECT root_id, branch_mark FROM goal_archives").fetchall())
    assert mark and marks == {"c497329d": mark, "other000": mark}


def test_archived_goals_are_never_evicted_by_later_ones(monkeypatch):
    """However many sessions of a repo are deleted after it, the first one's
    archived goal stays whole and can be taken back."""
    monkeypatch.setattr(pilot, "archive_extras", lambda db, root: {
        "repo_root": "/r", "branch": f"b-{root}", "goals_text": f"# goal of {root}\n"})
    db = DB(":memory:")
    db.add_workspace(Workspace("ws", "/r", "proj", "main", "main", None, "/r", None, "", 0))
    for n in range(205):
        root = f"s{n}"
        db.add_agent(Agent(root, "ws", agents.SUPERVISOR, "claude", None, "interactive", "paused", "",
                           None, time.time()))
        db.add_autopilot(root)
        db.update_autopilot(root, goal=f"goal {n}")
        db.set_milestones(root, MILESTONES)
        db.record_check(db.milestones(root)[0].id, True, "ok (exit 0)", "abc123")
        db.delete_agent(root)

    first = db.goal_archive_for("/r", "b-s0")
    assert first is not None and first.goals_text == "# goal of s0\n"
    assert [m["status"] for m in json.loads(first.goal)["milestones"]] == ["passed", "pending"]
    db.add_agent(Agent("new", "ws", agents.SUPERVISOR, "claude", None, "interactive", "idle", "", None, time.time()))
    db.add_autopilot("new")
    assert db.restore_goal_archive("s0", "new") and db.get_autopilot("new").goal == "goal 0"


@pytest.mark.parametrize("how, private", [
    pytest.param("switched", True, marks=pytest.mark.variant("The person had made the deleted session private")),
    pytest.param("unrecorded", True, marks=pytest.mark.variant("An archive from before it recorded privacy")),
    pytest.param("older", True, marks=pytest.mark.variant("Chat came on after the session was deleted")),
    pytest.param("public", False, marks=pytest.mark.variant("An ordinary session's goal leaves the new one public")),
])
def test_a_deleted_private_sessions_goal_stays_private_when_taken_back(db, repo, monkeypatch, how, private):
    from brindle import chat_cache
    from brindle.pro import session_log

    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": []})
    chat_cache.set_person(db, "org_1", "on_since", 1.0)
    ws = _session_with_goal(db, repo, on_main=True)
    if how in ("switched", "unrecorded"):
        session_log.set_private(db, "c497329d", True)
    agents.kill(db, "c497329d")
    if how == "unrecorded":
        db.conn.execute("UPDATE goal_archives SET goal=json_remove(goal, '$.private')")
    if how == "older":
        chat_cache.set_person(db, "org_1", "on_since", time.time() + 1)    # a coarse clock may not have moved
    _supervisor(db, ws, "reopened")
    assert db.get_autopilot("reopened").goal == "Keep goals when sessions close"
    assert session_log.private_here(db, "reopened") is private
