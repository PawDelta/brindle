"""Session branches and concrete file overlap in task coordination."""

import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import config, filelock, gates, git, paths, tasks
from brindle.db import Agent, Task, Workspace


@pytest.fixture(scope="module")
def session_branch_repo(tmp_path_factory):
    repo = tmp_path_factory.mktemp("session-branches")
    git.run(["init", "-q", "-b", "main"], repo)
    (repo / "base.txt").write_text("base\n")
    git.run(["add", "."], repo)
    commit = ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm"]
    git.run([*commit, "base"], repo)
    git.run(["checkout", "-qb", "session"], repo)
    (repo / "shared.py").write_text("shared\n")
    git.run(["add", "."], repo)
    git.run([*commit, "session work"], repo)
    first = git.out(["rev-parse", "HEAD"], repo).strip()
    (repo / "extra.py").write_text("extra\n")
    git.run(["add", "."], repo)
    git.run([*commit, "more session work"], repo)
    return str(repo), first, git.ref_shas(repo)


@pytest.fixture
def coordination(db, monkeypatch):
    def workspace(name, branch, base="main", repo="/repo"):
        ws = Workspace(name, repo, name, "worktree", branch, base, f"{repo}/{name}", None, "", 0)
        db.add_workspace(ws)
        return ws

    a, b, w = workspace("a", "main"), workspace("b", "session"), workspace("w", "feature", "session")
    for name, ws, parent in (("a", a, None), ("b", b, None), ("worker", w, "b")):
        db.add_agent(Agent(name, ws.id, "developer", "claude", parent, "assign" if parent else "interactive",
                           "processing", "", None, 0))
    held = Task("held", a.repo_root, "worker", "b", b.id, "developer", "holder work", "assign", 1,
                w.branch, None, tasks._dumps(["src/shared.py"]), None, "started", 0)
    db.add_task(held)
    changed = {w.id: [], a.id: []}
    monkeypatch.setattr(tasks, "_changed_files", lambda ws: changed.get(ws.id, []))
    monkeypatch.setattr(git, "ref_shas", lambda root: {})
    monkeypatch.setattr(git, "default_branch", lambda root: "main")
    monkeypatch.setattr(git, "merged_into", lambda *args, **kwargs: False)
    monkeypatch.setattr(git, "paths", lambda *args, **kwargs: [f"src/file{i}.py" for i in range(30)])
    return SimpleNamespace(a=a, b=b, w=w, held=held, changed=changed, workspace=workspace)


@pytest.mark.parametrize("warning", [
    pytest.param(None, id="routine", marks=pytest.mark.variant(
        "An ordinary Codex launch publishes its task event without sending a wake-up message")),
    pytest.param("Needs attention", id="with-warning", marks=pytest.mark.variant(
        "A launch warning must still reach the supervisor")),
])
def test_codex_queued_worker_start_only_wakes_for_launch_warning(db, coordination, monkeypatch, warning):
    c = coordination
    db.update_agent("a", provider="codex")
    queued = replace(c.held, id="queued", caller_id="a", caller_ws_id=c.a.id,
                     agent_id=None, files=None, state="pending")
    db.add_task(queued)
    launches, sent = [], []

    def delegate(db, caller, ws, *args, **kwargs):
        worker = replace(db.get_agent("worker"), id="launched", parent_id=caller.id)
        db.add_agent(worker)
        return worker, c.w

    def publish(db, kind, agent_id, **fields):
        if kind == "task.started":
            launches.append(fields["task_id"])

    monkeypatch.setattr(tasks.agents, "delegate", delegate)
    monkeypatch.setattr(tasks.agents, "send_message", lambda db, to, body, **kwargs: sent.append(body))
    monkeypatch.setattr(tasks.bus, "publish_agent", publish)
    monkeypatch.setattr(tasks, "_launch_warnings", lambda *args: [warning] if warning else [])

    assert tasks._start_if_ready(db, queued, "its dependencies", check_room=False)
    assert db.get_task(queued.id).state == "started" and launches == [queued.id]
    assert bool(sent) == bool(warning)


@pytest.mark.parametrize("launch", [
    pytest.param("ordinary", marks=pytest.mark.variant("A per-task lock must protect an ordinary launch during removal")),
    "forced", "legacy",
])
def test_removal_before_first_sweep(db, coordination, launch):
    c = coordination
    task = replace(c.held, id="lost", agent_id=None, state="pending")
    db.add_task(task)
    if launch != "ordinary":
        assert db.claim_forced_task(task.id, guarded=launch == "forced")
        path = str(db.path) + ".forced.lock"
    else:
        assert db.claim_task(task.id, guard="lost")
        path = tasks._guard_path(db, "lost")
    worker = replace(db.get_agent("worker"), id="registered")
    db.add_agent(worker, task_id=task.id)
    with pytest.raises(ValueError):
        tasks.recover_removal_starts(db, c.w)
    if launch == "legacy":
        assert db.get_task(task.id).state == "starting"
        return
    with filelock.locked(path):
        with pytest.raises(ValueError):
            tasks.recover_removal_starts(db, c.w)
        assert db.get_task(task.id).state == "starting"
    tasks.recover_removal_starts(db, c.a)
    assert db.get_task(task.id).state == "starting"
    tasks.recover_removal_starts(db, c.w)
    assert db.get_task(task.id).state == "interrupted"
    assert db.conn.execute("SELECT 1 FROM task_launches WHERE task_id=? AND agent_id=?",
                           (task.id, worker.id)).fetchone()


@pytest.fixture
def interrupted_launch(db, coordination):
    c = coordination
    task = replace(c.held, id="lost", agent_id=None, branch="lost", state="pending", files=None)
    db.add_task(replace(task, id="unlinked"))
    assert db.claim_task("unlinked", guard="gone") and db.recover_guarded_start("gone")
    db.add_task(task)
    assert db.claim_forced_task(task.id, guarded=True)
    ws = c.workspace("lost-ws", task.branch, "session")
    worker = replace(db.get_agent("worker"), id="registered", workspace_id=ws.id,
                     created_at=db.get_task(task.id).started_at)
    db.add_agent(worker, task_id=task.id)
    db.recover_forced_start()
    assert db.get_task(task.id).state == "interrupted"
    return task, ws, worker


def test_sweep_recovers_interrupted_merge_without_pending_tasks(db, interrupted_launch):
    task, ws, worker = interrupted_launch
    db.conn.execute("INSERT INTO merges (workspace_id, sha, merged_at) VALUES (?, ?, ?)",
                    (ws.id, "old", worker.created_at - 1))
    assert tasks.sweep(db) == 0
    assert db.get_task(task.id).state == "interrupted"
    db.set_merged(ws.id, "abc123")
    assert tasks.sweep(db) == 0
    merged = db.get_task(task.id)
    assert (merged.state, merged.agent_id) == ("merged", worker.id)
    assert db.get_task("unlinked").state == "interrupted"


@pytest.mark.parametrize("dependency", [
    pytest.param("task:lost", marks=pytest.mark.variant("A pinned task must resume even if its worker never linked")),
    pytest.param("registered", marks=pytest.mark.variant("An unlinked worker's id must not be judged by its branch")),
])
def test_interrupted_worker_merge_starts_pinned_dependent(
    db, coordination, monkeypatch, interrupted_launch, dependency,
):
    c = coordination
    task, ws, worker = interrupted_launch
    db.add_task(replace(task, id="next", branch="next", depends_on=tasks._dumps([dependency])))
    # The new worker's branch is still at HEAD, so ancestry alone would release next.
    monkeypatch.setattr(git, "ok", lambda args, path: args == ["merge-base", "--is-ancestor", ws.branch, "HEAD"])
    # The started worker also reused a workspace from a previous merge.
    db.conn.execute("UPDATE agents SET created_at=? WHERE id=?", (worker.created_at, c.held.agent_id))
    db.conn.execute("INSERT INTO merges (workspace_id, sha, merged_at) VALUES (?, ?, ?)",
                    (c.w.id, "old", worker.created_at - 1))

    def delegate(db, caller, caller_ws, *args, task_id, **kwargs):
        next_ws = c.workspace("next-ws", "next", "session")
        child = replace(worker, id="next-worker", workspace_id=next_ws.id)
        db.add_agent(child, task_id=task_id)
        return child, next_ws

    monkeypatch.setattr(tasks, "task_wait", lambda db, t: None)
    monkeypatch.setattr(tasks, "_claim_fair", lambda db, t: (db.claim_task(t.id), None, None))
    monkeypatch.setattr(tasks.agents, "delegate", delegate)
    monkeypatch.setattr(tasks.agents, "send_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "_launch_warnings", lambda *args: [])
    assert tasks.sweep(db) == 0
    assert db.get_task(c.held.id).state == "started"
    db.set_merged(c.w.id, "abc123")
    assert tasks.sweep(db) == 0
    assert db.get_task(c.held.id).state == "merged"
    tasks.on_merged(db, ws)
    merged = db.get_task(task.id)
    assert (merged.state, merged.agent_id) == ("merged", worker.id)
    assert db.get_task("unlinked").state == "interrupted"
    assert db.get_task("next").state == "started"


@pytest.mark.variant("An older version dispatched an interrupted task again: only the stored row shows what it reads")
def test_an_older_brindle_still_sees_an_interrupted_launch_in_flight(db, interrupted_launch):
    """Versions before 'interrupted' share this database, and read the stored row."""
    task, _, _ = interrupted_launch
    # What their repeated-assign and overlap checks look for.
    in_flight = {r["id"] for r in db.conn.execute(
        "SELECT id FROM tasks WHERE state IN ('unanswered', 'pending', 'held', 'starting')")}
    assert {task.id, "unlinked"} <= in_flight
    # Their only forced-start slot is free again, and ours too.
    assert not db.conn.execute("SELECT 1 FROM tasks WHERE state='starting' AND forced=1").fetchone()
    db.add_task(replace(task, id="next"))
    assert db.claim_forced_task("next") and db.get_task(task.id).forced


@pytest.mark.parametrize("removed", [
    pytest.param("worker", marks=pytest.mark.variant("Only the worker's row goes (brindle kill, a dropped session)")),
    pytest.param("merged", marks=pytest.mark.variant("The merge record goes with the workspace before any sweep reads it")),
    pytest.param("mid-launch", marks=pytest.mark.variant("The worker goes while its launcher still holds the claim")),
])
def test_a_removed_worker_never_strands_its_interrupted_task(db, coordination, interrupted_launch, monkeypatch, removed):
    task, ws, worker = interrupted_launch
    monkeypatch.setattr(tasks.agents, "send_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(tasks, "_start_if_ready", lambda db, t, why: started.append(t.id) or True)
    started = []
    db.update_task(task.id, files=tasks._dumps(["src/reserved.py"]))
    if removed == "mid-launch":
        task = replace(task, id="live", branch="live")
        db.add_task(task)
        assert db.claim_task(task.id, guard="live")
        worker = replace(worker, id="live-worker")
        db.add_agent(worker, task_id=task.id)
    # A worker's id names nothing once its row is gone, unless its task is settled.
    db.add_task(replace(task, id="next", branch="next", depends_on=tasks._dumps([worker.id])))
    if removed == "merged":
        db.set_merged(ws.id, "abc123")
        db.delete_workspace(ws.id)
        with pytest.raises(ValueError):   # its work is in: too late to cancel it, or what waits on it
            tasks.cancel(db, db.get_agent("b"), task.id)
    else:
        db.delete_agent(worker.id)
    if removed == "mid-launch":
        with filelock.locked(tasks._guard_path(db, "live")):
            assert tasks.sweep(db) == 1 and db.get_task(task.id).state == "starting"
            assert db.release_failed_start(task.id) == "interrupted"
        started.clear()
    tasks.sweep(db)
    assert db.get_task(task.id).state == ("merged" if removed == "merged" else "cancelled")
    assert db.get_task("next").state == ("pending" if removed == "merged" else "cancelled")
    assert started == (["next"] if removed == "merged" else [])
    if removed != "mid-launch":
        assert tasks.declared_clash(db, coordination.a, ["src/reserved.py"], "a") is None


def test_a_launcher_killed_after_its_start_leaves_no_lock_file(db, coordination, monkeypatch):
    monkeypatch.setattr(tasks, "_claim_fair", lambda db, t: (
        db.claim_task(t.id, guard=tasks._start_guard.get()), None, None))
    task = replace(coordination.held, id="quick", agent_id=None, branch="quick", state="pending", files=None)
    db.add_task(task)

    def killed(path):
        raise OSError("the launcher is gone")

    def locks():
        return list(Path(db.path).resolve().parent.glob("*.start-*.lock"))

    with monkeypatch.context() as dead:
        # What a kill leaves: the start is recorded, its lock let go, its file still there.
        dead.setattr(tasks.os, "unlink", killed)
        with tasks._guarded_claim(db, task) as (claimed, _, _):
            assert claimed
            db.update_task(task.id, agent_id="worker", state="started")
            tasks._recover_guarded_starts(db)
    assert len(locks()) == 1
    tasks.sweep(db)
    assert locks() == []
    assert db.get_task(task.id).state == "started"


def test_interrupted_repeat_dispatch_and_cancellation(db, coordination, monkeypatch):
    import asyncio

    from brindle import agents, mcp_server

    monkeypatch.setenv("BRINDLE_AGENT_ID", "a")
    monkeypatch.setattr(agents, "send_message", lambda *args, **kwargs: None)
    task = replace(coordination.held, id="lost", caller_id="a", caller_ws_id="a", agent_id=None,
                   branch="lost", state="pending", waiting="busy", files=tasks._dumps(["src/reserved.py"]))
    db.add_task(task)
    db.add_task(replace(task, id="next", branch="next", files=None, depends_on=tasks._dumps([task.id])))
    assert db.claim_forced_task(task.id, guarded=True)
    db.recover_forced_start()
    interrupted = db.get_task(task.id)
    reply = asyncio.run(mcp_server.assign("developer", task.task_text, branch=task.branch))
    assert task.id in reply and interrupted.state in reply
    assert interrupted.state in asyncio.run(mcp_server.wait_for_worker(task.id, 0))
    monkeypatch.setattr(mcp_server, "load_repo_config", lambda root: config.RepoConfig(overlap="block"))
    reply = asyncio.run(mcp_server.assign("developer", "different brief", branch="other",
                                          files=["src/reserved.py"]))
    assert task.id in reply
    assert db.get_task(task.id) == interrupted and len(db.list_tasks("/repo")) == 3

    with pytest.raises(ValueError):
        tasks.cancel(db, db.get_agent("b"), task.id)
    db.add_agent(Agent("possible", "a", "developer", "claude", "a", "assign", "unknown",
                       "", None, interrupted.started_at))
    with pytest.raises(ValueError):
        tasks.cancel(db, db.get_agent("a"), task.id)
    assert db.get_task(task.id) == interrupted and db.get_task("next").state == "pending"
    db.delete_agent("possible")
    db.update_task(task.id, agent_id="missing")
    with pytest.raises(ValueError):
        tasks.cancel(db, db.get_agent("a"), task.id)
    db.update_task(task.id, agent_id=None)
    mcp_server.cancel_task(task.id)
    assert db.get_task(task.id).state == db.get_task("next").state == "cancelled"
    assert tasks.declared_clash(db, coordination.a, ["src/reserved.py"], "a") is None


def test_session_branch_visible_without_worker_and_cached_by_heads(db, session_branch_repo, monkeypatch):
    repo, first, refs = session_branch_repo
    refs = dict(refs)
    latest = refs["refs/heads/session"]
    refs["refs/heads/session"] = first
    a = Workspace("a", repo, "a", "worktree", "main", "main", repo, None, "", 0)
    b = replace(a, id="b", name="b", branch="session")
    for ws in (a, b):
        db.add_workspace(ws)
        # Idle just now: idle for STALLED_AFTER with no process, b couldn't hold anything.
        db.add_agent(Agent(ws.id, ws.id, "supervisor", "claude", None, "interactive", "idle", "", None,
                           tasks.time.time()))
    monkeypatch.setattr(git, "ref_shas", lambda root: refs)
    monkeypatch.setattr(git, "default_branch", lambda root: "main")
    reads = []
    paths = git.paths

    def counted(args, root):
        reads.append(args)
        return paths(args, root)

    monkeypatch.setattr(git, "paths", counted)
    clash = tasks.find_clash(db, a, ["shared.py"], caller_id="a")
    assert clash is not None and clash.holder_root == "b" and clash.cross_session
    assert tasks._resolve_dependency(db, a, clash.holder, [repo])[2].id == b.id
    assert tasks.inspected_clash(db, b, ["shared.py"], caller_id="b") is None
    assert tasks.find_clash(db, a, ["extra.py"], caller_id="a") is None
    assert len([r for r in reads if r[0] == "diff"]) == 1
    refs["refs/heads/session"] = latest
    assert tasks.find_clash(db, a, ["extra.py"], caller_id="a") is not None
    refs["refs/heads/main"] = latest
    assert tasks.find_clash(db, a, ["shared.py"], caller_id="a") is None
    assert len([r for r in reads if r[0] == "diff"]) == 3
    # Attached repositories use their recorded branch, not the root's other repo.
    db.conn.execute("UPDATE workspaces SET repo_root='/elsewhere' WHERE id='b'")
    db.add_session_repo("b", "attached", repo, "session")
    refs["refs/heads/main"] = session_branch_repo[2]["refs/heads/main"]
    assert tasks.find_clash(db, a, ["shared.py"], caller_id="a").holder_root == "b"


@pytest.mark.variant("the gap behind the Nov 6 conflicts: a reported branch dropped out of the forecast just before it merged")
def test_session_branch_forecast_keeps_reported_unmerged(db, coordination, monkeypatch):
    c = coordination
    c.changed[c.a.id] = c.changed[c.w.id] = ["src/shared.py"]
    db.update_agent("worker", result="done", status="done")
    found = tasks.conflict_forecast(db, c.a, db.get_agent("a"))
    assert [(a.id, ws.id, files) for a, ws, files in found] == [("worker", "w", ["src/shared.py"])]
    monkeypatch.setattr(git, "merged_into", lambda *args, **kwargs: True)
    assert tasks.conflict_forecast(db, c.a, db.get_agent("a")) == []


@pytest.mark.variant("Review probe: merge_into=main differs from the caller's inherited session work")
def test_session_branch_overlap_uses_delegate_merge_into_base(db, coordination, monkeypatch):
    from contextlib import nullcontext

    from brindle import agents, identity_lock, pipeline, workspaces

    c = coordination
    db.update_task("held", state="merged")
    db.conn.execute("UPDATE workspaces SET branch='session-a' WHERE id='a'")
    caller_ws = db.get_workspace("a")
    refs = {"refs/heads/main": "main-head", "refs/heads/session-a": "a-merged",
            "refs/heads/session": "b-head"}
    monkeypatch.setattr(config, "load_repo_config", lambda root: config.RepoConfig(merge_into="main"))
    monkeypatch.setattr(git, "ref_shas", lambda root: refs)
    monkeypatch.setattr(git, "paths", lambda args, root:
                        [] if args[-1] == "a-merged...b-head" else ["src/shared.py"])
    monkeypatch.setattr(git, "branch_exists", lambda root, branch: f"refs/heads/{branch}" in refs)
    monkeypatch.setattr(identity_lock, "ensure_workspace", lambda *args: None)
    monkeypatch.setattr(agents, "model_problem", lambda *args: None)
    monkeypatch.setattr(agents, "_check_branch_owner", lambda *args: None)
    monkeypatch.setattr(pipeline, "branch_start_lock", lambda *args: nullcontext())
    monkeypatch.setattr(workspaces, "branch_name", lambda root, branch: branch)
    monkeypatch.setattr(workspaces, "refresh_branch", lambda db, ws: ws)

    class CreateReached(Exception):
        pass

    def create(db, path, branch, base, *, start, **kwargs):
        raise CreateReached(base, start)

    monkeypatch.setattr(workspaces, "create", create)
    # The supervisor starts from configured main, which lacks B's work;
    # sub-workers and workers in an attached session inherit A instead.
    for kind, expected_base in (("supervisor", "main"), ("worker", "session-a"), ("attached", "session-a")):
        if kind == "worker":
            db.add_agent(replace(db.get_agent("a"), id="child", parent_id="a", mode="assign"))
        elif kind == "attached":
            outside = c.workspace("outside", "main", repo="/other-repo")
            db.update_agent("a", workspace_id=outside.id)
            db.add_session_repo("a", "attached", caller_ws.repo_root, caller_ws.branch)
        caller = db.get_agent("child" if kind == "worker" else "a")
        with pytest.raises(CreateReached) as actual:
            agents.delegate(db, caller, caller_ws, "developer", "work", "assign",
                            branch="new", plan_first=False, admit=False)
        assert actual.value.args == (expected_base, expected_base)
        clash = tasks.inspected_clash(db, caller_ws, ["src/shared.py"], caller_id=caller.id)
        if kind == "supervisor":
            assert clash is not None and clash.holder == "workspace:b"
            # An absent configured branch makes delegate use this checkout's
            # HEAD; inspection must use that commit rather than invent a base.
            del refs["refs/heads/main"]
            monkeypatch.setattr(git, "out", lambda args, root: "a-merged")
            with pytest.raises(CreateReached) as fallback:
                agents.delegate(db, caller, caller_ws, "developer", "work", "assign",
                                branch="new", plan_first=False, admit=False)
            assert fallback.value.args == ("main", "HEAD")
            assert tasks.inspected_clash(db, caller_ws, ["src/shared.py"], caller_id=caller.id) is None
            refs["refs/heads/main"] = "main-head"
            # Non-isolated work stays in the caller's checkout regardless of
            # merge_into, as the real delegation path confirms.
            def spawn(db, ws, *args, **kwargs):
                raise CreateReached(ws.id, ws.branch)

            monkeypatch.setattr(agents, "spawn", spawn)
            with pytest.raises(CreateReached) as in_place:
                agents.delegate(db, caller, caller_ws, "developer", "work", "assign",
                                isolate=False, plan_first=False, admit=False)
            assert in_place.value.args == (caller_ws.id, caller_ws.branch)
            pending = replace(c.held, id="in-place", agent_id=None, caller_id=caller.id,
                              caller_ws_id=caller_ws.id, state="pending", isolate=0)
            db.add_task(pending)
            assert tasks.inspected_clash(db, caller_ws, ["src/shared.py"], caller_id=caller.id,
                                         task_id=pending.id) is None
            db.update_task(pending.id, state="cancelled")
        else:
            assert clash is None


def test_broad_glob_requires_real_shared_files(db, coordination):
    from brindle import knowledge

    c = coordination
    assert tasks.find_clash(db, c.a, ["src/**"], caller_id="a") is None
    assert tasks.find_clash(db, c.a, ["src/*.py"], caller_id="a") is None
    db.conn.execute("UPDATE tasks SET files=? WHERE id='held'", (tasks._dumps(["src/**"]),))
    assert tasks.find_clash(db, c.a, ["src/shared.py"], caller_id="a") is None
    c.changed[c.w.id] = ["src/unrelated.py", "a/b/c.tsx"]
    assert tasks.find_clash(db, c.a, ["a/*.tsx"], caller_id="a") is None
    assert tasks.find_clash(db, c.a, ["a/**"], caller_id="a").shared_files == ("a/b/c.tsx",)
    assert tasks.find_clash(db, c.a, ["src/shared.py"], caller_id="a") is None
    c.changed[c.w.id] += ["src/shared.py"]
    clash = tasks.find_clash(db, c.a, ["src/shared.py"], caller_id="a")
    assert clash.holder == "worker" and clash.shared_files == ("src/shared.py",)
    db.update_agent("worker", result="done", status="done")
    assert tasks.find_clash(db, c.a, ["app/**"], caller_id="a") is None
    assert tasks.find_clash(db, c.a, ["src/**"], caller_id="a").shared_files == (
        "src/shared.py", "src/unrelated.py")
    # Broad queued declarations and intents also need actual branch changes.
    db.conn.execute("UPDATE tasks SET state='pending', agent_id=NULL WHERE id='held'")
    knowledge.append(db, knowledge.repo_key(c.a.repo_root), knowledge.INTENT,
                     {"summary": "other session", "paths": ["src/**"]}, session="b")
    assert tasks.find_clash(db, c.a, ["src/shared.py"], caller_id="a") is None
    # Small globs still reserve concrete files at inspection, before editing.
    db.conn.execute("UPDATE tasks SET files=? WHERE id='held'", (tasks._dumps(["src/shared.py"]),))
    assert tasks.find_clash(db, c.a, ["src/shared.*"], caller_id="a").holder == "task:held"
    later = replace(c.held, id="later", agent_id=None, state="pending", files=tasks._dumps(["src/shared.*"]))
    db.add_task(later)
    assert tasks.inspected_clash(db, c.b, ["src/shared.*"], caller_id="b", task_id="held") is None
    assert tasks.inspected_clash(db, c.b, ["src/shared.*"], caller_id="b", task_id="later").holder == "task:held"


@pytest.mark.parametrize("mode", [
    "warn",
    pytest.param("block", marks=pytest.mark.variant(
        "A repeated detached launch after refusal must not send a second clash notice")),
    "queue",
])
def test_broad_glob_launch_deduplicates_and_preserves_modes(db, coordination, monkeypatch, mode):
    c = coordination
    c.changed[c.w.id] = ["src/shared.py"]
    pending = replace(c.held, id="new", agent_id=None, caller_id="a", caller_ws_id=c.a.id,
                      files=tasks._dumps(["src/**"]), state="pending", task_text="new work")
    db.add_task(pending)
    monkeypatch.setattr(config, "load_repo_config", lambda root: SimpleNamespace(overlap=mode))
    sent = []
    monkeypatch.setattr(gates, "tell", lambda db, to, text: sent.append(to))
    monkeypatch.setattr(tasks.agents, "send_message", lambda *args, **kwargs: None)
    first = tasks._launch_overlap(db, pending, c.a)
    assert first[0] is (mode == "warn")
    assert sorted(sent) == ["a", "b"]
    tasks._launch_overlap(db, db.get_task(pending.id), c.a)
    assert sorted(sent) == ["a", "b"]
    if mode == "warn":
        from brindle import mcp_server

        monkeypatch.setattr(mcp_server, "load_repo_config", config.load_repo_config)
        # The same logical task arriving through assign uses the same notice
        # identity as its detached launch, even without the same task row.
        for _ in range(2):
            reply, warning = mcp_server._route_clash(
                None, db, db.get_agent("a"), c.a, "developer", pending.task_text, "assign",
                isolate=True, branch=None, done_when=None, files=["src/shared.py"],
                depends_on=None, plan_first=None, weight=None, decision={}, why=[])
            assert reply is None and warning is not None
        assert len(sent) == 2
        c.changed[c.w.id].append("src/second.py")
        tasks._launch_overlap(db, pending, c.a)
        assert len(sent) == 4
        db.add_task(replace(pending, id="different", task_text="different work"))
        tasks._launch_overlap(db, db.get_task("different"), c.a)
        assert len(sent) == 6
        db.add_agent(replace(db.get_agent("worker"), id="second-worker"))
        db.update_task("held", agent_id="second-worker")
        tasks._launch_overlap(db, pending, c.a)
        assert len(sent) == 8
    elif mode == "block":
        assert db.get_task(pending.id).state == "cancelled"
    else:
        assert tasks._loads(db.get_task(pending.id).depends_on) == ["worker"]
        # After the worker lands, its session still holds these files until
        # the caller inherits that session. Main deliberately never advances.
        from brindle import identity_lock

        db.update_task("held", state="merged")
        db.update_task(pending.id, depends_on=None)
        db.conn.execute("UPDATE workspaces SET branch='session-a' WHERE id='a'")
        caller_ws = db.get_workspace("a")
        refs = {"refs/heads/main": "main-head", "refs/heads/session-a": "main-head",
                "refs/heads/session": "b-head"}
        monkeypatch.setattr(git, "ref_shas", lambda root: refs)
        monkeypatch.setattr(git, "paths", lambda args, root:
                            [] if args[0] == "ls-files" or args[-1] == "a-merged...b-head"
                            else ["src/shared.py"])

        def ancestry(args, root):
            if args[0] == "cat-file":
                return True
            assert args[:2] == ["merge-base", "--is-ancestor"]
            return refs["refs/heads/session-a"] == "a-merged"

        monkeypatch.setattr(git, "ok", ancestry)
        monkeypatch.setattr(identity_lock, "ensure_workspace", lambda *args: None)
        launch_config = SimpleNamespace(overlap="queue", max_weight=None, merge_into=None)
        monkeypatch.setattr(config, "load_repo_config", lambda root: launch_config)
        monkeypatch.setattr(tasks, "_claim_fair", lambda db, t: (db.claim_task(t.id), None, None))
        monkeypatch.setattr(tasks, "_launch_warnings", lambda *args: [])
        starts = []

        def delegate(db, caller, ws, *args, start=None, **kwargs):
            starts.append(start)
            worker = replace(db.get_agent("worker"), id="released", parent_id="a")
            db.add_agent(worker)
            return worker, c.w

        monkeypatch.setattr(tasks.agents, "delegate", delegate)
        assert not tasks._start_if_ready(db, db.get_task(pending.id), "worker", check_room=False)
        queued = db.get_task(pending.id)
        assert tasks._loads(queued.depends_on) == ["workspace:b"]
        assert not tasks._start_if_ready(db, queued, "workspace:b", check_room=False)
        assert starts == []

        # The holding session is locked to another sign-in: the wait goes on, never cancelled.
        monkeypatch.setattr(identity_lock, "ensure_workspace", lambda db, ws: (_ for _ in ()).throw(
            tasks.agents.AgentError("locked to another sign-in")))
        assert not tasks._start_if_ready(db, queued, "workspace:b", check_room=False)
        assert db.get_task(pending.id).state == "pending"
        refs["refs/heads/session-a"] = "a-merged"
        db.set_merged("b", "b-head")
        assert tasks.unmet_dependencies(db, caller_ws, tasks._loads(queued.depends_on), caller_id="a") == []
        assert tasks._holder_start(db, caller_ws, tasks._loads(queued.depends_on)) is None
        launch_config.overlap = "block"
        assert tasks._launch_overlap(db, queued, caller_ws) == (True, None)
        assert db.get_task(pending.id).state == "pending"
        launch_config.overlap = "queue"
        assert tasks._start_if_ready(db, queued, "workspace:b", check_room=False)
        assert db.get_task(pending.id).state == "started"
        assert starts == [None]
        # Further edits on B must still clash, even on an inherited file.
        db.update_task(pending.id, state="merged")
        refs["refs/heads/session"] = "b-next"
        assert tasks.inspected_clash(db, caller_ws, ["src/shared.py"], caller_id="a").holder == "workspace:b"


@pytest.fixture
def cross_session_wait(db, coordination, monkeypatch):
    """Session a's task on src/shared.py, which session b's unlanded branch
    holds, started through the real dispatch path (``_start_if_ready``)."""
    from brindle import identity_lock

    c = coordination
    db.update_task("held", state="merged")
    db.conn.execute("UPDATE workspaces SET branch='session-a' WHERE id='a'")
    refs = {"refs/heads/main": "cw-main", "refs/heads/session-a": "cw-main", "refs/heads/session": "cw-b"}
    monkeypatch.setattr(git, "ref_shas", lambda root: refs)
    # What each head's diff touches: b synced off the file, then edited it again.
    diffs = {"cw-b": ["src/shared.py"], "cw-b-synced": [], "cw-b-new": ["src/shared.py"], "cw-c": ["src/shared.py"]}
    monkeypatch.setattr(git, "paths", lambda args, root:
                        diffs.get(args[-1].split("...")[-1], []) if args[0] == "diff" else [])
    monkeypatch.setattr(git, "ok", lambda args, root: False)   # a never inherits b's branch
    monkeypatch.setattr(identity_lock, "ensure_workspace", lambda *args: None)
    monkeypatch.setattr(config, "load_repo_config",
                        lambda root: SimpleNamespace(overlap=None, max_weight=None, merge_into=None))
    room = {"why": None}
    monkeypatch.setattr(tasks, "task_wait", lambda db, t: room["why"])
    monkeypatch.setattr(tasks, "_wait_in_background", lambda task_id: None)
    monkeypatch.setattr(tasks, "_note_long_wait", lambda *args: None)
    monkeypatch.setattr(tasks, "_claim_fair", lambda db, t: (db.claim_task(t.id), None, None))
    monkeypatch.setattr(tasks, "_launch_warnings", lambda *args: [])
    monkeypatch.setattr(tasks.agents, "send_message", lambda *args, **kwargs: None)
    told = []
    monkeypatch.setattr(gates, "tell", lambda db, to, text: told.append(to))
    starts = []

    def delegate(db, caller, ws, *args, start=None, **kwargs):
        starts.append(start)
        worker = replace(db.get_agent("worker"), id=f"started-{len(starts)}", parent_id="a")
        db.add_agent(worker)
        return worker, c.w

    monkeypatch.setattr(tasks.agents, "delegate", delegate)
    db.add_task(replace(c.held, id="new", agent_id=None, caller_id="a", caller_ws_id="a",
                        state="pending", task_text="new work"))
    assert not tasks._start_if_ready(db, db.get_task("new"), "its dependencies")
    assert tasks._loads(db.get_task("new").depends_on) == ["workspace:b"]
    # Still held on the next look, and a second identical assign leaves it in place.
    assert tasks.sweep(db) == 0
    assert tasks.room_duplicate(db, "a", "/repo", "new work", c.held.branch).id == "new"
    assert starts == [] and db.get_task("new").state == "pending"
    told.clear()
    return SimpleNamespace(refs=refs, starts=starts, told=told, room=room, coordination=c)


def _land(db, branch="session"):
    """b's PR from ``branch`` merged, at the commit b's branch had when queued."""
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at, merged_at)"
                    " VALUES ('b', ?, ?, 'cw-b', 0, ?)", (branch, f"u-{branch}", tasks.time.time()))


@pytest.mark.parametrize("event", [
    "landed",
    pytest.param("outside-push", marks=pytest.mark.variant("dispatch releases an overlap at a newer landed commit")),
    pytest.param("synced", marks=pytest.mark.variant(
        "b's own sync moves its head off the files while a never inherits it: the landing seen "
        "from git when gh's merge record is missing; the queue row above reaches it only via a's inheritance")),
])
def test_cross_session_wait_released_when_other_session_lands(db, cross_session_wait, event, monkeypatch):
    w = cross_session_wait
    if event == "outside-push":
        _land(db)
        # The holder's checkout is at the externally pushed landing. Comparing
        # it with the old push would count the just-landed overlap again.
        db.conn.execute("INSERT INTO session_pr_merge_heads (root_id, branch, url, forge_head_sha, landed_sha)"
                        " VALUES ('b', 'session', 'u-session', 'cw-b-new', 'cw-b-new')")
        w.refs["refs/heads/session"] = "cw-b-new"
        assert tasks.sweep(db) == 1
        assert db.get_task("new").state == "started" and len(w.starts) == 1
        return
    if event == "landed":   # b's PR merged on main; its branch hasn't synced yet
        _land(db, "unrelated")   # a PR from another of b's branches releases nothing
        assert tasks.sweep(db) == 0
        # Session c, which never landed, holds the file too: b's landing doesn't hide it.
        w.coordination.workspace("c", "session-c")
        db.add_agent(Agent("c", "c", "developer", "claude", None, "interactive", "processing", "", None, 0))
        w.refs["refs/heads/session-c"] = "cw-c"
        from brindle import workspaces
        from brindle.daemon import session_review

        url = "https://github.com/o/r/pull/7"
        db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                        " VALUES ('b', 'session', ?, 'cw-b', 0)", (url,))
        monkeypatch.setattr(workspaces, "merged_pull_request", lambda *a: workspaces.MergedPullRequest("forge-head"))
        monkeypatch.setattr(session_review, "_sync_after_merge", lambda *a: None)
        session_review.poll_merged(db)  # Also dispatches tasks against the recorded landing.
        assert tasks.sweep(db) == 0
        assert tasks._loads(db.get_task("new").depends_on) == ["workspace:c"] and w.starts == []
        assert sorted(w.told) == ["a", "c"]   # the new wait's supervisors
        w.told.clear()
        w.refs["refs/heads/session-c"] = "cw-c-synced"
    else:   # b synced main back in: its branch no longer holds the file
        w.refs["refs/heads/session"] = "cw-b-synced"
    assert tasks.sweep(db) == 1
    assert db.get_task("new").state == "started" and len(w.starts) == 1
    assert w.told == []   # a release tells nobody beyond the caller's start note


@pytest.mark.parametrize("event", ["landed", "synced"])
def test_cross_session_wait_requeues_on_new_work_after_release(db, cross_session_wait, event):
    w = cross_session_wait
    if event == "landed":
        _land(db)
        w.refs["refs/heads/session"] = "cw-b-new"   # b edits the file again before the queue sees the landing
    else:
        w.refs["refs/heads/session"] = "cw-b-synced"
    w.room["why"] = "machine busy"   # released, but no room to start yet
    assert tasks.sweep(db) == 0
    assert tasks._loads(db.get_task("new").depends_on) == []
    w.refs["refs/heads/session"] = "cw-b-new"   # b edits the file again before there's room
    w.room["why"] = None
    assert tasks.sweep(db) == 0
    assert tasks._loads(db.get_task("new").depends_on) == ["workspace:b"] and w.starts == []


def test_cross_session_wait_falls_back_after_drift_limit(db, cross_session_wait):
    w = cross_session_wait
    db.conn.execute("UPDATE task_notes SET noted = noted - ? WHERE task_id = 'new'",
                    (tasks.CROSS_SESSION_WAIT_LIMIT + 1,))
    assert tasks.sweep(db) == 1
    assert db.get_task("new").state == "started"
    assert sorted(w.told) == ["a", "b"]   # both supervisors, not the Inbox


@pytest.mark.parametrize(("case", "starts_at"), [
    # A squash merge leaves the worker's own commit out of the base's history.
    pytest.param("squash", "main", marks=pytest.mark.variant(
        "a squash-merged dependency leaves its worker tip outside the base branch history")),
    pytest.param("merge_into", "integration", marks=pytest.mark.variant(
        "the dependency landed on the configured base, which the supervisor's own branch lacks")),
    # The supervisor's checkout moves to a branch without the dependency as the start is under way.
    ("switched", "feat-dep"),
])
def test_queued_task_starts_where_its_merged_dependency_is(db, repo, monkeypatch, case, starts_at):
    """Real git through the real dispatch, up to the worker's launch."""
    from brindle import agents, workspaces
    from test_merge_order import fake_spawn

    monkeypatch.setattr(agents, "spawn", fake_spawn)
    base = "integration" if case == "merge_into" else "main"
    (repo / ".brindle").mkdir()
    (repo / ".brindle" / "config.json").write_text(json.dumps({"merge_into": base} if case == "merge_into" else {}))
    if case == "merge_into":
        git.run(["worktree", "add", "-q", "-b", base, str(repo.parent / base)], repo)
    git.run(["branch", "other"], repo)
    root = workspaces.adopt_root(db, str(repo))
    dep_ws = workspaces.create(db, str(repo), "feat-dep", base, fetch=False, start=base, run_setup=False).workspace
    for name, ws, parent in (("boss", root, None), ("dep", dep_ws, "boss")):
        db.add_agent(Agent(name, ws.id, "developer", "claude", parent, "assign" if parent else "interactive",
                           "processing", "", None, 0))
    db.add_task(Task("dep-task", root.repo_root, "dep", "boss", root.id, "developer", "dependency", "assign", 1,
                     dep_ws.branch, None, None, None, "started", 0))
    queued = tasks.enqueue(db, db.get_agent("boss"), root, "developer", "next", "assign", isolate=True,
                           branch="feat-next", done_when=None, files=None, depends_on=["dep"])

    (Path(dep_ws.path) / "dep.txt").write_text("dep\n")
    git.run(["add", "dep.txt"], dep_ws.path)
    git.run(["commit", "-qm", "dependency"], dep_ws.path)
    tip = git.head(dep_ws.path)
    workspaces.merge_back(db, dep_ws, squash=case == "squash", commit=tip)
    db.set_merged(dep_ws.id, tip)
    if case == "switched":
        real = agents.delegate

        def switch_first(*args, **kwargs):
            git.run(["switch", "-q", "other"], repo)
            return real(*args, **kwargs)

        monkeypatch.setattr(agents, "delegate", switch_first)
    tasks.on_merged(db, dep_ws)

    assert db.get_task(queued.id).state == "started"
    refs = git.ref_shas(repo)
    assert refs["refs/heads/feat-next"] == refs[f"refs/heads/{starts_at}"]
    assert git.out(["ls-tree", "--name-only", "feat-next", "dep.txt"], repo).strip() == "dep.txt"
