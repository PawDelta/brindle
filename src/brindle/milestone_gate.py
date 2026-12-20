"""The milestone merge gate: a branch whose task serves a goal milestone
(assign's ``milestone``, kept in ``task_milestones``) runs that milestone's
check on the exact code that merges, beside the repo's checks, in
``pipeline._merge`` under the base lock. The check always runs in full:
branch scoping (``brindle.check_scope``) never narrows or skips it. A failure
blocks the merge like a failed repo check; after a clean merge the
milestone is recorded as passed at the merged commit (when that commit's
tree is the one checked, allowing untracked Python bytecode caches), and the goal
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

import json
import os
from dataclasses import asdict, dataclass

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
    here: bool       # the check runs in the merging branch's repo: it gates this merge
    task_id: str = ""
    waiting: bool = False   # other parts of this integration milestone are still to merge
    after_push: str | None = None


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
    """The milestone ``ws``'s branch serves, or None: its worker's task serves
    no milestone with a check, or merges somewhere other than the checkout
    the task was assigned from. ``waiting`` when other parts of it are still
    to merge (then it gates nothing, ``reconcile`` runs after the merge)."""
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
        with db.snapshot():
            m = next((m for m in db.milestones(root) if m.title == title), None)
            if m is None:
                continue
            target = autopilot.push_target(db, m)
        return Gate(root, m, bool(m.check_cmd) and not target and _same_repo(db, root, m, ws), task.id,
                    _parts_left(db, root, title, task.id), target)
    return None


def untracked(ws: Workspace) -> str | None:
    """Why the milestone gate can't check ``ws`` as it would merge: files
    beside the commit (the gates refuse tracked changes; these are untracked
    and not ignored) that the check would see and the merge wouldn't carry."""
    # Ignored files aren't listed: every repo check runs with them too (they hold the setup, .venv and the like).
    files = git.dirty_files(ws.path, ignore_python_bytecode=True)
    if not files:
        return None
    shown = ", ".join(files[:8]) + (" ..." if len(files) > 8 else "")
    return (f"{ws.branch} has untracked files ({shown}) that its milestone check would see but the "
            "merge wouldn't carry. Commit or delete them, then merge again.")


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
    clean = not git.dirty_files(ws.path, ignore_python_bytecode=True)
    tree = git.out(["rev-parse", "HEAD^{tree}"], ws.path) if clean else None
    ok, out = gates.run_checked(db, ws, gate.milestone.check_cmd, workspaces.workspace_env(ws, cfg),
                                cfg.check_timeout, full=True)
    if tree is not None and (git.dirty_files(ws.path, ignore_python_bytecode=True)
                             or git.out(["rev-parse", "HEAD^{tree}"], ws.path) != tree):
        tree = None
    return Outcome(ok, out, tree)


def _base_sha(ws: Workspace) -> str:
    return git.out(["rev-parse", f"refs/heads/{ws.base_branch}"], ws.path)


def early(db: DB, ws: Workspace, gate: Gate) -> Early | None:
    """For a slow milestone check, its run before the base lock is taken, on
    the branch as it would merge now; None when it's quick, doesn't gate this
    branch, or the branch is dirty or behind its base (then this run
    wouldn't be the merged code)."""
    if (not gate.here or gate.waiting
            or (db.check_duration(ws.repo_root, gate.milestone.check_cmd) or 0) <= SLOW_SECONDS):
        return None
    try:
        if git.dirty_files(ws.path, ignore_python_bytecode=True):
            return None
        head, base = gates.head(ws), _base_sha(ws)
        if not git.ok(["merge-base", "--is-ancestor", base, head], ws.path):
            # Behind: a run now would test stale code and run again under the lock anyway; that run is always on the merged result.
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


def unverified(ws: Workspace, gate: Gate) -> str:
    """Why a passing milestone check still doesn't let ``ws`` merge: its
    worktree changed while the check ran (new commits, or files the check
    left behind), so the pass isn't one of exactly what would merge."""
    m = gate.milestone
    left = ", ".join(git.dirty_files(ws.path, ignore_python_bytecode=True)[:8])
    return (f"milestone {m.position} ({m.title}) passed in {ws.branch}, but its worktree changed while "
            f"the check ran{f' (it left {left})' if left else ''}, so the pass may rest on files that "
            "don't merge. Commit or delete them (or have the check clean up after itself), then merge again.")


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
    sentence for the merge's reply and whether the milestone was recorded.

    If any earlier pass needs verification, the merge queues the affected
    checks in touched mode, or dispatches the legacy recheck here in merge mode."""
    ap = db.get_autopilot(gate.root_id)
    home = _home(db, gate.root_id)
    if ap is None or home is None:
        return "", False
    if gate.after_push or not gate.milestone.check_cmd:
        return "", False
    m = next((x for x in db.milestones(gate.root_id) if x.id == gate.milestone.id), None)
    if m is None or ap.state == "done":
        return "", False
    if not gate.here:
        return f" Milestone {m.position} ({m.title}): {_dispatch(db, gate, home)}", False
    sha = git.out(["rev-parse", "HEAD"], target)
    if outcome is None or outcome.tree is None or git.out(["rev-parse", "HEAD^{tree}"], target) != outcome.tree:
        return (f" Milestone {m.position} ({m.title}) passed on the branch, but not on a clean copy of "
                f"exactly what merged: call check_milestone to record it."), False
    state, why = check_state(True, outcome.out, m.status == "passed" or bool(m.passed_sha or m.ever_passed))
    newly = m.status != "passed" and m.passed_sha != sha
    db.record_check(m.id, True, outcome.out, sha, state=state, state_why=why)
    text = f" Milestone {m.position} ({m.title}) passed on the merged code at {sha[:8]}."
    others = [x for x in db.milestones(gate.root_id) if x.id != m.id]
    session_cfg = autopilot.workspace_config(home, session=True)
    in_home = os.path.realpath(target) == os.path.realpath(home.path)
    # An attached repo's milestone (``repo``) ran in its own checkout: its sha says nothing of this one's.
    if in_home and all(x.status == "passed" and not x.repo and x.checked_sha == sha
                       and not autopilot.push_target(db, x) for x in others):
        head = None if git.dirty_files(target, ignore_python_bytecode=True) else sha
        _ms, done, audit, ap = autopilot.settle_checked(db, gate.root_id, session_cfg, head, newly_passed=newly,
                                                        position=m.position)
        if done and audit is None:
            text += " " + autopilot.GOAL_REACHED
        elif done:
            text += " " + autopilot.AUDIT_HOLD[audit].format(note=(ap.note if ap else None) or "")
        return text, True
    autopilot.settle_checked(db, gate.root_id, session_cfg, None, newly_passed=newly, position=m.position, done=False)
    if session_cfg.recheck == "merge" and all(x.status == "passed" for x in others):
        text += f" Every other milestone passed earlier: {_dispatch(db, gate, home)}"
    return text, True


def _dispatch(db: DB, gate: Gate, home: Workspace) -> str:
    """Start the milestone's check in the session's checkout (queued behind one under way)."""
    return autopilot.check_in_background(db, gate.root_id, home, gate.milestone.position, queue=True)


def push_milestones(db: DB, root_id: str, title: str, ws: Workspace) -> list[tuple[Milestone, str]]:
    rows = db.milestones(root_id)
    source = next((m for m in rows if m.title == title), None)
    if source is None:
        return []
    direct = autopilot.push_target(db, source)
    if direct:
        return [(source, direct)] if _same_repo(db, root_id, source, ws) else []
    result = []
    for m in rows:
        if target := autopilot.push_target(db, m):
            follows = autopilot.push_follows(db, m)
            if (follows is None or source.title in follows) and _same_repo(db, root_id, m, ws):
                result.append((m, target))
    return result


def push_baseline(db: DB, m: Milestone, target: str) -> str | None:
    try:
        if m.repo:
            attached = repos.resolve_attached(db, m.root_id, m.repo)
            checkout = repos.target_workspace(db, m.root_id, attached.repo_root) if attached else None
        else:
            checkout = _home(db, m.root_id)
        return autopilot.remote_head(checkout.path, target) if checkout else None
    except (git.GitError, workspaces.WorkspaceError):
        return None


@dataclass
class LandingIntent:
    """The gate inputs that cannot be reconstructed after Git moves the base."""

    root_id: str
    source: str
    parent: str
    worker: str
    branch: str
    squash: bool
    followers: list[tuple[int, str | None, str, str | None]]

    @classmethod
    def capture(cls, db: DB, gate: Gate, ws: Workspace, parent: str, worker: str, squash: bool) -> LandingIntent:
        baselines = {}
        followers = []
        for m, target in push_milestones(db, gate.root_id, gate.milestone.title, ws):
            key = (m.repo, target)
            if key not in baselines:
                baselines[key] = push_baseline(db, m, target)
            followers.append((m.id, m.repo, target, baselines[key]))
        return cls(gate.root_id, gate.milestone.title, parent, worker, workspaces.require_base(ws), squash, followers)

    def save(self, db: DB, ws: Workspace) -> str:
        saved = json.dumps(asdict(self))
        db.set_mark(ws.id, "landing_intent", saved)
        return saved

    def base_head(self, ws: Workspace) -> str:
        return git.out(["rev-parse", f"refs/heads/{self.branch}"], ws.repo_root)

    def record(self, db: DB, ws: Workspace, landed: str | None) -> list[tuple[Milestone, str]]:
        baselines = {(repo, target): baseline for _, repo, target, baseline in self.followers}
        with db.tx() as c:
            db.set_merged(ws.id, self.worker)
            # Goal edits can replace milestone rows while the probe or Git merge runs.
            followers = push_milestones(db, self.root_id, self.source, ws)
            for m, target in followers:
                autopilot.wait_for_push(db, m, target, landed or self.worker, baselines.get((m.repo, target)),
                                        parent=self.parent, source=self.source,
                                        unresolved_ref=None if landed else self.branch)
            ap = db.get_autopilot(self.root_id)
            if followers and ap and ap.state in ("done", "auditing"):
                db.update_autopilot(self.root_id, state="running")
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='landing_intent'", (ws.id,))
        return followers


def recover_landing(db: DB, ws: Workspace, saved: str) -> None:
    intent = LandingIntent(**json.loads(saved))
    base = intent.base_head(ws)
    if base == intent.parent:
        db.clear_mark_if(ws.id, "landing_intent", saved)
        return
    if not intent.squash:
        contains = git.run(["merge-base", "--is-ancestor", intent.worker, base], ws.repo_root, check=False)
        if contains.returncode == 1:  # a different merge moved the base before this one ran
            db.clear_mark_if(ws.id, "landing_intent", saved)
            return
        if contains.returncode:
            raise git.GitError(contains.stderr.strip())
    history = git.out_once(["rev-list", "--first-parent", "--parents", f"{intent.parent}..{base}"], ws.repo_root)
    landed = next((row[0] for line in history.splitlines()
                   if (row := line.split())[1:2] == [intent.parent]), None)
    if not landed:
        raise git.GitError(f"cannot identify the landing of {intent.worker} on {intent.branch}")
    landed_tree = git.out_once(["rev-parse", f"{landed}^{{tree}}"], ws.repo_root)
    worker_tree = git.out_once(["rev-parse", f"{intent.worker}^{{tree}}"], ws.repo_root)
    if landed_tree != worker_tree:
        if not intent.squash:
            raise git.GitError(f"cannot identify the landing of {intent.worker} on {intent.branch}")
        # A commit hook can stage other files during a squash. Compare the
        # entries the worker changed, including deletions and both sides of renames.
        names = ["diff", "--name-only", "--no-renames", "--no-ext-diff", "--ignore-submodules=none"]
        worker_paths = set(git.paths([*names, intent.parent, intent.worker], ws.repo_root))
        landed_paths = git.paths([*names, intent.parent, landed], ws.repo_root)
        if worker_paths and worker_paths.isdisjoint(landed_paths):
            db.clear_mark_if(ws.id, "landing_intent", saved)
            return
        differences = git.paths([*names, intent.worker, landed], ws.repo_root)
        if not worker_paths or not worker_paths.isdisjoint(differences):
            raise git.GitError(f"cannot identify the landing of {intent.worker} on {intent.branch}")
    intent.record(db, ws, landed)


def observe_push(db: DB, m: Milestone, target: str) -> str:
    home = _home(db, m.root_id)
    if home is None:
        return ""
    autopilot.settle_checked(db, m.root_id, autopilot.workspace_config(home, session=True), None,
                             newly_passed=False, position=m.position, done=False)
    return f" Milestone {m.position} ({m.title}): waiting for push to {target}."


def reconcile(db: DB, gate: Gate) -> str:
    """After a part of an integration milestone merged (its task now marked
    merged) without gating, because other parts were still to merge when it
    looked: if none is left now, they merged meanwhile (in another repo,
    under that repo's lock, while this one waited on its own), and the
    milestone's check starts in its checkout. Each part marks its task
    before it looks here, so of parts landing together the last to look
    always sees the rest merged."""
    if (not gate.milestone.check_cmd or gate.after_push or not gate.waiting
            or _parts_left(db, gate.root_id, gate.milestone.title, gate.task_id)):
        return ""
    home = _home(db, gate.root_id)
    ap = db.get_autopilot(gate.root_id)
    if home is None or ap is None or ap.state == "done":
        return ""
    m = gate.milestone
    return f" Milestone {m.position} ({m.title}): its last part is in: {_dispatch(db, gate, home)}"
