"""brindle.session_sync: a session branch keeps up with origin/main. A merge
into it, a session resuming and a merged session PR bring origin/main in when
that's clean; a conflict blocks merges into it until a branch resolves it, and
a branch behind origin/main gets no PR."""

import os
import shutil
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import rewrite_git_paths, sh
from brindle import (agents, autopilot, bus, config, gates, git, identity_lock, paths, pipeline, providers,
                     session_sync, status_cache, tasks, tmux, workspaces)
from brindle.daemon import session_review
from brindle.db import DB, Agent, Workspace
from brindle.service import inbox
from brindle.service import sessions as svc
from test_merge_order import _repo_template, quiet_removal, repo, worktree  # noqa: F401 - fixture


@pytest.fixture
def told(monkeypatch):
    """What brindle said to the session's supervisor."""
    said = []
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **kw: said.append((to, body)))
    monkeypatch.setattr(agents, "_hand_over", lambda *args: None)
    monkeypatch.setattr(session_sync, "_detach", lambda args: said.append(("detached", args)))
    return said


@pytest.fixture
def sess(db, repo, tmp_path, told, monkeypatch):
    """Session ``lead`` on branch ``sess`` (cut from main) in its own checkout."""
    quiet_removal(monkeypatch)
    sh(f"git worktree add -q -b sess {tmp_path / 'sess'} main", repo)
    ws = workspaces.adopt_root(db, str(tmp_path / "sess"))
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, time.time()))
    return ws


@pytest.fixture
def other(repo, tmp_path, _repo_template):
    """Another clone, where commits land on origin/main without the session:
    the template's checkout, a clone of the same origin, pointed at this one."""
    path = tmp_path / "other"
    shutil.copytree(_repo_template / "proj", path, symlinks=True)
    rewrite_git_paths([path / ".git" / "config"], str(_repo_template), str(tmp_path))
    return path


def commit(path: Path, name: str, text: str, push: bool = False) -> str:
    (path / name).write_text(text)
    sh(f"git add {name} && git commit -qm {name}", path)
    if push:
        sh("git push -q origin HEAD:main", path)
    return sh("git rev-parse HEAD", path)


def worker(db, repo, name: str):
    return worktree(db, repo, name, base="sess", files={f"{name}.txt": name})


def contains(path, sha: str) -> bool:
    return git.ok(["merge-base", "--is-ancestor", sha, "HEAD"], path)


def test_idle_sync_quiet_session(db, repo, sess, other, told, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(session_sync.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(session_review.spawn, "room", lambda: 0)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status != "done")
    db.conn.execute("UPDATE workspaces SET base_branch = 'main' WHERE id = ?", (sess.id,))
    main = commit(other, "hot.py", "fix\n", push=True)
    feat = worker(db, repo, "feat")
    db.add_agent(Agent("worker", feat.id, "developer", "claude", "lead", "assign", "working", "%10", None, 0))
    sibling = worktree(db, repo, "another", base="main")
    owner = Workspace("owner", "/elsewhere", "owner", "root", "main", None, "/elsewhere", None, "", 0)
    db.add_workspace(owner)
    db.add_agent(Agent("other-lead", owner.id, "supervisor", "claude", None, "interactive", "processing",
                       "%11", None, 0))
    db.add_session_repo("other-lead", "attached", sibling.repo_root, sibling.branch)
    watch = session_review.ReadinessWatch()
    fetched = []
    fetch = session_sync.fetch

    def fetching(root, default):
        fetched.append(clock[0])
        return fetch(root, default)

    monkeypatch.setattr(session_sync, "fetch", fetching)
    watch.sweep(db)                         # a live worker holds the session
    assert not contains(sess.path, main)
    db.set_status("worker", "done")
    db.update_agent("worker", pipeline="ready")
    watch.sweep(db)                         # even a finished worker can have a queued merge
    assert not contains(sess.path, main)
    db.update_agent("worker", pipeline=None)
    db.set_status("lead", "processing")
    watch.sweep(db)
    assert not contains(sess.path, main)
    db.set_status("lead", "idle")
    dirty = Path(sess.path) / "unsaved.txt"
    dirty.write_text("unsaved\n")
    watch.sweep(db)
    assert not contains(sess.path, main)
    dirty.unlink()
    base_lock = pipeline.base_lock

    @contextmanager
    def busy(*args, **kwargs):
        raise BlockingIOError
        yield

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "base_lock", busy)
        watch.sweep(db)
    assert not contains(sess.path, main)
    assert pipeline.base_lock is base_lock
    watch.sweep(db)
    assert contains(sess.path, main)
    assert not told
    assert not contains(sibling.path, main)   # its owner is busy in another repo
    db.set_status("other-lead", "idle")
    watch.sweep(db)
    assert contains(sibling.path, main)       # attached checkouts have no local root agent
    assert not told
    assert len(fetched) == 1
    clock[0] += 301
    watch.sweep(db)
    assert len(fetched) == 2
    assert not told


@pytest.mark.variant("A sync matching upstream's tree must not queue deferred checks")
def test_idle_sync_checks_identical_tree(db, sess, other, told, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("identical trees need no milestone recheck")

    monkeypatch.setattr(autopilot, "recheck_after_merge", unexpected)
    main = commit(other, "hot.py", "fix\n", push=True)
    session_sync.refresh_idle_sessions(db, {})
    assert contains(sess.path, main)
    assert git.head(sess.path) != main
    assert not told
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    assert not told


def test_idle_sync_identical_tree_preserves_released_milestone_work(db, sess, other, told, monkeypatch):
    before = commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    session_sync.refresh_idle_sessions(db, {})
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [(_, original)] = told
    db.conn.execute("UPDATE session_sync_checks SET released=0 WHERE claim=?", (original[-1],))

    rechecked = []
    monkeypatch.setattr(autopilot, "recheck_after_merge", lambda db, ws, old, new: rechecked.append((old, new)))
    monkeypatch.setattr(gates, "run_checked", lambda *args, **kwargs: pytest.fail("identical trees need no repo check"))
    upstream = commit(other, "own.py", "own\n", push=True)
    session_sync.refresh_idle_sessions(db, {})
    assert contains(sess.path, upstream)
    session_sync.dispatch_released_checks(db)
    [(_, stale), (_, current)] = told
    assert session_sync.run_checks(db, *stale[-3:]) is None
    assert session_sync.run_checks(db, *current[-3:]) is None
    assert rechecked == [(before, original[-2])]
    assert session_sync._pending_check(db, sess) is None


@pytest.mark.parametrize("use", [
    pytest.param("message", marks=pytest.mark.variant("A user message releases saved checks for daemon dispatch")),
    pytest.param("pr", marks=pytest.mark.variant("The PR gate releases saved sync work after its own checks")),
])
def test_idle_sync_checks_wait_for_use(db, sess, other, told, monkeypatch, use):
    before = commit(Path(sess.path), "own.py", "own\n")
    first = commit(other, "first.py", "first\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    rechecked = []
    checked = []
    monkeypatch.setattr(autopilot, "recheck_after_merge", lambda db, ws, old, new: rechecked.append((old, new)))

    def check(db, ws, cmd, env, limit, *, against, kind, **kwargs):
        if kind == "merge_gate":
            assert not told
            return True, ""
        checked.append(against)
        return True, ""

    monkeypatch.setattr(gates, "run_checked", check)
    session_sync.refresh_idle_sessions(db, {})
    second = commit(other, "second.py", "second\n", push=True)
    session_sync.refresh_idle_sessions(db, {})
    assert contains(sess.path, first) and contains(sess.path, second)
    assert not told and not rechecked and not checked

    reopened = DB(db.path)
    if use == "pr":
        with gates.pr_checked(reopened, sess) as sha:
            assert sha == git.head(sess.path) and not told
    else:
        autopilot.user_spoke(reopened, reopened.get_agent("lead"))
        assert not told
        session_review.ReadinessWatch().sweep_safely()
    [(recipient, argv)] = told
    assert recipient == "detached"
    session_sync.run_checks(reopened, *argv[-3:])
    session_sync.on_session_use(reopened, "lead")
    session_sync.dispatch_released_checks(reopened)
    session_sync.run_checks(reopened, *argv[-3:])
    assert checked == [(before, ["first.py", "second.py"])]
    assert rechecked == [(before, git.head(sess.path))]
    [outcome] = bus.tail(reopened, kinds=("session.sync.checked",))
    assert outcome["payload"]["ok"] and outcome["payload"]["new_sha"] == git.head(sess.path)
    assert len(told) == 1


@pytest.mark.parametrize("probe_fails", [
    False,
    pytest.param(True, marks=pytest.mark.variant("a Git error after the next merge must preserve both ranges")),
])
def test_idle_sync_checks_newer_sync_replaces_running_check(db, sess, other, told, monkeypatch, probe_fails):
    before = commit(Path(sess.path), "own.py", "own\n")
    commit(other, "first.py", "first\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    session_sync.refresh_idle_sessions(db, {})
    assert not told
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [argv] = [argv for recipient, argv in told if recipient == "detached"]
    # A released engine consumes the release when it takes a claim.
    db.conn.execute("UPDATE session_sync_checks SET released=0 WHERE claim=?", (argv[-1],))
    checked = []

    def check(db, ws, cmd, env, limit, *, against, cancel, **kwargs):
        checked.append(against)
        if against[1] == ["first.py"]:
            session_sync.on_session_use(db, "lead")
            session_sync.dispatch_released_checks(db)
            assert len(told) == 1
            commit(other, "second.py", "second\n", push=True)
            with monkeypatch.context() as patch:
                run = git.run

                def run_git(args, *a, **kw):
                    if args[:3] == ["merge-base", "--is-ancestor", argv[-2]]:
                        raise git.GitError("ancestry probe failed")
                    return run(args, *a, **kw)

                if probe_fails:
                    patch.setattr(git, "run", run_git)
                session_sync.refresh_idle_sessions(db, {})
            assert cancel()
            raise gates.Abandoned(cmd)
        return True, ""

    monkeypatch.setattr(gates, "run_checked", check)
    assert session_sync.run_checks(db, *argv[-3:]) is None
    assert len(told) == 1
    session_sync.dispatch_released_checks(db)
    assert len(told) == 2
    latest = told[-1][1]
    session_sync.run_checks(db, *argv[-3:])
    session_sync.run_checks(db, *latest[-3:])
    assert checked == [(before, ["first.py"]), (before, ["first.py", "second.py"])]
    assert all(recipient == "detached" for recipient, _ in told)


@pytest.mark.parametrize("interruption", [
    pytest.param("delivery", marks=pytest.mark.variant("exit at inbox handover must leave the settled job cleared")),
    pytest.param("handoff_failed", marks=pytest.mark.variant("partial settlement also saves the repo result")),
    pytest.param("handoff_committed", marks=pytest.mark.variant("an identical-tree sync can erase an unsettled result")),
])
def test_idle_sync_checks_failure_survives_exit_before_handover(db, sess, other, told, monkeypatch, interruption):
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    monkeypatch.setattr(tmux, "list_panes", lambda **kw: {})
    commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    monkeypatch.setattr(gates, "run_checked", lambda *args, **kwargs: (False, "failure from check"))
    if interruption == "handoff_failed":
        def fail_handoff(*args):
            raise RuntimeError("milestone handoff failed")

        monkeypatch.setattr(autopilot, "recheck_after_merge", fail_handoff)
    session_sync.refresh_idle_sessions(db, {})
    assert not told
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [argv] = [argv for recipient, argv in told if recipient == "detached"]

    def exit_before_handover(*args, **kwargs):
        raise SystemExit

    with monkeypatch.context() as patch:
        if interruption == "handoff_committed":
            schedule = session_sync._schedule_milestone_rechecks

            def exit_after_handoff(*args):
                assert schedule(*args)
                raise SystemExit

            patch.setattr(session_sync, "_schedule_milestone_rechecks", exit_after_handoff)
        else:
            patch.setattr(agents, "send_message", exit_before_handover)
            patch.setattr(agents, "_hand_over", exit_before_handover)
        with pytest.raises(SystemExit):
            session_sync.run_checks(db, *argv[-3:])

    reopened = DB(db.path)
    try:
        if interruption == "handoff_committed":
            upstream = commit(other, "own.py", "own\n", push=True)
            session_sync.refresh_idle_sessions(reopened, {})
            assert contains(sess.path, upstream)
            session_sync.dispatch_released_checks(reopened)
        pending = session_sync._pending_check(reopened, sess)
        if interruption == "handoff_failed":
            assert pending["old_sha"] is None and pending["milestone_base"] is not None
        else:
            assert pending is None
        queued = reopened.conn.execute("SELECT body FROM inbox WHERE agent_id=?", ("lead",)).fetchall()
        assert sum("failure from check" in row["body"] for row in queued) == 1
        assert reopened.pending_count("lead") == 1
    finally:
        reopened.conn.close()


@pytest.mark.parametrize("unavailable", [
    pytest.param("finished", marks=pytest.mark.variant("a finished supervisor is ineligible even with a live pane")),
    pytest.param("locked", marks=pytest.mark.variant("a locked supervisor cannot receive the failure yet")),
    pytest.param("switched", marks=pytest.mark.variant("a locked supervisor hands delivery to a new account")),
    pytest.param("replaced", marks=pytest.mark.variant("the recipient changes while preparing the notice")),
    pytest.param("dead", marks=pytest.mark.variant("the supervisor's process exits before the failure is saved")),
    pytest.param("rewritten", marks=pytest.mark.variant("a saved failure is stale after its branch is rewritten")),
    pytest.param("git_error", marks=pytest.mark.variant("a failed ancestry lookup keeps the notice for another sweep")),
])
def test_idle_sync_checks_keep_failure_until_supervisor_can_receive_it(db, sess, other, told, monkeypatch, unavailable):
    before = commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    can_deliver = False
    lead_alive = True
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: agent.id != "lead" or lead_alive)
    monkeypatch.setattr(tmux, "list_panes", lambda **kw: {})

    def add_successor():
        db.add_agent(Agent("replacement", sess.id, "supervisor", "claude", None,
                           "interactive", "idle", "%10", None, time.time()))

    def fail_check(*args, **kwargs):
        nonlocal lead_alive
        if unavailable == "finished":
            db.set_status("lead", "done")
        if unavailable == "dead":
            lead_alive = False
        return False, "failure from check"

    def check_identity(agent):
        if agent.id == "lead" and (unavailable == "switched"
                                   or (unavailable in ("locked", "rewritten", "git_error") and not can_deliver)):
            raise agents.AgentError("locked session")
        if unavailable == "replaced" and db.get_agent("replacement") is None:
            add_successor()

    monkeypatch.setattr(gates, "run_checked", fail_check)
    monkeypatch.setattr(identity_lock, "ensure", check_identity)
    session_sync.refresh_idle_sessions(db, {})
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [(_, argv)] = told
    session_sync.run_checks(db, *argv[-3:])
    if unavailable != "replaced":
        with monkeypatch.context() as patch:
            patch.setattr(git, "run", lambda *a, **kw: pytest.fail("unavailable recipient should cost no Git calls"))
            session_sync.dispatch_released_checks(db)
    assert len(told) == 1
    assert session_sync._pending_check(db, sess) is None

    if unavailable == "switched":
        db.set_status("lead", "paused")
    if unavailable in ("finished", "switched", "dead"):
        add_successor()
    can_deliver = True
    if unavailable == "rewritten":
        sh(f"git reset --hard {before}", Path(sess.path))
    if unavailable == "git_error":
        def git_error(*args, **kwargs):
            raise OSError("temporary git failure")

        with monkeypatch.context() as patch:
            patch.setattr(git, "run", git_error)
            session_sync.dispatch_released_checks(db)
        assert db.pending_count("lead") == 0
    session_sync.dispatch_released_checks(db)
    queued = db.conn.execute("SELECT agent_id, body FROM inbox").fetchall()
    failures = [row for row in queued if "failure from check" in row["body"]]
    if unavailable == "rewritten":
        assert not failures
    else:
        [failure] = failures
        target = "lead" if unavailable in ("locked", "git_error") else "replacement"
        assert failure["agent_id"] == target and argv[-2] in failure["body"]
    assert not db.conn.execute("SELECT 1 FROM session_sync_check_notices").fetchone()
    session_sync.dispatch_released_checks(db)
    assert db.conn.execute("SELECT COUNT(*) FROM inbox").fetchone()[0] == len(queued)


def test_idle_sync_check_notices_share_the_sweeps_pane_snapshot(db, tmp_path, monkeypatch):
    for pane, name in enumerate(("first", "second"), start=1):
        path = str(tmp_path / name)
        db.add_workspace(Workspace(name, path, name, "root", name, "main", path, None, "", 0))
        db.add_agent(Agent(name, name, "supervisor", "claude", None, "interactive", "idle", f"%{pane}", None, 0))
        db.conn.execute("INSERT INTO session_sync_check_notices (workspace_id, branch, new_sha, body)"
                        " VALUES (?, ?, ?, ?)", (name, name, "saved", "failed"))
    snapshots = []

    def panes(*, server):
        snapshots.append(server)
        return tmux.PaneSnapshot(server)

    monkeypatch.setattr(tmux, "list_panes", panes)
    monkeypatch.setattr(tmux, "window_alive", lambda *a, **kw: pytest.fail("one probe per agent"))
    monkeypatch.setattr(git, "run", lambda *a, **kw: pytest.fail("unavailable recipient should cost no Git calls"))
    session_sync.dispatch_released_checks(db)
    assert len(snapshots) == 1
    assert db.conn.execute("SELECT COUNT(*) FROM session_sync_check_notices").fetchone()[0] == 2


@pytest.mark.variant("a temporary branch switch keeps the saved check for later instead of dropping it")
def test_idle_sync_checks_resume_after_a_temporary_branch_switch(db, sess, other, told, monkeypatch):
    commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    session_sync.refresh_idle_sessions(db, {})
    session_sync.on_session_use(db, "lead")
    sh("git checkout -qb other-branch", Path(sess.path))

    session_sync.dispatch_released_checks(db)
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [argv] = [body for recipient, body in told if recipient == "detached"]
    assert session_sync.run_checks(db, *argv[-3:]) is None
    sh(f"git checkout -q {sess.branch}", Path(sess.path))
    session_sync.dispatch_released_checks(db)
    assert len(told) == 2
    session_sync.run_checks(db, *told[-1][1][-3:])
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    assert len(told) == 2


def test_idle_sync_checks_drop_a_reset_range(db, sess, other, told, monkeypatch):
    before = commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    checked = []
    rechecked = []
    monkeypatch.setattr(gates, "run_checked", lambda *a, **kw: (checked.append(git.head(sess.path)) or True, ""))
    monkeypatch.setattr(autopilot, "recheck_after_merge", lambda db, ws, old, new: rechecked.append((old, new)))
    session_sync.refresh_idle_sessions(db, {})
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [(_, argv)] = told
    sh(f"git reset --hard {before}", Path(sess.path))

    assert session_sync.run_checks(db, *argv[-3:]) is None
    assert not checked and not rechecked
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    assert len(told) == 1


def test_idle_sync_checks_keep_a_failed_milestone_handoff(db, sess, other, told, monkeypatch):
    before = commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    checked = []
    rechecked = []

    def check(db, ws, cmd, env, limit, *, cancel, **kwargs):
        checked.append(git.head(ws.path))
        if len(checked) == 1:
            commit(Path(ws.path), "later.py", "later\n")
        assert not cancel()
        return True, ""

    def hand_off(db, ws, old, new):
        rechecked.append((old, new))
        if len(rechecked) == 1:
            raise RuntimeError("milestone handoff failed")

    monkeypatch.setattr(gates, "run_checked", check)
    monkeypatch.setattr(autopilot, "recheck_after_merge", hand_off)
    session_sync.refresh_idle_sessions(db, {})
    target = git.head(sess.path)
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [(_, argv)] = told
    session_sync.run_checks(db, *argv[-3:])
    session_sync.dispatch_released_checks(db)
    assert len(told) == 2
    session_sync.run_checks(db, *told[-1][1][-3:])
    assert rechecked == [(before, target), (before, target)]
    assert checked == [target]
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    assert len(told) == 2


@pytest.mark.variant("a claim whose helper never started has no marker at all, unlike one whose helper died")
def test_idle_sync_checks_restart_recovers_a_dispatch_that_never_started(db, sess, other, told, monkeypatch):
    commit(Path(sess.path), "own.py", "own\n")
    commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    checked = []
    monkeypatch.setattr(gates, "run_checked", lambda db, ws, cmd, *a, **kw: (checked.append(cmd) or True, ""))
    session_sync.refresh_idle_sessions(db, {})
    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    [original] = [body for recipient, body in told if recipient == "detached"]

    watch = session_review.ReadinessWatch()
    watch.sweep_safely()
    assert len(told) == 2
    assert session_sync.run_checks(db, *original[-3:]) is None
    assert not checked
    session_sync.run_checks(db, *told[-1][1][-3:])
    watch.sweep_safely()
    assert checked == ["git status"] and len(told) == 2


@pytest.mark.parametrize("use_while_busy", [
    pytest.param(False, marks=pytest.mark.variant("the idle sync sweep must recover the range before session use")),
    pytest.param(True, marks=pytest.mark.variant("a used session can recover the merge while too busy to sync")),
])
def test_idle_sync_keeps_check_range_when_the_daemon_exits_after_merge(db, sess, other, told, monkeypatch,
                                                                    use_while_busy):
    path = Path(sess.path)
    before = commit(path, "own.py", "own\n")
    upstream = commit(other, "hot.py", "fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])
    merged = []
    merge = git.merge_local_base

    def merge_then_exit(*args, **kwargs):
        target, files = merge(*args, **kwargs)
        assert not files
        merged.append(target)
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(git, "merge_local_base", merge_then_exit)
        with pytest.raises(SystemExit):
            session_sync.refresh_idle_sessions(db, {})
    [target] = merged
    assert contains(path, upstream)
    commit(path, "later.py", "unrelated work after sync\n")

    checked = []
    monkeypatch.setattr(gates, "run_checked", lambda *args, against, **kw: (checked.append(against) or True, ""))
    reopened = DB(db.path)
    try:
        if use_while_busy:
            reopened.set_status("lead", "processing")
        session_sync.refresh_idle_sessions(reopened, {})
        session_sync.dispatch_released_checks(reopened)
        assert not told
        if not use_while_busy:
            assert session_sync._pending_check(reopened, sess)["new_sha"] == target
        session_sync.on_session_use(reopened, "lead")
        session_sync.dispatch_released_checks(reopened)
        [(_, argv)] = told
        assert argv[-2] == target
        session_sync.run_checks(reopened, *argv[-3:])
        session_sync.on_session_use(reopened, "lead")
        session_sync.dispatch_released_checks(reopened)
        assert checked == [(before, ["hot.py"])]
        assert len([args for to, args in told if to == "detached"]) == 1
    finally:
        reopened.conn.close()


@pytest.mark.parametrize("interrupted", [
    pytest.param(False, marks=pytest.mark.variant("a merge git refuses must not release the later idle merge's checks")),
    pytest.param(True, marks=pytest.mark.variant("the daemon can exit after storing intent but before changing HEAD")),
])
def test_idle_sync_keeps_checks_deferred_after_an_unapplied_active_merge(db, sess, other, told, monkeypatch,
                                                                         interrupted):
    path = Path(sess.path)
    before = commit(path, "own.py", "own\n")
    upstream = commit(other, "hot.py", "fix\n", push=True)
    collision = path / "hot.py"
    collision.write_text("untracked work\n")

    def exit_before_merge(*args, **kwargs):
        raise SystemExit

    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(git, "merge_local_base", exit_before_merge)
            with pytest.raises(SystemExit):
                session_sync.sync(db, sess)
        session_sync.dispatch_released_checks(db)
    else:
        assert session_sync.sync(db, sess) is None
    intent_after_failure = session_sync._sync_check_intent(db, sess)
    assert git.head(path) == before
    assert collision.read_text() == "untracked work\n"
    collision.unlink()

    session_sync.refresh_idle_sessions(db, {})
    assert contains(path, upstream)
    session_sync.dispatch_released_checks(db)
    assert not told
    assert intent_after_failure is None
    assert session_sync._pending_check(db, sess)["released"] == 0

    session_sync.on_session_use(db, "lead")
    session_sync.dispatch_released_checks(db)
    assert [to for to, _ in told] == ["detached"]


def test_active_sync_keeps_check_range_when_squash_replay_only_partly_applies(db, sess, other, told, monkeypatch):
    path = Path(sess.path)
    before = commit(path, "own.py", "own\n")
    first = commit(other, "first.py", "first fix\n")
    upstream = commit(other, "second.py", "second fix\n", push=True)
    config.set_local(sess.repo_root, "checks", ["git status"])

    def replay_then_fail(db, ws, ref):
        _, conflicts = git.merge_local_base(ws.path, first, no_ff=True)
        assert not conflicts
        raise git.GitError("the rest of the replay failed")

    with monkeypatch.context() as patch:
        patch.setattr(session_sync, "_replay_squashes", replay_then_fail)
        assert session_sync.sync(db, sess) is None
    assert contains(path, first) and not contains(path, upstream)
    session_sync.dispatch_released_checks(db)
    assert not told

    session_sync.refresh_idle_sessions(db, {})
    assert contains(path, upstream)
    session_sync.dispatch_released_checks(db)
    [(_, argv)] = told
    checked = []
    monkeypatch.setattr(gates, "run_checked", lambda *args, against, **kw: (checked.append(against) or True, ""))
    session_sync.run_checks(db, *argv[-3:])
    assert checked == [(before, ["first.py", "second.py"])]


@pytest.mark.parametrize("direct, fail_at", [
    (False, "detach"),
    pytest.param(True, "detach", marks=pytest.mark.variant("a direct release survives a failing launch")),
    pytest.param(True, "invocation", marks=pytest.mark.variant("a direct release survives a failing invocation lookup")),
])
def test_idle_sync_checks_sweep_recovers_failed_dispatch(db, tmp_path, monkeypatch, direct, fail_at):
    ws = Workspace("session", str(tmp_path), "sess", "root", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.conn.execute("INSERT INTO session_sync_checks (workspace_id, branch, old_sha, new_sha, milestone_base, released)"
                    " VALUES (?, ?, ?, ?, ?, ?)", (ws.id, ws.branch, "old", "new", "old", int(not direct)))
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep", lambda *args, **kwargs: [])
    monkeypatch.setattr(session_sync.spawn, "room", lambda: 1)
    failed = []
    launched = []
    own_invocation = providers.own_invocation

    def invocation():
        if fail_at == "invocation" and not failed:
            failed.append(None)
            raise OSError("helper invocation unavailable")
        return own_invocation()

    def detach(argv):
        if fail_at == "detach" and not failed:
            failed.append(argv[-1])
            raise OSError("helper could not start")
        launched.append(argv[-1])

    monkeypatch.setattr(session_sync, "_detach", detach)
    monkeypatch.setattr(providers, "own_invocation", invocation)
    watch = session_review.ReadinessWatch()
    if direct:
        session_sync.start_checks(db, ws)
    else:
        watch.sweep_safely()
    assert failed and not launched
    assert session_sync._pending_check(db, ws)["claim"] is None

    watch.sweep_safely()
    [claim] = launched
    assert claim != failed[0]
    pending = session_sync._pending_check(db, ws)
    assert (pending["claim"], pending["old_sha"], pending["new_sha"], pending["milestone_base"]) == (
        claim, "old", "new", "old")


def test_idle_sync_checks_sweep_recovers_a_helper_error(db, tmp_path, monkeypatch):
    ws = Workspace("session", str(tmp_path), "sess", "root", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, 0))
    db.conn.execute("INSERT INTO session_sync_checks (workspace_id, branch, old_sha, new_sha, milestone_base, released)"
                    " VALUES (?, ?, ?, ?, ?, 1)", (ws.id, ws.branch, "old", "new", "old"))
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep", lambda *args, **kwargs: [])
    monkeypatch.setattr(session_sync.spawn, "room", lambda: 1)
    launched = []
    monkeypatch.setattr(session_sync, "_detach", launched.append)

    def git_error(path):
        raise OSError("temporary git failure")

    monkeypatch.setattr(git, "current_branch", git_error)
    watch = session_review.ReadinessWatch()
    for total in range(1, 7):
        watch.sweep_safely()
        assert len(launched) == total
        with pytest.raises(OSError, match="temporary git failure"):
            session_sync.run_checks(db, *launched[-1][-3:])
        if total % 3 == 0:
            for _ in range(2):
                watch.sweep_safely()
            assert len(launched) == total
            pending = session_sync._pending_check(db, ws)
            assert (pending["claim"], pending["old_sha"], pending["new_sha"], pending["milestone_base"]) == (
                None, "old", "new", "old")
            session_sync.on_session_use(db, "lead")
    assert len({argv[-1] for argv in launched}) == 6


def test_idle_sync_checks_sweep_recovers_a_dead_helper(db, tmp_path, monkeypatch):
    ws = Workspace("session", str(tmp_path), "sess", "root", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.conn.execute("INSERT INTO session_sync_checks (workspace_id, branch, old_sha, new_sha, milestone_base, released)"
                    " VALUES (?, ?, ?, ?, ?, 1)", (ws.id, ws.branch, "old", "new", "old"))
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep", lambda *args, **kwargs: [])
    monkeypatch.setattr(session_sync.spawn, "room", lambda: 1)
    launched = []

    def detach(argv, *, stdin=None, pass_fds=()):
        # Keep the inherited descriptor open as a live helper would, without starting a process.
        fd = pass_fds[0] if pass_fds else stdin
        launched.append((argv[-1], os.dup(fd) if fd is not None else None))

    monkeypatch.setattr(session_sync.spawn, "detach", detach)
    watch = session_review.ReadinessWatch()
    try:
        watch.sweep_safely()
        [(claim, fd)] = launched
        watch.sweep_safely()  # Still starting, before run_checks enters its marker.
        assert len(launched) == 1
        assert session_sync._pending_check(db, ws)["claim"] == claim

        with gates.marker("sync-check-job", claim):
            watch.sweep_safely()
            assert len(launched) == 1
        if fd is not None:
            os.close(fd)
            launched[0] = (claim, None)

        watch.sweep_safely()  # The helper exited without clearing its claim.
        assert len(launched) == 2
        new_claim, _ = launched[1]
        assert new_claim != claim
        pending = session_sync._pending_check(db, ws)
        assert (pending["claim"], pending["old_sha"], pending["new_sha"], pending["milestone_base"]) == (
            new_claim, "old", "new", "old")
        if launched[-1][1] is not None:
            os.close(launched[-1][1])
            launched[-1] = (new_claim, None)
        watch.sweep_safely()
        assert len(launched) == 3
    finally:
        for _, fd in launched:
            if fd is not None:
                os.close(fd)


def test_idle_sync_checks_limit_saved_merge_recovery_until_session_use(db, tmp_path, monkeypatch):
    sh("git init -q", tmp_path)
    ws = Workspace("session", str(tmp_path), "sess", "root", "sess", "main", str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, 0))
    db.conn.execute("INSERT INTO session_sync_check_intents (workspace_id, branch, old_sha, upstream_sha, checks)"
                    " VALUES (?, ?, ?, ?, ?)", (ws.id, ws.branch, "old", "upstream", 1))
    attempts = []

    def unavailable(path):
        attempts.append(path)
        raise OSError("temporary git failure")

    monkeypatch.setattr(git, "current_branch", unavailable)
    session_sync.dispatch_released_checks(db)
    assert not attempts
    for total in (3, 6):
        session_sync.on_session_use(db, "lead")
        for _ in range(5):
            session_sync.dispatch_released_checks(db)
        assert attempts == [ws.path] * total
        with monkeypatch.context() as patch:
            patch.setattr(session_sync, "upstream", lambda ws: ws.base_branch)
            patch.setattr(git, "current_branch", lambda path: ws.branch)
            patch.setattr(git, "head", lambda path: pytest.fail("idle sync must respect the attempt limit"))
            assert session_sync.sync(db, ws, idle=True).state == "busy"
        assert session_sync._sync_check_intent(db, ws)["old_sha"] == "old"


@pytest.mark.variant("the idle git storm measured live: 14 git calls per session every 5 s")
def test_a_sweep_starts_no_git_for_a_session_whose_refs_have_not_moved(db, repo, sess, other, monkeypatch):
    """The daemon sweeps every few seconds: an idle, synced session costs no
    process until its HEAD or origin/main moves, and is synced again then;
    origin/main moving just as a sync finishes is never taken as synced."""
    import subprocess

    clock = [1000.0]
    monkeypatch.setattr(session_sync.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(session_review.spawn, "room", lambda: 0)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    db.conn.execute("UPDATE workspaces SET base_branch = 'main' WHERE id = ?", (sess.id,))
    late, sync = [], session_sync.sync

    def another_fetch_lands_as_it_finishes(db_, ws, **kw):
        out = sync(db_, ws, **kw)
        if not late:
            late.append(commit(other, "late.py", "late\n", push=True))
            session_sync.fetch(ws.repo_root, "main")
        return out

    monkeypatch.setattr(session_sync, "sync", another_fetch_lands_as_it_finishes)
    watch = session_review.ReadinessWatch()
    watch.sweep(db)
    watch.sweep(db)                         # no fetch due: origin/main as that one left it
    assert contains(sess.path, late[0])
    watch.sweep(db)
    started, real = [], subprocess.Popen.__init__
    monkeypatch.setattr(subprocess.Popen, "__init__", lambda self, args, *a, **k: (
        started.append(args), real(self, args, *a, **k))[1])
    watch.sweep(db)
    assert started == []
    main = commit(other, "hot.py", "fix\n", push=True)
    clock[0] += session_sync.IDLE_FETCH_SECONDS
    watch.sweep(db)
    assert contains(sess.path, main)


def test_idle_sync_worker_goes_live_before_merge(db, told, monkeypatch):
    sess = Workspace("session", "/repo", "session", "worktree", "sess", "main", "/repo/session", None, "", 0)
    owner = Workspace("owner", "/primary", "owner", "root", "main", None, "/primary", None, "", 0)
    db.add_workspace(sess)
    db.add_workspace(owner)
    db.add_agent(Agent("lead", owner.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, 0))
    db.add_session_repo("lead", "attached", sess.repo_root, sess.branch)
    db.add_agent(Agent("worker", sess.id, "developer", "claude", "lead", "assign", "done", "%10", None, 0))
    monkeypatch.setattr(session_sync.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status != "done")
    monkeypatch.setattr(session_sync, "upstream", lambda ws: "main")
    monkeypatch.setattr(session_sync, "_remote_default", lambda root: "main")
    monkeypatch.setattr(session_sync, "fetch", lambda *args: True)
    monkeypatch.setattr(session_sync, "drift", lambda *args: session_sync.Drift("origin/main", "main-sha", 1, []))
    monkeypatch.setattr(git, "current_branch", lambda path: sess.branch)
    monkeypatch.setattr(git, "dirty_files", lambda *args, **kwargs: [])
    monkeypatch.setattr(status_cache, "cached_status", lambda path, base: git.Status("session", base, 0, 0, [], None))
    monkeypatch.setattr(git, "out", lambda *args: "head-sha")
    monkeypatch.setattr(pipeline, "base_lock", lambda *args, **kwargs: nullcontext())
    merged = []
    monkeypatch.setattr(git, "merge_local_base", lambda *args, **kwargs: merged.append(args) or ("new-sha", []))
    entered = []
    waking = ["worker"]

    @contextmanager
    def starting_worker(path, **kwargs):
        entered.append(path)
        db.set_status(waking[0], "processing")
        yield

    monkeypatch.setattr(git, "checkout_lock", starting_worker)
    checkout = paths.native(sess.path)      # as brindle keeps it (\repo\session on Windows)
    session_sync.refresh_idle_sessions(db, {})
    assert entered == [checkout]
    assert merged == []
    assert not told
    db.set_status("worker", "done")
    waking[0] = "lead"                      # its remote owner can also begin a turn after planning
    session_sync.refresh_idle_sessions(db, {})
    assert entered == [checkout, checkout]
    assert merged == [] and not told


def test_a_merge_into_the_session_tells_the_supervisor_how_far_behind_main_it_is(db, repo, sess, other, told):
    commit(Path(sess.path), "app.py", "session\n")
    commit(other, "app.py", "main\n", push=True)
    main = commit(other, "hot.py", "fix\n", push=True)
    (Path(sess.path) / "app.py").write_text("unsaved\n")   # the supervisor is mid-edit: nothing is merged
    feat = worker(db, repo, "feat")

    pipeline.merge(db, None, feat)

    [(to, text)] = [m for m in told if m[0] == "lead"]
    assert "2 commit(s)" in text and "files both changed: app.py" in text and "uncommitted" in text
    assert not contains(sess.path, main)


@pytest.mark.parametrize("trigger, diverged", [
    pytest.param("merge", True, marks=pytest.mark.variant("A diverged session must merge upstream fixes and check the combined result")),
    ("merge", False),
    pytest.param("resume", True, marks=pytest.mark.variant("Resuming a session cut from an old branch must still sync against main")),
    pytest.param("idle_then_merge", True, marks=pytest.mark.variant("Worker merges release already-saved sync checks")),
    ("sync_checks", True)],
                         ids=["diverged", "linear", "resume", "idle-then-merge", "sync-checks"])
def test_a_clean_sync_merges_main_in_and_checks_what_it_brought(db, repo, sess, other, told, monkeypatch,
                                                                 trigger, diverged):
    # hot.py is there: a line sh and cmd.exe both run (checks run in cmd.exe on Windows, which has no `test`).
    config.set_local(sess.repo_root, "checks", ["git ls-files --error-unmatch hot.py"])
    if trigger == "resume":
        db.set_status("lead", "paused")
        # Cut, as sessions once were, from another branch: it still keeps up with main.
        db.conn.execute("UPDATE workspaces SET base_branch = 'feat/old' WHERE id = ?", (sess.id,))
    before = commit(Path(sess.path), "a.py", "a\n") if diverged else sh("git rev-parse HEAD", Path(sess.path))
    main = commit(other, "hot.py", "fix\n", push=True)

    if trigger == "resume":
        resumed = []
        monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
        monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: resumed.append(contains(sess.path, main)) or [])
        got = svc.continue_(db, workspaces.adopt_root(db, str(repo)), "lead")
        assert got.state == "resumed" and resumed == [True]   # main is merged in before the session resumes
        assert any(n.text.startswith("brindle merged origin/main into sess") for n in got.notes)
        synced = "HEAD"
    else:
        if trigger == "idle_then_merge":
            session_sync.refresh_idle_sessions(db, {})
            assert contains(sess.path, main) and not told
        db.set_status("lead", "processing")
        out = pipeline.merge(db, None, worker(db, repo, "feat"))
        assert out.startswith("Merged"), out
        if trigger == "merge":
            assert any(to == "lead" and "brindle merged origin/main into sess" in text for to, text in told)
        synced = "HEAD~1"                  # a merge commit of origin/main, then the worker's merge

    parents = sh(f"git rev-list --parents -n 1 {synced}", Path(sess.path)).split()[1:]
    assert parents == [before, main]
    check_jobs = [a for to, a in told if to == "detached"]
    if diverged:
        [args] = check_jobs
        if trigger == "sync_checks":         # the check that would fail isn't one a sync runs
            config.set_local(sess.repo_root, "checks", ["git ls-files --error-unmatch missing.py"])
            config.set_local(sess.repo_root, "sync_checks", ["git ls-files --error-unmatch hot.py"])
        assert session_sync.run_checks(db, *args[-3:]).startswith("The checks passed")
    else:
        assert not check_jobs


@pytest.mark.variant("A conflict at start or resume put the supervisor's instructions in a banner for the person")
def test_starting_a_session_leaves_a_conflict_to_its_supervisor_and_resolver(db, sess, other, told, monkeypatch):
    monkeypatch.setattr(autopilot, "choose_profile", lambda *a, **kw: ("developer", False))
    commit(Path(sess.path), "app.py", "session\n")
    commit(other, "app.py", "main\n", push=True)

    assert svc.pull_main(db, sess) == []       # nothing for the person to do, so no warning

    assert [to for to, _text in told] == ["lead"]
    assert [t.caller_id for t in db.list_tasks()] == ["lead"]


def test_starting_a_session_over_uncommitted_changes_warns_the_person(db, sess, other, told):
    commit(other, "hot.py", "fix\n", push=True)
    (Path(sess.path) / "app.py").write_text("unsaved\n")

    assert [n.tone for n in svc.pull_main(db, sess)] == ["warn"]     # only they can commit their own edits


@pytest.mark.slow("creates a real upstream conflict, merges its resolution, then merges the previously blocked worker")
def test_drift_flag_sync_resolver_once_only(db, repo, sess, other, told, monkeypatch):
    def choose(*a, decision=None, **kw):
        if decision is not None:
            decision["agent"] = "developer"
        return "dev.gpt", False

    monkeypatch.setattr(autopilot, "choose_profile", choose)
    commit(Path(sess.path), "app.py", "session\n")
    main = commit(other, "app.py", "main\n", push=True)
    feat = worker(db, repo, "feat")
    approved = Agent("approved", feat.id, "developer", "claude", "lead", "assign", "done", "%12",
                     "Ready for merge", time.time())
    db.add_agent(approved)
    db.update_agent(approved.id, pipeline="ready")
    db.add_review(feat.id, gates.head(feat), "reviewer", True, "Approved")

    out = pipeline._finish_locked(db, db.get_agent(approved.id), feat, None)

    assert out.startswith("Not merged: sess must be synced with origin/main") and "app.py" in out
    assert not contains(sess.path, main) and sh("git status --porcelain", Path(sess.path)) == ""
    [event] = bus.tail(db, kinds=("conflict",))
    assert event["workspace_id"] == sess.id and event["payload"]["files"] == ["app.py"]
    [resolver] = db.list_tasks()
    assert resolver.caller_id == "lead" and resolver.caller_ws_id == sess.id
    assert resolver.isolate and resolver.state == "pending"
    assert tasks.task_agent(db, resolver.id) == "developer"    # its role, joined to the routed model at launch
    assert not inbox.items(db, str(repo), panes={})
    assert session_sync._quiet(db, sess)       # the blocked merge must not hold its resolver off
    session_sync.sync(db, sess)
    assert [t.id for t in db.list_tasks()] == [resolver.id]
    # Only the refusal caused by session sync waits; unrelated failures still surface.
    waiting = db.get_agent(approved.id).pipeline
    db.update_agent(approved.id, pipeline=None, merge_failed="Unrelated merge failure")
    assert any(i.agent_id == approved.id and i.kind == "merge_failed"
               for i in inbox.items(db, str(repo), panes={}))
    db.update_agent(approved.id, pipeline=waiting, merge_failed=None)
    fix = worktree(db, repo, "fix", base="sess")
    sh("git merge -q origin/main || true", Path(fix.path))
    commit(Path(fix.path), "app.py", "both\n")
    db.add_agent(Agent("resolver", fix.id, "developer", "claude", "lead", "assign", "done", "%10",
                       "Resolved", time.time()))
    db.update_task(resolver.id, agent_id="resolver", state="started")
    assert pipeline.merge(db, None, fix).startswith("Merged")
    assert contains(sess.path, main) and session_sync.merge_block(db, feat) is None
    assert db.get_task(resolver.id).state == "merged"
    assert session_sync.needs_you(db, sess) is None
    assert any(a.id == approved.id for a, _ws in pipeline.ready_branches(db, str(repo), "sess"))
    monkeypatch.setattr(pipeline, "_still_in_use", lambda *args: "fixture")
    assert pipeline._finish(db, db.get_agent(approved.id), feat, None).startswith("Merged")
    assert db.merged_sha(feat.id)


def test_a_waiting_sync_resolver_no_longer_needed_never_starts(db, repo, sess, other, told, monkeypatch):
    monkeypatch.setattr(autopilot, "choose_profile", lambda *a, **kw: ("developer", False))
    monkeypatch.setattr(tasks, "task_wait", lambda *a: None)
    launched = []
    monkeypatch.setattr(tasks, "start_queued", lambda db, t: launched.append(t.id))
    here = Path(sess.path)
    commit(here, "app.py", "session\n")
    commit(other, "app.py", "main\n", push=True)
    session_sync.sync(db, sess)
    [first] = db.list_tasks()
    commit(other, "app.py", "main again\n", push=True)
    session_sync.sync(db, sess)
    [second] = [t for t in db.list_tasks() if t.id != first.id]
    told.clear()

    db.set_status("lead", "processing")         # still waiting for the session to be quiet
    db.update_task(second.id, state="cancelled")
    tasks.sweep(db)
    assert db.get_task(first.id).state == "pending"     # the only one left to resolve it
    db.update_task(second.id, state="pending")
    after = [tasks.enqueue(db, db.get_agent("lead"), sess, "developer", "next", "assign", isolate=True, branch=None,
                           done_when=None, files=None, depends_on=[f"task:{t.id}"], unanswered=True)
             for t in (first, second)]
    tasks.sweep(db)     # cancelling the first would cancel what waits on it, even one just assigned
    tasks.answered(db, [t.id for t in after], start=set())
    tasks.sweep(db)
    assert [db.get_task(t.id).state for t in (first, second, *after)] == ["pending"] * 4
    tasks.set_dependencies(db, after[0].id, [f"task:{second.id}"], [f"task:{first.id}"])
    tasks.sweep(db)
    assert [db.get_task(t.id).state for t in (first, second, *after)] == ["cancelled"] + ["pending"] * 3

    sh("git merge -q origin/main || true", here)
    commit(here, "app.py", "both\n")            # the session resolved it itself
    db.set_status("lead", "idle")
    tasks.sweep(db)
    tasks.sweep(db)
    assert db.get_task(second.id).state == "merged"
    assert set(launched) == {t.id for t in after}   # what waited on it goes on
    assert not any(first.id in str(m) or second.id in str(m) for m in told)   # the supervisor isn't woken for it


@pytest.fixture
def sync_resolver_session(db, monkeypatch, told):
    db.add_workspace(Workspace("session", "/repo", "session", "worktree", "sess", "main", "/repo/session", None, "", 0))
    ws = db.get_workspace("session")    # as brindle holds it: folders in paths.native's spelling (\repo on Windows)
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, 0))
    monkeypatch.setattr(session_sync, "upstream", lambda ws: "main")
    monkeypatch.setattr(session_sync, "fetch", lambda *a: True)
    monkeypatch.setattr(session_sync, "default_branch", lambda *a: "main")
    monkeypatch.setattr(session_sync, "drift", lambda *a: session_sync.Drift("origin/main", "origin-sha", 1, []))
    monkeypatch.setattr(git, "current_branch", lambda path: ws.branch)
    monkeypatch.setattr(git, "dirty_files", lambda *a, **kw: [])
    monkeypatch.setattr(git, "out", lambda *a: "head-sha")
    monkeypatch.setattr(git, "ok", lambda *a: False)
    monkeypatch.setattr(git, "merge_local_base", lambda *a, **kw: (None, ["app.py"]))
    monkeypatch.setattr(pipeline, "base_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(git, "checkout_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(autopilot, "choose_profile", lambda *a, **kw: ("developer", False))
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status != "done")
    return ws


def test_sync_resolver_no_inbox_while_resolving(db, sync_resolver_session, monkeypatch):
    ws = sync_resolver_session
    db.add_agent(Agent("busy", ws.id, "developer", "claude", "lead", "assign", "working", "%10", None, 0))
    historical = tasks.enqueue(db, db.get_agent("lead"), ws, "developer",
                               "Merge origin/main and resolve app.py", "assign", isolate=True,
                               branch=None, done_when=None, files=["app.py"], depends_on=None)
    db.update_task(historical.id, state="merged")
    older = tasks.enqueue(db, db.get_agent("lead"), ws, "developer",
                          f"Merge origin/main and resolve app.py at {'a' * 40}", "assign", isolate=True,
                          branch=None, done_when=None, files=["app.py"], depends_on=None)
    db.update_task(older.id, state="held")
    enqueue = tasks.enqueue

    def enqueue_during_sweep(*args, **kwargs):
        task = enqueue(*args, **kwargs)
        assert tasks.sweep(db) == 0       # no dispatch before its quietness constraint is attached
        return task

    monkeypatch.setattr(tasks, "enqueue", enqueue_during_sweep)
    session_sync.sync(db, ws)
    [resolver] = [t for t in db.list_tasks() if t.id not in (historical.id, older.id)]
    monkeypatch.setattr(tasks, "task_wait", lambda *a: None)
    monkeypatch.setattr(tasks, "_launch_overlap", lambda *a: (True, None))
    monkeypatch.setattr(tasks, "_claim_fair", lambda db, t: (tasks.move(db, t.id, "pending", "starting"), None, None))
    monkeypatch.setattr(tasks, "_launch_warnings", lambda *a: [])
    launched = []

    def delegate(db, caller, caller_ws, profile, text, mode, **kw):
        launched.append((caller.id, caller_ws.branch, kw["isolate"]))
        worker = Agent("resolver", ws.id, profile, "claude", caller.id, mode, "working", "%11", None, 1)
        db.add_agent(worker)
        return worker, ws

    monkeypatch.setattr(agents, "delegate", delegate)
    db.update_task(resolver.id, waiting="load")
    with pytest.raises(ValueError):
        tasks.start_now(db, db.get_agent("lead"), resolver.id)
    assert tasks.sweep(db) == 0
    assert not [i for i in inbox.items(db, ws.repo_root, panes={}) if i.kind == "sync_conflict"]
    db.set_status("busy", "done")
    db.set_status("lead", "processing")
    assert tasks.sweep(db) == 0
    db.set_status("lead", "idle")
    assert tasks.sweep(db) == 1
    assert launched == [("lead", "sess", True)]
    assert db.get_task(resolver.id).state == "started"
    assert not inbox.items(db, ws.repo_root, panes={})
    session_sync.sync(db, ws)
    assert len(db.list_tasks()) == 3


def test_sync_resolver_inbox_after_failure(db, sync_resolver_session, monkeypatch):
    ws = sync_resolver_session
    # A supervisor's own resolver must be reused, including after it fails.
    resolver = tasks.enqueue(db, db.get_agent("lead"), ws, "developer",
                             "Resolve the conflict by merging `origin/main` into the session branch",
                             "assign", isolate=True, branch=None, done_when=None, files=["app.py"], depends_on=None)
    db.add_agent(Agent("resolver", ws.id, "developer", "claude", "lead", "assign", "working", "%10", None, 1))
    db.update_task(resolver.id, agent_id="resolver", state="started")
    session_sync.sync(db, ws)
    assert len(db.list_tasks()) == 1
    assert session_sync.needs_you(db, ws) is None
    db.update_agent("resolver", status="done", result="Resolved; awaiting review")
    assert session_sync.needs_you(db, ws) is None
    db.update_agent("resolver", pipeline="reviewing")
    pipeline._send_back(db, ws, db.get_agent("resolver"), config.RepoConfig(), "Unresolved conflict",
                        True, subject="Review", verb="requested changes", what="review", sender_id=None)
    assert any(i.kind == "sync_conflict" and i.root_id == "lead"
               for i in inbox.items(db, "/repo", panes={}))     # any spelling of the repo (\repo on Windows)
    monkeypatch.setattr(git, "ahead_behind", lambda *a: (0, 1))
    monkeypatch.setattr(pipeline, "_start_review", lambda *a: None)
    agents.report_result(db, "resolver", "New resolution ready for review")
    assert db.get_agent("resolver").pipeline == "reviewing"
    assert not [i for i in inbox.items(db, ws.repo_root, panes={}) if i.kind == "sync_conflict"]

    def failed_review(db, cfg, parent, worker, workspace, result, report):
        pipeline._send_back(db, workspace, worker, cfg, "Unresolved conflict", True,
                            subject="Review", verb="requested changes", what="review", sender_id=None)

    monkeypatch.setattr(pipeline, "_start_review", failed_review)
    agents.report_result(db, "resolver", "Another resolution ready for review")
    assert session_sync.needs_you(db, ws)
    agents.report_result(db, "resolver", "Another resolution ready for review")
    assert session_sync.needs_you(db, ws)      # replaying an accepted report cannot undo its escalation
    db.set_status("resolver", "failed")
    [item] = [i for i in inbox.items(db, ws.repo_root, panes={}) if i.kind == "sync_conflict"]
    assert item.root_id == "lead"
    db.update_task(resolver.id, state="cancelled")
    assert session_sync.needs_you(db, ws)
    session_sync.sync(db, ws)
    assert len(db.list_tasks()) == 1
    monkeypatch.setattr(session_sync, "drift", lambda *a: session_sync.Drift("origin/main", "next-sha", 1, []))
    session_sync.sync(db, ws)
    assert len(db.list_tasks()) == 2
    assert session_sync.needs_you(db, ws) is None

    def refuse_profile(*args, **kwargs):
        raise autopilot.AutopilotError("No permitted profile")

    monkeypatch.setattr(autopilot, "choose_profile", refuse_profile)
    monkeypatch.setattr(session_sync, "drift", lambda *a: session_sync.Drift("origin/main", "refused-sha", 1, []))
    session_sync.sync(db, ws)
    assert len(db.list_tasks()) == 2
    assert session_sync.needs_you(db, ws)
    session_sync.sync(db, ws)
    assert len(db.list_tasks()) == 2
    # Without an owner, nothing can be queued and the conflict needs a person.
    db.update_agent("lead", status="done")
    monkeypatch.setattr(session_sync, "drift", lambda *a: session_sync.Drift("origin/main", "ownerless-sha", 1, []))
    session_sync.sync(db, ws)
    assert session_sync.needs_you(db, ws)


@pytest.fixture(scope="module")
def drift_flag_repo(tmp_path_factory, _repo_template):
    path = tmp_path_factory.mktemp("drift-flag") / "repo"
    shutil.copytree(_repo_template / "proj", path)
    git.run(["checkout", "-b", "session"], str(path))
    for i in range(60):
        (path / f"file-{i}").write_text("work\n")
    git.run(["add", "-A"], str(path))
    with pytest.MonkeyPatch.context() as patch:
        # Module scope runs before the per-test identity in conftest: CI has no global git user.
        for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            patch.setenv(key, "t")
        for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            patch.setenv(key, "t@example.com")
        patch.setenv("GIT_COMMITTER_DATE", "1700000000 +0000")
        git.run(["commit", "-m", "session work"], str(path))
        (path / "file-0").write_text("more work\n")
        git.run(["add", "-A"], str(path))
        patch.setenv("GIT_COMMITTER_DATE", "1700003600 +0000")
        git.run(["commit", "-m", "newer session work"], str(path))
    return path


@pytest.mark.variant("the boundary: exactly 48 h and 60 files is not drift; read through the goal route the sidebar uses")
def test_drift_flag_crossings_and_goal_dto(db, drift_flag_repo, tmp_path, told, monkeypatch):
    from starlette.requests import Request
    from brindle.daemon import routes_read

    path = tmp_path / "repo"
    shutil.copytree(drift_flag_repo, path)
    ws = workspaces.adopt_root(db, str(path))
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, 0))
    autopilot.set_goal(db, "lead", "Ship", [("Ship work", "true", None)])
    monkeypatch.setattr(autopilot, "goal_activity", lambda *a: {})
    monkeypatch.setattr(session_review, "open_pr_for_head", lambda *a: None)
    monkeypatch.setattr(session_review.spawn, "room", lambda: 0)
    oldest = 1700000000
    clock = [oldest + 48 * 3600]
    monkeypatch.setattr(session_sync.time, "time", lambda: clock[0])
    request = Request({"type": "http", "query_string": f"repo={ws.repo_root}&root=lead".encode()})

    def flag():
        session_review.ReadinessWatch().sweep(db)
        return routes_read.goal.__wrapped__(db, request)["drifting"]

    assert flag() is False                 # exactly 48 hours and 60 files
    clock[0] += 1
    assert flag() is True
    assert flag() is True and len(told) == 1
    # Landing the session's work clears the flag and rearms the notice.
    git.run(["update-ref", "refs/remotes/origin/main", "HEAD"], ws.path)
    assert flag() is False
    # Main's old history doesn't age fresh session work; only unique commits count.
    for i in range(61):
        (path / f"file-{i}").write_text("new work\n")
    git.run(["add", "-A"], ws.path)
    git.run(["commit", "-m", "more session work"], ws.path)
    clock[0] = int(git.out(["log", "-1", "--format=%ct"], ws.path))
    assert flag() is True and len(told) == 2
    assert flag() is True and len(told) == 2
    assert [e["payload"]["drifting"] for e in bus.tail(db, kinds=("session.pr_drift",))] == [True, False, True]


def test_drift_flag_squash_landing_clears_covered_history_and_rearms(db, drift_flag_repo, tmp_path, told,
                                                                  monkeypatch):
    path = tmp_path / "repo"
    shutil.copytree(drift_flag_repo, path)
    ws = workspaces.adopt_root(db, str(path))
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, 0))
    clock = [1700000000 + 48 * 3600 + 1]
    monkeypatch.setattr(session_sync.time, "time", lambda: clock[0])
    seen = session_sync.Seen()

    def record_landing(covers):
        squash = git.out(["commit-tree", f"{covers}^{{tree}}", "-p", "origin/main", "-m", "squash"], ws.path)
        git.run(["update-ref", "refs/remotes/origin/main", squash], ws.path)
        assert session_sync.record_squash(db, ws, squash, covers)
        return squash

    def oldest():
        session_sync.refresh_drift_flags(db, seen)
        return db.conn.execute("SELECT oldest_at FROM session_drift").fetchone()[0]

    assert oldest() == 1700000000 and session_sync.drifting(db, "lead")
    covers = git.out(["rev-parse", "HEAD"], ws.path)
    # A recorded landing whose tree doesn't carry the work cannot clear it.
    unrelated = git.out(["commit-tree", "origin/main^{tree}", "-p", "origin/main", "-m", "unrelated"], ws.path)
    git.run(["update-ref", "refs/remotes/origin/main", unrelated], ws.path)
    assert session_sync.record_squash(db, ws, unrelated, covers)
    assert oldest() == 1700000000 and session_sync.drifting(db, "lead")
    squash = record_landing(covers)
    real_run = git.run

    def unavailable_merge_tree(args, *a, **kw):
        if args == ["merge-tree", "--write-tree", f"{squash}^1", covers]:
            return SimpleNamespace(returncode=128, stdout="", stderr="fatal: unable to write tree")
        return real_run(args, *a, **kw)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(git, "run", unavailable_merge_tree)
        assert oldest() == 1700000000
    assert oldest() is None and not session_sync.drifting(db, "lead")
    assert session_sync._sync_locked(db, ws, "main").state == "synced"
    assert git.out(["diff", "origin/main", "HEAD"], ws.path) == ""
    assert oldest() is None and not session_sync.drifting(db, "lead")

    # Fresh work after landing ages from its own commit, then notifies again.
    with monkeypatch.context() as patch:
        patch.setenv("GIT_COMMITTER_DATE", "1700200000 +0000")
        first = commit(path, "file-0", "next PR\n")
    clock[0] = 1700200000 + 48 * 3600
    assert oldest() == 1700200000 and not session_sync.drifting(db, "lead")
    notices = len(told)
    clock[0] += 1
    assert oldest() == 1700200000 and session_sync.drifting(db, "lead")
    assert len(told) == notices + 1
    oldest()
    assert len(told) == notices + 1

    # A second landing covers only that PR, preserving work made before sync.
    with monkeypatch.context() as patch:
        patch.setenv("GIT_COMMITTER_DATE", "1700400000 +0000")
        commit(path, "file-0", "later unlanded work\n")
    record_landing(first)
    assert session_sync._sync_locked(db, ws, "main").state == "synced"
    clock[0] = 1700400000 + 48 * 3600
    assert oldest() == 1700400000 and not session_sync.drifting(db, "lead")
    notices = len(told)
    clock[0] += 1
    assert oldest() == 1700400000 and session_sync.drifting(db, "lead")
    assert len(told) == notices + 1


@pytest.mark.variant("a conflict in the pipeline's own merge (not session sync) still records a conflict event")
def test_drift_flag_pipeline_conflict_event(db, repo, monkeypatch):
    from brindle.workspaces import SyncResult

    ws = worktree(db, repo, "conflicting", files={"app.py": "work\n"})
    monkeypatch.setattr(workspaces, "sync_with_base", lambda ws: SyncResult("conflict", conflicts=["app.py"]))
    pipeline.merge(db, None, ws)
    [event] = bus.tail(db, kinds=("conflict",))
    assert event["workspace_id"] == ws.id and event["payload"]["files"] == ["app.py"]


def test_drift_flag_coordinator_overlap_event(db, repo, sess, monkeypatch):
    from brindle import knowledge, tasks

    monkeypatch.setattr(knowledge, "intents", lambda *a: [
        {"status": "live", "session_root": "other", "paths": ["app.py", "other.py"], "summary": "Other work"}])
    clash = tasks.inspected_clash(db, sess, ["*.py"], caller_id="lead")
    assert clash is not None
    tasks.notify_clash(db, "lead", clash, "warned")
    [event] = bus.tail(db, kinds=("overlap",))
    assert event["root_id"] == "lead" and event["payload"]["files"] == ["app.py", "other.py"]


def test_a_session_behind_main_gets_no_pr(db, repo, sess, other):
    commit(Path(sess.path), "app.py", "session\n")
    commit(other, "app.py", "main\n", push=True)
    sh("git fetch -q origin", Path(sess.path))

    assert any(r.startswith("origin/main has 1 commit(s) sess lacks")
               for r in session_review.reasons(db, db.get_agent("lead"), sess))
    with pytest.raises(workspaces.WorkspaceError, match="not opening a PR: origin/main"):
        with gates.pr_checked(db, sess):
            pass


@pytest.mark.variant("Exhausting landing lookups must not move a busy checkout when upstream advances")
def test_landing_misses_do_not_sync_a_busy_session(db, sess, other, monkeypatch):
    before = git.head(sess.path)
    db.set_status("lead", "processing")
    db.conn.execute("INSERT INTO session_pr_landings (root_id, repo_root, branch, url, covers_sha, attempts)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    ("lead", sess.repo_root, sess.branch, "pr", before, session_sync.MAX_LANDING_LOOKUPS - 1))
    monkeypatch.setattr(workspaces, "pull_request_merge_commit", lambda *a: None)
    session_sync.resume_landing(db, "lead", sess)
    commit(other, "hot.py", "fix\n", push=True)
    session_sync.resume_landing(db, "lead", sess)
    assert git.head(sess.path) == before
    assert "lead" in session_sync.unlanded(db)


def test_sync_head_switch_during_landing_fetch(db, sess, other, monkeypatch):
    path = Path(sess.path)
    before = git.head(path)
    landed = commit(other, "hot.py", "fix\n", push=True)
    sh("git fetch -q origin main", path)  # The landing lookup already has its commit.
    db.conn.execute("INSERT INTO session_pr_landings (root_id, repo_root, branch, url, covers_sha)"
                    " VALUES (?, ?, ?, ?, ?)", ("lead", sess.repo_root, sess.branch, "pr", before))
    monkeypatch.setattr(workspaces, "pull_request_merge_commit", lambda *a: landed)
    fetch = session_sync.fetch

    def switch(*args):
        result = fetch(*args)
        if git.current_branch(path) == sess.branch:
            sh("git checkout -qb another", path)
        return result

    monkeypatch.setattr(session_sync, "fetch", switch)
    session_sync.resume_landing(db, "lead", sess)
    assert git.current_branch(path) == "another" and git.head(path) == before
    assert "lead" in session_sync.unlanded(db)


def test_a_squashed_session_pr_syncs_back_once_its_landing_is_known(db, repo, sess, other, monkeypatch):
    path, url = Path(sess.path), "https://github.com/o/r/pull/7"
    pushed = commit(path, "app.py", "v1\n")
    sh("git push -q origin sess", path)
    sh("git fetch -q origin sess && git merge -q --squash origin/sess && git commit -qm squash", other)
    sh("git push -q origin main", other)
    squash = sh("git rev-parse HEAD", other)
    main = commit(other, "hot.py", "fix\n", push=True)
    commit(path, "app.py", "v2\n")          # the session carries on editing the same line
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at) VALUES (?, ?, ?, ?, ?)",
                    ("lead", "sess", url, pushed, time.time()))
    # The forge doesn't say at first, past the point where the sync stops waiting on it.
    lookups = [None] * (session_sync.MAX_LANDING_LOOKUPS + 1) + [squash]
    monkeypatch.setattr(workspaces, "merged_pull_request", lambda u, cwd: workspaces.MergedPullRequest(None))
    monkeypatch.setattr(workspaces, "pull_request_merge_commit", lambda u, cwd: lookups.pop(0))
    monkeypatch.setattr(session_review, "MERGE_POLL_SECONDS", 0.0)

    session_review.poll_merged(db)          # merged; how it landed isn't known: nothing merged yet
    assert not contains(path, main) and session_sync.conflict(db, sess.repo_root, "sess") is None
    sh("git checkout -qb another", path)
    session_review.session(db, "lead")
    sh("git checkout -q sess", path)        # the workspace still records the other branch
    for _ in range(session_sync.MAX_LANDING_LOOKUPS + 1):
        session_review.poll_merged(db)

    assert lookups == [] and session_sync.unlanded(db) == []
    assert contains(path, main) and (path / "app.py").read_text() == "v2\n"


@pytest.mark.variant("a failure after verifying the first squash can leave HEAD partially synced")
def test_sync_leaves_head_unchanged_if_second_squash_cannot_be_verified(db, sess, monkeypatch):
    path = Path(sess.path)
    first = commit(path, "first.txt", "first\n")
    head = commit(path, "second.txt", "second\n")
    first_squash = git.out(["commit-tree", f"{first}^{{tree}}", "-p", "origin/main", "-m", "first squash"], path)
    second_squash = git.out(["commit-tree", f"{head}^{{tree}}", "-p", first_squash, "-m", "second squash"], path)
    git.run(["update-ref", "refs/remotes/origin/main", second_squash], path)
    db.conn.executemany("INSERT INTO session_squashes (repo_root, branch, squash_sha, covers_sha, recorded_at)"
                        " VALUES (?, ?, ?, ?, ?)", [(sess.repo_root, sess.branch, first_squash, first, 1),
                                                    (sess.repo_root, sess.branch, second_squash, head, 2)])
    real_run = git.run

    def unavailable_merge_tree(args, *a, **kw):
        if args == ["merge-tree", "--write-tree", f"{second_squash}^1", head]:
            return SimpleNamespace(returncode=128, stdout="", stderr="fatal: unable to write tree")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(git, "run", unavailable_merge_tree)
    with pytest.raises(git.GitError):
        session_sync._sync_locked(db, sess, "main")
    assert git.head(path) == head


def test_a_refused_fetch_tells_the_supervisor_once_until_origin_answers_again(db, repo, sess, told, tmp_path):
    origin = sh("git remote get-url origin", repo)
    fake_ssh = tmp_path / "fake-ssh"
    fake_ssh.write_text('#!/bin/sh\necho "Permission denied (publickey)." >&2\nexit 255\n')
    fake_ssh.chmod(0o755)
    sh(f"git config core.sshCommand {fake_ssh}", repo)

    def fetch_from(url: str) -> list:
        sh(f"git remote set-url origin {url}", repo)
        session_sync.fetch(str(repo), "main")
        for _ in range(2):      # the daemon's sweep, round after round
            session_sync.tell_refused_fetches(db)
        return [text for to, text in told if to == "lead"]

    [first] = fetch_from("ssh://example.invalid/x")
    assert str(repo) in first
    assert len(fetch_from(origin)) == 1
    assert len(fetch_from("ssh://example.invalid/x")) == 2


@pytest.mark.parametrize("reachable", [
    pytest.param(True, marks=pytest.mark.variant("A new session must exclude unpushed commits on local main and start at freshly fetched origin/main")),
    False,
], ids=["local-main-ahead", "origin-unreachable"])
def test_a_new_session_branch_starts_only_at_origin_main_as_just_fetched(db, repo, reachable):
    origin = sh("git rev-parse origin/main", repo)
    commit(repo, "local.py", "unpushed\n")   # local main has a commit of its own
    if not reachable:
        sh(f"git remote set-url origin {repo.parent / 'gone.git'}", repo)

    if not reachable:
        with pytest.raises(workspaces.WorkspaceError, match="couldn't fetch origin/main"):
            svc.session_worktree(db, workspaces.adopt_root(db, str(repo)))
        return
    created = svc.session_worktree(db, workspaces.adopt_root(db, str(repo)))
    assert sh("git rev-parse HEAD", Path(created.path)) == origin
