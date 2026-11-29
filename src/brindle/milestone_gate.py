"""The milestone merge gate: a branch whose task serves a goal milestone
(assign's ``milestone``, kept in ``task_milestones``) runs that milestone's
check on the exact code that merges, beside the repo's checks, in
``pipeline._merge`` under the base lock. The check always runs in full:
branch scoping (``brindle.check_scope``) never narrows or skips it. A failure
blocks the merge like a failed repo check; after a clean merge the
milestone is recorded as passed at the merged commit (when that commit's
tree is the one checked, with no untracked files beside it), and the goal
moves on as ``check_milestone`` would move it (``autopilot.settle_checked``).

A milestone whose last run took over ``SLOW_SECONDS`` also runs before the
lock is taken (``early``), and runs again under it only if the session
branch (or the branch itself) moved meanwhile.

A milestone several tasks serve (an integration milestone) isn't gated on
any one of their branches until the last of them merges: its check needs
all of them in. When that last branch is in another repo than the one the
milestone's check runs in (an attached repo, ``Milestone.repo``), it can't
gate that branch: its merge starts the milestone's check in the milestone's
own checkout instead (``autopilot.check_in_background``)."""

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
    here: bool   # the check runs in the merging branch's repo: it gates this merge


@dataclass
class Outcome:
    ok: bool
    out: str
    tree: str | None   # the tree checked; None when untracked files sat beside it (nothing to record)


@dataclass
class Early:
    """A run before the lock: the check, the branch and base commits it ran at, and its outcome."""
    cmd: str
    head: str
    base: str
    outcome: Outcome


def for_branch(db: DB, ws: Workspace) -> Gate | None:
    """The milestone ``ws``'s branch completes, or None: its worker's task
    serves no milestone with a check, merges somewhere other than the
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
        if m is None or not m.check_cmd:
            continue
        if _parts_left(db, root, title, task.id):
            return None
        return Gate(root, m, _same_repo(db, root, m, ws))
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


def _home(db: DB, root: str) -> Workspace | None:
    """The session's own checkout, where ``check_milestone`` runs."""
    agent = db.get_agent(root)
    return db.get_workspace(agent.workspace_id) if agent else None


def _same_repo(db: DB, root: str, m: Milestone, ws: Workspace) -> bool:
    """Whether milestone ``m``'s check runs in ``ws``'s repo (an attached repo's
    milestone, ``m.repo``, runs in that repo's checkout)."""
    if m.repo:
        found = repos.resolve_attached(db, root, m.repo)
        repo_root = found.repo_root if found else None
    else:
        home = _home(db, root)
        repo_root = home.repo_root if home else None
    return repo_root is not None and os.path.realpath(repo_root) == os.path.realpath(ws.repo_root)


def _parts_left(db: DB, root: str, title: str, task_id: str) -> bool:
    """Whether another task of session ``root`` serving milestone ``title``, in
    any repo, is still to merge."""
    rows = db.conn.execute("SELECT task_id FROM task_milestones WHERE title=? AND task_id<>?",
                           (title, task_id)).fetchall()
    for row in rows:
        other = db.get_task(row["task_id"])
        if (other is not None and other.state not in _DONE and other.caller_id
                and autopilot.root_of(db, other.caller_id) == root):
            return True
    return False


def _run(db: DB, ws: Workspace, cfg: RepoConfig, gate: Gate) -> Outcome:
    # The merge gates refuse tracked changes; an untracked file (a fixture
    # left lying there, a check's output) doesn't merge, but the check sees it.
    clean = not git.dirty_files(ws.path)
    tree = git.out(["rev-parse", "HEAD^{tree}"], ws.path) if clean else None
    ok, out = gates.run_checked(db, ws, gate.milestone.check_cmd, workspaces.workspace_env(ws, cfg),
                                cfg.check_timeout, full=True)
    if tree is not None and (git.dirty_files(ws.path) or git.out(["rev-parse", "HEAD^{tree}"], ws.path) != tree):
        tree = None
    return Outcome(ok, out, tree)


def _base_sha(ws: Workspace) -> str:
    return git.out(["rev-parse", f"refs/heads/{ws.base_branch}"], ws.path)


def early(db: DB, ws: Workspace, gate: Gate) -> Early | None:
    """For a slow milestone check, its run before the base lock is taken, on
    the branch as it would merge now; None when it's quick, doesn't gate this
    branch, or the branch is dirty or behind its base (then this run
    wouldn't be the merged code)."""
    if not gate.here or (db.check_duration(ws.repo_root, gate.milestone.check_cmd) or 0) <= SLOW_SECONDS:
        return None
    try:
        if git.dirty_files(ws.path, tracked_only=True):
            return None
        head, base = gates.head(ws), _base_sha(ws)
        if not git.ok(["merge-base", "--is-ancestor", base, head], ws.path):
            return None
        cfg = load_repo_config(ws.repo_root, branch=ws.base_branch)
        outcome = _run(db, ws, cfg, gate)
    except (git.GitError, workspaces.WorkspaceError, ValueError):
        return None
    return Early(gate.milestone.check_cmd, head, base, outcome)


def check(db: DB, ws: Workspace, cfg: RepoConfig, gate: Gate, before: Early | None) -> Outcome:
    """The milestone's check on the branch as synced under the base lock: the
    run before the lock when neither the branch nor its base moved since,
    else a fresh full run."""
    if (before is not None and before.cmd == gate.milestone.check_cmd
            and gates.head(ws) == before.head and _base_sha(ws) == before.base):
        return before.outcome
    return _run(db, ws, cfg, gate)


def failure(ws: Workspace, gate: Gate, out: str) -> str:
    """The merge gate's problem for a failed milestone check (after "Not merged. ")."""
    m = gate.milestone
    if gates.timed_out(out):
        return (f"{gates.CHECKS_TIMED_OUT}, in {ws.branch}: milestone {m.position} ({m.title}):\n{out}\n"
                "Nothing is merged; merge again once the machine is quieter.")
    return (f"Check failed in {ws.branch}: milestone {m.position} ({m.title}) doesn't pass on the "
            f"merged code:\n{out}\nSend this to the worker to fix.")


def after_merge(db: DB, gate: Gate, outcome: Outcome | None, target: str, cfg: RepoConfig) -> tuple[str, bool]:
    """After the gated branch merged into checkout ``target``: record the
    milestone as passed at the merged commit and move the goal on, or (for a
    milestone checked in another repo) start its check there. Returns the
    sentence for the merge's reply and whether the milestone was recorded."""
    m = next((x for x in db.milestones(gate.root_id) if x.id == gate.milestone.id), None)
    ap = db.get_autopilot(gate.root_id)
    if m is None or ap is None or ap.state == "done":
        return "", False
    if not gate.here:
        home = _home(db, gate.root_id)
        if home is None:
            return "", False
        return f" Milestone {m.position} ({m.title}): {autopilot.check_in_background(db, gate.root_id, home, m.position)}", False
    sha = git.out(["rev-parse", "HEAD"], target)
    if outcome is None or outcome.tree is None or git.out(["rev-parse", "HEAD^{tree}"], target) != outcome.tree:
        return (f" Milestone {m.position} ({m.title}) passed on the branch, but not on a clean copy of "
                f"exactly what merged: call check_milestone to record it."), False
    state, why = check_state(True, outcome.out, m.status == "passed" or bool(m.passed_sha or m.ever_passed))
    newly = m.status != "passed" and m.passed_sha != sha
    db.record_check(m.id, True, outcome.out, sha, state=state, state_why=why)
    head = None if git.dirty_files(target) else sha
    complete = all(x.status == "passed" and x.checked_sha == sha for x in db.milestones(gate.root_id))
    _ms, done, audit, ap = autopilot.settle_checked(db, gate.root_id, cfg, head, newly_passed=newly,
                                                    position=m.position, done=complete)
    text = f" Milestone {m.position} ({m.title}) passed on the merged code at {sha[:8]}."
    if done and audit is None:
        text += " " + autopilot.GOAL_REACHED
    elif done:
        text += " " + autopilot.AUDIT_HOLD[audit].format(note=(ap.note if ap else None) or "")
    return text, True
