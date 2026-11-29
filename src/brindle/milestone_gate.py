"""The milestone merge gate: a branch whose task serves a goal milestone
(assign's ``milestone``, kept in ``task_milestones``) runs that milestone's
check on the exact code that merges, beside the repo's checks, in
``pipeline._merge`` under the base lock. The check always runs in full:
branch scoping (``brindle.check_scope``) never narrows or skips it. A failure
blocks the merge like a failed repo check; after a clean merge the
milestone is recorded as passed at the merged commit, so no re-run is needed.

A milestone whose last run took over ``SLOW_SECONDS`` also runs before the
lock is taken (``early``), and runs again under it only if the session
branch (or the branch itself) moved meanwhile.

A milestone several tasks serve (an integration milestone) isn't gated on
any one of their branches until the last of them merges: its check needs
all of them in."""

from __future__ import annotations

import os
from dataclasses import dataclass

from brindle import autopilot, gates, git, repos, workspaces
from brindle.config import RepoConfig, load_repo_config
from brindle.db import DB, Milestone, Workspace, check_state

SLOW_SECONDS = 60.0
_WORKER_MODES = ("handoff", "handoff_detached", "assign")
_DONE = ("merged", "cancelled")   # task states of an integration milestone's parts that wait no more


@dataclass
class Gate:
    root_id: str
    milestone: Milestone


@dataclass
class Early:
    """A run before the lock: the check, the branch and base commits it ran at, and its outcome."""
    cmd: str
    head: str
    base: str
    ok: bool
    out: str


def for_branch(db: DB, ws: Workspace) -> Gate | None:
    """The milestone ``ws``'s branch must pass to merge, or None: its worker's
    task serves no milestone with a check, merges somewhere other than the
    checkout the task was assigned from, or serves an integration milestone
    with other parts still to merge."""
    workers = {a.id for a in db.list_agents(ws.id) if a.mode in _WORKER_MODES}
    if not workers or not ws.base_branch:
        return None
    for task in db.list_tasks(ws.repo_root):
        if task.agent_id not in workers or not task.caller_id:
            continue
        title = db.task_milestone(task.id)
        if not title or not _lands_in_caller(db, ws, task.caller_ws_id):
            continue
        root = autopilot.root_of(db, task.caller_id)
        m = next((m for m in db.milestones(root) if m.title == title), None)
        if m is None or not m.check_cmd or not _same_repo(db, root, m, ws):
            continue
        if _parts_left(db, root, title, task.id):
            return None
        return Gate(root, m)
    return None


def _lands_in_caller(db: DB, ws: Workspace, caller_ws_id: str) -> bool:
    caller = db.get_workspace(caller_ws_id)
    if caller is None:
        return False
    try:
        target = git.worktree_for_branch(ws.repo_root, ws.base_branch)
    except git.GitError:
        return False
    return bool(target) and os.path.realpath(target) == os.path.realpath(caller.path)


def _same_repo(db: DB, root: str, m: Milestone, ws: Workspace) -> bool:
    """Whether milestone ``m``'s check runs in ``ws``'s repo (an attached repo's
    milestone, ``m.repo``, runs in that repo's checkout)."""
    if m.repo:
        found = repos.resolve_attached(db, root, m.repo)
        return found is not None and os.path.realpath(found.repo_root) == os.path.realpath(ws.repo_root)
    agent = db.get_agent(root)
    home = db.get_workspace(agent.workspace_id) if agent else None
    return home is not None and os.path.realpath(home.repo_root) == os.path.realpath(ws.repo_root)


def _parts_left(db: DB, root: str, title: str, task_id: str) -> bool:
    """Whether another task of session ``root`` serving milestone ``title`` is still to merge."""
    rows = db.conn.execute("SELECT task_id FROM task_milestones WHERE title=? AND task_id<>?",
                           (title, task_id)).fetchall()
    for row in rows:
        other = db.get_task(row["task_id"])
        if (other is not None and other.state not in _DONE and other.caller_id
                and autopilot.root_of(db, other.caller_id) == root):
            return True
    return False


def _run(db: DB, ws: Workspace, cfg: RepoConfig, gate: Gate) -> tuple[bool, str]:
    return gates.run_checked(db, ws, gate.milestone.check_cmd, workspaces.workspace_env(ws, cfg),
                             cfg.check_timeout, full=True)


def _base_sha(ws: Workspace) -> str:
    return git.out(["rev-parse", f"refs/heads/{ws.base_branch}"], ws.path)


def early(db: DB, ws: Workspace, gate: Gate) -> Early | None:
    """For a slow milestone check, its run before the base lock is taken, on
    the branch as it would merge now; None when it's quick, or the branch is
    dirty or behind its base (then this run wouldn't be the merged code)."""
    if (db.check_duration(ws.repo_root, gate.milestone.check_cmd) or 0) <= SLOW_SECONDS:
        return None
    try:
        if git.dirty_files(ws.path, tracked_only=True):
            return None
        head, base = gates.head(ws), _base_sha(ws)
        if not git.ok(["merge-base", "--is-ancestor", base, head], ws.path):
            return None
        cfg = load_repo_config(ws.repo_root, branch=ws.base_branch)
        ok, out = _run(db, ws, cfg, gate)
    except (git.GitError, workspaces.WorkspaceError, ValueError):
        return None
    return Early(gate.milestone.check_cmd, head, base, ok, out)


def check(db: DB, ws: Workspace, cfg: RepoConfig, gate: Gate, before: Early | None) -> tuple[bool, str]:
    """The milestone's check on the branch as synced under the base lock: the
    run before the lock when neither the branch nor its base moved since,
    else a fresh full run."""
    if (before is not None and before.cmd == gate.milestone.check_cmd
            and gates.head(ws) == before.head and _base_sha(ws) == before.base):
        return before.ok, before.out
    return _run(db, ws, cfg, gate)


def failure(ws: Workspace, gate: Gate, out: str) -> str:
    """The merge gate's problem for a failed milestone check (after "Not merged. ")."""
    m = gate.milestone
    if gates.timed_out(out):
        return (f"{gates.CHECKS_TIMED_OUT}, in {ws.branch}: milestone {m.position} ({m.title}):\n{out}\n"
                "Nothing is merged; merge again once the machine is quieter.")
    return (f"Check failed in {ws.branch}: milestone {m.position} ({m.title}) doesn't pass on the "
            f"merged code:\n{out}\nSend this to the worker to fix.")


def record(db: DB, gate: Gate, out: str, target: str) -> str:
    """Record the milestone as passed at the merged commit in checkout
    ``target``; returns that commit."""
    sha = git.out(["rev-parse", "HEAD"], target)
    m = next((x for x in db.milestones(gate.root_id) if x.id == gate.milestone.id), gate.milestone)
    state, why = check_state(True, out, m.status == "passed" or bool(m.passed_sha or m.ever_passed))
    db.record_check(m.id, True, out, sha, state=state, state_why=why)
    return sha
