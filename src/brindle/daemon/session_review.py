"""A supervisor session's 'Review & open PR': whether brindle judges the
session ready for a PR, its branch's changes against the PR base with each
hunk attributed to whoever wrote it, and the PR's draft text.

Reviews are per session, never per worker. Readiness reads autopilot's own
records (milestones, the completion audit, an open question), the session's
workers and queued tasks, and the session branch. ``ReadinessWatch`` puts
``session.pr_ready`` on the bus when a session becomes ready.

Attribution walks the session branch's first-parent history since the PR
base: the commits a merge brought in belong to the worker whose branch it
merged ("Merge branch 'x'", or brindle's "Squash merge x"); a commit made
from the review sheet ("review edits: ...") is the person's ("you"), any
other direct commit the supervisor's. A hunk's added lines are blamed; its
deleted ones go to the first-parent step (a merge, for a worker's deletion)
that removed them; a change with
neither (a mode change, a binary file) takes its file's authors.

The diff is polled, so its git work is kept: a commit's diff and a merge's
commits never change, and a session's last result is reused while its
fingerprint (HEAD, the base refs, the index's mtime, read from git's files
without starting git) holds. When new commits land only their diffs run, and
only the files they touched are blamed again. Each file's blame is also kept
on disk as soon as it is found, so a restart, or a computation stopped part
way, blames only the files it hasn't yet. One computation runs per
session at a time; who asks meanwhile shares it. Who wrote what is read from
the db on every ask, so a worker's id is never stale."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from brindle import agents, autopilot, bus, gates, git, knowledge, pipeline, session_sync, spawn, status_cache, tasks, workspaces
from brindle import disk, identity_lock, paths, permission_routing, sweep_timing
from brindle.config import brindle_home, load_repo_config
from brindle.db import DB, Agent, Autopilot, Workspace
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

EDIT_MESSAGE = "review edits"       # a review edit's commit: "review edits: <path>"
MERGED_RE =re.compile(r"^Merge branch '([^']+)'")
SQUASHED_RE = re.compile(r"^Squash merge (\S+)$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BLAME_RE = re.compile(r"^([0-9a-f]{40}) \d+ (\d+)")
SUPERVISOR, YOU = "supervisor", "you"
AUDIT_REASONS = {
    "start": "the completion audit hasn't approved the session's current commit",
    "gaps": "the completion audit found gaps in the work",
    "dirty": "the completion audit can't judge uncommitted changes",
}


class NotReady(ServiceError):
    """A 409 that says what is missing, in plain words."""

    def __init__(self, reasons: list[str]):
        super().__init__("not_ready", "the session isn't ready for a PR: " + "; ".join(reasons), 409)
        self.reasons = reasons

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "reasons": self.reasons}


def session(db: DB, root_id: str) -> tuple[Agent, Workspace]:
    """The supervisor ``root_id`` and its checkout, on its current branch."""
    root = db.get_agent(root_id)
    if root is None:
        raise ServiceError("not_found", f"no session {root_id}", 404)
    if root.parent_id:
        raise ServiceError("invalid", f"{root_id} is a worker; a review covers a whole session")
    ws = db.get_workspace(root.workspace_id)
    if ws is None:
        raise ServiceError("not_found", f"session {root_id} has no checkout", 404)
    return root, workspaces.refresh_branch(db, ws)


def _only_review_edits_since(db: DB, ws: Workspace, sha: str) -> bool:
    """Every commit after ``sha`` (an ancestor of HEAD) is one the daemon
    recorded as a review edit (never judged by a commit's own message)."""
    if not git.is_ancestor(ws.path, sha, "HEAD"):
        return False
    recorded = {r["sha"] for r in db.conn.execute(
        "SELECT sha FROM review_edits WHERE workspace_id = ?", (ws.id,))}
    head = git.resolve(ws.path, "HEAD")      # by commit: the same two commits are listed once
    listed = (git.out_once(["rev-list", f"{sha}..{head[0]}"], ws.path) if head
              else git.out(["rev-list", f"{sha}..HEAD"], ws.path))
    return set(listed.split()) <= recorded


_SESSION_TREE = """
    WITH RECURSIVE tree(id) AS (
        VALUES (?)
        UNION
        SELECT a.id FROM tree JOIN agents a ON a.parent_id = tree.id
    )
"""


def _queued_count(db: DB, root_id: str) -> int:
    """Pending and held work belonging to the supervisor or any descendant."""
    return db.conn.execute(_SESSION_TREE + """
        SELECT COUNT(*) FROM tree JOIN tasks t ON t.caller_id = tree.id
        WHERE t.state IN (?, ?)
    """, (root_id, *tasks.QUEUED)).fetchone()[0]


class _ReadinessPanes:
    """One fresh snapshot per server for a read or sweep that checks live workers."""

    def __init__(self) -> None:
        self.snapshots: dict[str | None, dict[str, bool] | None] = {}

    def __call__(self, worker: Agent) -> dict[str, bool] | None:
        from brindle import tmux

        # Legacy window IDs and psmux pane IDs need the individual probe's targeting rules.
        if (isinstance(tmux.DIALECT, tmux.Psmux) or not re.fullmatch(r"%[0-9]+", worker.tmux_window)
                or not agents.runs_process(worker)):
            return None
        server = agents.server_of(worker)
        if server not in self.snapshots:
            try:
                listed = tmux.list_panes(server=server)
                self.snapshots[server] = listed if listed.outcome and listed.outcome["exit"] == 0 else None
            except (tmux.TmuxError, spawn.Busy, OSError):
                self.snapshots[server] = None
        snapshot = self.snapshots[server]
        # A worker can launch after an earlier session took this listing.
        return snapshot if snapshot is not None and worker.tmux_window in snapshot else None


def reasons(db: DB, root: Agent, ws: Workspace, *, queued_count: int | None = None,
            panes: _ReadinessPanes | None = None) -> list[str]:
    """What keeps the session from being ready for a PR; none when it is.
    Its checkout's uncommitted files come from ``status_cache.tracked_dirty``
    (git only when the checkout moved): a sweep judges a session again
    whenever one of its workers' rows changes."""
    out: list[str] = []
    ap = db.get_autopilot(root.id)
    ms = db.milestones(root.id)
    if ap is None:
        out.append("the session has no goal to judge it by")
    elif ms:
        out += [f"milestone {m.position} ({m.title}) hasn't passed its check"
                for m in ms if not autopilot.ready_to_publish(db, m)]
        if not out:
            head = None if status_cache.tracked_dirty(ws.path) else git.head(ws.path)
            if head and ap.audit_sha and _only_review_edits_since(db, ws, ap.audit_sha):
                head = ap.audit_sha     # the person's own edits don't un-audit the work
            if due := autopilot.audit_due(ap, load_repo_config(ws.repo_root), head):
                out.append(AUDIT_REASONS[due])
    elif ap.state != "done":
        # Reaching the goal clears it; "done" is what is left of it.
        out.append("the session has no goal reached yet")
    if live := autopilot.active_workers(db, root.id, pane_reader=panes if panes is not None else _ReadinessPanes()):
        out.append(f"{len(live)} worker(s) still running: {', '.join(a.id for a in live)}")
    queued = _queued_count(db, root.id) if queued_count is None else queued_count
    if queued:
        out.append(f"{queued} task(s) queued")
    out += needs_you(db, root, ap)
    if not ws.base_branch or ws.branch in ("", "HEAD"):
        out.append("the session isn't on a branch with a base to open a PR against")
    elif status_cache.tracked_dirty(ws.path):
        out.append("the session's checkout has uncommitted changes")
    elif not has_pr_target(ws):
        out.append(f"the session's branch has no commits ahead of {ws.base_branch}")
    elif (pr := current_pr(db, root.id, ws)) is not None and pr["merged_at"]:
        out.append(f"the session's PR merged and {ws.branch} has no new commits since")
    elif behind := session_sync.pr_block(ws):
        out.append(behind)
    return out


def phase_reasons(db: DB, root: Agent, ws: Workspace, phase: str, sha: str) -> list[str]:
    """What keeps brindle from landing goal phase ``phase`` at ``sha``, the
    commit its milestone checks passed on (autopilot.phase_landing); none when
    it can. Unlike ``reasons``, later phases' milestones, running workers and
    queued tasks don't count: the PR carries ``sha``, not the branch's tip."""
    ms = [m for m in db.milestones(root.id) if m.phase_name == phase]
    out = [f"milestone {m.position} ({m.title}) hasn't passed its check" for m in ms if m.status != "passed"]
    if not ms:
        out.append(f"the goal has no phase {phase!r} any more")
    if not autopilot.landing_on(db, root.id):
        out.append("phase landing is off (the repo's phase_prs setting)")
    if not ws.base_branch or ws.branch in ("", "HEAD"):
        out.append("the session isn't on a branch with a base to open a PR against")
    elif status_cache.tracked_dirty(ws.path):
        out.append("the session's checkout has uncommitted changes")
    elif not git.is_ancestor(ws.path, sha, "HEAD"):
        out.append(f"{sha[:12]}, the commit phase {phase!r} passed on, isn't on {ws.branch} any more")
    return out


def needs_you(db: DB, root: Agent, ap) -> list[str]:
    """What in the session waits on the person: the inbox's items (see
    service.inbox), for this session's agents only."""
    out = []
    tree = agents.tree(db, root.id)
    for a in tree:
        if a.status == "waiting":
            out.append(f"{a.id}'s permission request is still being decided"
                       if permission_routing.being_decided(db, a) else f"{a.id} is waiting on you at a prompt")
        elif a.status == "failed":
            out.append(f"{a.id}'s credentials need attention")
        if a.plan_state == "proposed":
            out.append(f"{a.id}'s plan is waiting for approval")
    # A worker's approved branch the pipeline couldn't merge (and that hasn't merged since).
    for ws_id in dict.fromkeys(a.workspace_id for a in tree if a.workspace_id != root.workspace_id):
        ws = db.get_workspace(ws_id)
        state = pipeline.review_state(db, ws) if ws else None
        if state and state.startswith("merge failed"):
            out.append(f"{ws.branch}: {state}")
    if ap is not None and ap.state == "blocked":
        out.append(f"the session is waiting on you: {autopilot.person_note(ap) or 'a question'}")
    if ap is not None and autopilot.proposing(ap):
        out.append("proposed checks are waiting on your answer")
    if (login := db.get_login_state(root.id)) and login.state == "auth_paused":
        out.append("the session's cloud login has expired")
    if (home := db.get_workspace(root.workspace_id)) and (stuck := session_sync.needs_you(db, home)):
        out.append(stuck)
    return out


def has_pr_target(ws: Workspace) -> bool:
    """Whether the session's branch could be opened as a PR: it is on a branch
    with a base and has changes to land (unlike ``reasons``, whatever
    only temporarily blocks a PR doesn't count)."""
    return bool(ws.base_branch) and ws.branch not in ("", "HEAD") and git.has_pr_changes(
        ws.path, git.pr_base_ref(ws.path, ws.base_branch), git.head(ws.path))


def new_since_merge(db: DB, ws: Workspace, pushed_sha: str | None,
                    forge_head_sha: str | None = None, local_head_sha: str | None = None) -> bool:
    """Whether the session's branch has commits of its own beyond its
    merged PR's head: its next PR's. What a sync brings in
    from the base (a squash of that PR included) doesn't count, nor does a
    merge that only joins its parents: git's own clean merge of them, the
    incoming side taken whole over a conflict, or the sync's ``-s ours``
    record of a squash (``session_squashes``, its tree the branch's own). A merge whose resolution adds
    anything else does. Even a fetched, unmerged commit excludes its shared
    ancestors with the session. A rewritten commit is covered if its patch
    is in the final PR or if the squash verifies its history."""
    if not (forge_head_sha or pushed_sha):
        return False
    landed_sha = pushed_sha
    if forge_head_sha:
        info = git.run(["cat-file", "--batch-check"], ws.path, input=f"{forge_head_sha}\n")
        landed_sha = local_head_sha if info.stdout.strip() == f"{forge_head_sha} missing" else forge_head_sha
    base_ref = git.base_ref(ws.path, ws.base_branch) if ws.base_branch else None
    bases = [ref for ref in (landed_sha, base_ref) if ref]
    upstream_ref = None
    if (default := session_sync.upstream(ws)) and git.remote_branch_exists(ws.path, default):
        upstream_ref = f"origin/{default}"
        bases.append(upstream_ref)
    compare_patches = bool(forge_head_sha and landed_sha == forge_head_sha and pushed_sha
                           and not git.is_ancestor(ws.path, pushed_sha, landed_sha))
    if forge_head_sha and upstream_ref and (compare_patches or not landed_sha):
        bases.extend(covers for _, covers in session_sync.verified_squashes(db, ws, upstream_ref))
    # By commit where the git files say which each name is: what git lists for the same
    # commits never changes, so a session judged on every sweep is counted once.
    shas = git.resolve(ws.path, "HEAD", *bases)
    tip, *bases = shas or ["HEAD", *bases]
    ask = git.out_once if shas else git.out
    excluded = [f"^{base}" for base in dict.fromkeys(bases)]
    non_merges = [tip, *excluded]
    if compare_patches:
        non_merges = ["--cherry-pick", "--right-only", f"{landed_sha}...{tip}",
                      *(base for base in excluded if base != f"^{landed_sha}")]
    try:
        count = int(ask(["rev-list", "--count", "--no-merges", *non_merges], ws.path))
    except git.GitError as exc:
        # Only a failed Git command can indicate a vanished commit. Spawn failures
        # (including a busy machine) must invalidate the watch's fingerprint.
        if not landed_sha or isinstance(exc, git.GitBusy) or exc.__cause__ is not None:
            raise
        verify = git.run(["rev-parse", "--verify", "--quiet", f"{landed_sha}^{{commit}}"], ws.path, check=False)
        if verify.returncode == 1:
            return False
        raise
    except ValueError as exc:
        raise git.GitError("invalid rev-list count") from exc
    if count > 0:
        return True
    # A matching intermediate commit may have been reverted. Check the final
    # forge tree and both base views: the local base can already have the
    # landed changes while the remote-tracking ref is stale.
    if (compare_patches and forge_head_sha and upstream_ref
            and (not base_ref or git.has_pr_changes(ws.path, base_ref, tip))
            and git.has_pr_changes(ws.path, upstream_ref, tip)
            and git.has_pr_changes(ws.path, forge_head_sha, tip)):
        return True
    squashes = {r["squash_sha"] for r in db.conn.execute(
        f"SELECT squash_sha FROM session_squashes WHERE {paths.sql_same('repo_root')} AND branch = ?",
        (paths.sql_arg(ws.repo_root), ws.branch))}
    return any(_merge_adds(ws, line.split(), squashes)
               for line in ask(["rev-list", "--merges", "--parents", tip, *excluded], ws.path).splitlines())


def _merge_adds(ws: Workspace, shas: list[str], squashes: set[str]) -> bool:
    """Whether the merge ``shas[0]`` (parents ``shas[1:]``) carries content of
    its own: worked out once per merge commit, which never changes (``git.once``)."""
    merge, parents = shas[0], shas[1:]
    if len(parents) != 2:
        return True
    squash = parents[1] in squashes
    return git.once(ws.path, ["merge adds", merge, str(squash)], lambda: _merge_content(ws, merge, parents, squash))


def _merge_content(ws: Workspace, merge: str, parents: list[str], squash: bool) -> bool:
    tree = git.out(["rev-parse", f"{merge}^{{tree}}"], ws.path)
    # The sync's `-s ours` record of a squash keeps the branch's tree; a squash with forge-side
    # edits is merged the plain way instead, and its resolution is judged like any other.
    if squash and tree == git.out(["rev-parse", f"{parents[0]}^{{tree}}"], ws.path):
        return False
    joined = git.run(["merge-tree", "--write-tree", *parents], ws.path, check=False)
    if joined.returncode == 0:
        return joined.stdout.split("\n", 1)[0].strip() != tree
    # Older Git parses --write-tree as the base revision and cannot resolve it.
    if joined.returncode == 128 and joined.stderr.rstrip().endswith(" --write-tree"):
        if _merge_combines_parent_changes(ws.path, merge, *parents):
            return False
    elif joined.returncode != 1:
        raise git.GitError(f"couldn't recreate merge {merge[:12]}")
    return tree != git.out(["rev-parse", f"{parents[1]}^{{tree}}"], ws.path)


def _merge_combines_parent_changes(path: str, merge: str, left: str, right: str) -> bool:
    """On Git without merge-tree --write-tree, recognize a merge of independent changes.

    From each parent, the merge must make exactly the other parent's changes
    from their common base, including paths, modes and object IDs.
    """
    common = git.run(["merge-base", "--all", left, right], path, check=False)
    bases = common.stdout.splitlines()
    if common.returncode or len(bases) != 1:
        return False
    base = bases[0]

    def changes(before: str, after: str) -> str:
        return git.out(["-c", "core.quotePath=true", "diff-tree", "--no-commit-id", "--no-renames",
                        "--no-abbrev", "-r", before, after], path)

    return changes(left, merge) == changes(base, right) and changes(right, merge) == changes(base, left)


def current_pr(db: DB, root_id: str, ws: Workspace):
    """The PR the session's branch is on (``url``, ``pushed_sha``,
    ``merged_at``): its open PR, or the one that merged until the branch has
    commits beyond it (``new_since_merge``); then None: its next PR is to be
    opened, and replaces the merged one's row when it is."""
    row = db.conn.execute("SELECT url, pushed_sha, merged_at, forge_head_sha, local_head_sha FROM session_prs"
                          " LEFT JOIN session_pr_merge_heads USING (root_id, branch, url)"
                          " WHERE root_id = ? AND branch = ? AND url IS NOT NULL", (root_id, ws.branch)).fetchone()
    if row is not None and row["merged_at"] and new_since_merge(
            db, ws, row["pushed_sha"], row["forge_head_sha"], row["local_head_sha"]):
        return None
    return row


def _pr_tracked_elsewhere(db: DB, root_id: str, url: str) -> bool:
    return db.conn.execute("SELECT 1 FROM session_prs WHERE url = ? AND root_id != ? AND merged_at IS NULL",
                           (url, root_id)).fetchone() is not None


def _has_open_session_pr(db: DB, root_id: str, branch: str | None = None) -> bool:
    """Whether the session has an open PR, on ``branch`` when given."""
    return db.conn.execute("SELECT 1 FROM session_prs WHERE root_id = ? AND url IS NOT NULL AND merged_at IS NULL"
                           " AND branch = COALESCE(?, branch)", (root_id, branch)).fetchone() is not None


def _add_adopted_pr_footer(pr: dict[str, Any], sha: str, cwd: str) -> None:
    try:
        with spawn.deadline(workspaces.PR_CHECKS_SECONDS):
            workspaces.ensure_pr_footer(pr, sha, cwd)
    except Exception:  # noqa: BLE001 - a footer failure must leave the PR tracked
        log.exception("brindle: couldn't add the footer to PR %s", pr["url"])


def adopt_head_pr(db: DB, root_id: str) -> None:
    """Record, as brindle's own Open PR does (``session_prs``), the open PR a
    supervisor made with ``gh`` on the session's exact HEAD, so the
    sidebar's PR line, its checks and its merge are followed too. Never waits
    on ``gh`` (``open_pr_for_head``); a session that has a PR already keeps it
    (a merged one only until the branch has commits beyond it)."""
    if _has_open_session_pr(db, root_id):
        return
    try:
        _, ws = session(db, root_id)
        if current_pr(db, root_id, ws) is not None:
            return
        head = status_cache.read_head(ws.path)    # a file read: this runs on every goal read
    except (ServiceError, git.GitError, workspaces.WorkspaceError, OSError):
        return
    if not head or not head_has_session_work(ws.path, ws.base_branch, head):
        return
    found = open_pr_for_head(db, head, ws.path, root_id)
    if not found:
        return
    url = found["url"]
    with _pr_lock:
        if url in _pr_closed:
            return  # An older in-flight HEAD lookup may still report the retired PR.
    with db.tx() as conn:
        if _has_open_session_pr(db, root_id) or _pr_tracked_elsewhere(db, root_id, url):
            return
        # head_ref: where the PR really lives, when that isn't the session's branch: a Push must not go to ws.branch.
        conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at) VALUES (?, ?, ?, ?, ?)"
                     " ON CONFLICT (root_id, branch) DO UPDATE SET url = excluded.url,"
                     " pushed_sha = excluded.pushed_sha, opened_at = excluded.opened_at,"
                     " merged_at = CASE WHEN url = excluded.url THEN merged_at END",
                     (root_id, ws.branch, url, head, time.time()))
        conn.execute("DELETE FROM session_pr_heads WHERE root_id = ? AND branch = ?", (root_id, ws.branch))
        # Every adopted PR is managed outside brindle (its head may be another branch or a fork): Push is refused.
        conn.execute("INSERT INTO session_pr_heads (root_id, branch, head_ref) VALUES (?, ?, ?)",
                     (root_id, ws.branch, found.get("headRefName") or ws.branch))
    _pr_pool.submit(_add_adopted_pr_footer, found, head, ws.path)
    autopilot.tell_pr_askers(db, root_id)


def goal_phase(db: DB, root_id: str, *, tree: list[Agent] | None = None) -> tuple[str, str | None]:
    """The session goal's one path: (``in_progress`` | ``in_review`` |
    ``ready_for_pr`` | ``pr_open`` | ``done``, the PR's URL or None).
    ``done`` needs brindle's own decision that the goal is reached (autopilot
    state done: the audit approved it, or goal_audit is off); passing
    milestones alone don't. A PR-backed goal is done only once its PR is
    merged: an audit-approved goal with an open PR stays ``pr_open``. A
    session with no PR to open (no base branch, or no commits ahead of it) is
    done on that decision alone; any other reached goal awaits its PR, however
    temporarily it isn't ready (dirty checkout, workers running)."""
    ap, ms = db.get_autopilot(root_id), db.milestones(root_id)
    adopt_head_pr(db, root_id)
    pr = db.conn.execute("SELECT url, branch, pushed_sha, merged_at FROM session_prs WHERE root_id = ?"
                         " AND url IS NOT NULL ORDER BY opened_at DESC LIMIT 1", (root_id,)).fetchone()
    if pr and pr["merged_at"] and pr["pushed_sha"]:
        try:     # a merged PR the branch has moved on from: its next one is on its way
            _, ws = session(db, root_id)
            if ws.branch == pr["branch"] and current_pr(db, root_id, ws) is None:
                pr = None
        except (ServiceError, git.GitError, workspaces.WorkspaceError):
            pass
    # Brindle's own decision that the goal is reached (the audit approved it, or
    # goal_audit is off): passing milestones alone aren't it.
    reached = ap is not None and ap.state == "done"
    if pr:
        return ("done" if pr["merged_at"] and reached else "pr_open"), pr["url"]
    if ap is not None and (reached or ms and all(autopilot.ready_to_publish(db, m) for m in ms)):
        try:
            root, ws = session(db, root_id)
            if not reasons(db, root, ws):
                return "ready_for_pr", None
            if reached and not has_pr_target(ws):
                return "done", None
        except (ServiceError, git.GitError, workspaces.WorkspaceError):
            pass
    phases = autopilot.milestone_phases(db, root_id, tree=tree)
    return ("in_review" if "in_review" in phases.values() else "in_progress"), None


PR_STATE_TTL = 90.0    # how long a PR's checks are believed; a failed read is believed as long
_PR_FAILED = ("CANCELLED", "ERROR", "FAILURE", "STARTUP_FAILURE", "TIMED_OUT", "ACTION_REQUIRED")
_PR_PASSED = ("SUCCESS", "NEUTRAL", "SKIPPED")
_pr_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pr-checks")
_pr_lock = threading.RLock()
_pr_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_pr_closed: set[str] = set()        # confirmed CLOSED, distinct from MERGED and an unavailable read
_pr_flights: dict[str, Future] = {}
_pr_changed: set[str] = set()      # PRs whose line changed, until refresh_pr_states announces them


def pr_state_of(url: str, payload: dict | None, *, previous: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What the sidebar's PR line says about the PR at ``url``, from ``gh pr
    view --json state,mergeable,statusCheckRollup,headRefOid``: ``{number, state, done,
    total}`` with state ``ci`` (checks still running; ``done`` of ``total``
    finished), ``failed``, ``ready`` (every check passed, no conflicts) or
    ``unknown`` (no payload, no checks yet, conflicts: never a guess at
    ready). ``conflicting`` flags a known conflict for the Inbox.
    None when the PR is no longer open."""
    found = re.search(r"/pull/(\d+)", url)
    if not found:
        return None
    if payload and payload.get("state") not in (None, "OPEN"):
        return None
    out: dict[str, Any] = {"number": int(found.group(1)), "state": "unknown", "done": 0, "total": 0}
    head = (payload or {}).get("headRefOid")
    # A status read can lose check information without observing a new commit.
    if last_head := head or (previous or {}).get("head_sha"):
        out["head_sha"] = last_head
    if not payload:
        return out
    mergeable = payload.get("mergeable")
    if mergeable == "CONFLICTING" or (
        mergeable == "UNKNOWN" and head and previous
        and previous.get("head_sha") == head and previous.get("conflicting")
    ):
        out["conflicting"] = True
    marks = []      # per check: "pass", "fail" or "wait" (a check run not completed, a status still pending)
    runs = []       # each failed check and its run: a re-run on the same head is a new run (new URL, later finish)
    for index, check in enumerate(payload.get("statusCheckRollup") or []):
        if "status" in check and check["status"] != "COMPLETED":
            marks.append("wait")
            continue
        verdict = str(check.get("conclusion") or check.get("state") or "").upper()
        marks.append("fail" if verdict in _PR_FAILED else "pass" if verdict in _PR_PASSED else "wait")
        if marks[-1] == "fail" and (name := check.get("name") or check.get("context")):
            out.setdefault("failed_checks", []).append(name)
        if marks[-1] == "fail":
            runs.append([str(check.get("name") or check.get("context") or f"#{index}"), "|".join(
                str(check.get(k) or "") for k in ("detailsUrl", "targetUrl", "completedAt", "startedAt"))])
    if runs:
        out["failed_runs"] = sorted(runs)
    out["total"] = len(marks)
    out["done"] = marks.count("pass") + marks.count("fail")
    if "fail" in marks:
        out["state"] = "failed"
    elif "wait" in marks:
        out["state"] = "ci"
    elif marks and mergeable == "MERGEABLE" and not payload.get("statusesUnknown"):
        out["state"] = "ready"
    return out


@sweep_timing.timed("read_pr_checks")
def _read_pr_state(url: str, cwd: str) -> None:
    try:
        # The pool's threads copy no context: bound the read with its own slot.
        with spawn.deadline(workspaces.PR_CHECKS_SECONDS):
            payload = workspaces.pull_request_checks(url, cwd)
        _set_pr_state(url, payload)
    except Exception:  # noqa: BLE001 - an unreadable PR is just unknown
        log.exception("brindle: couldn't read a session PR's checks")
        _set_pr_state(url, None)


def _set_pr_state(url: str, payload: dict | None) -> dict[str, Any] | None:
    with _pr_lock:
        if payload and payload.get("state") == "CLOSED":
            _pr_closed.add(url)
        else:
            _pr_closed.discard(url)
        before = _pr_cache[url][1] if url in _pr_cache else pr_state_of(url, None)
        state = pr_state_of(url, payload, previous=before)
        _pr_cache[url] = (time.monotonic(), state)
        _pr_flights.pop(url, None)
        if state != before:
            _pr_changed.add(url)
        return state


def _ask_pr_state(url: str, cwd: str) -> None:
    """Start a read of the PR's checks unless the cache is fresh or one is
    already running (decided together under the lock, so overlapping askers
    make one read between them)."""
    with _pr_lock:
        cached = _pr_cache.get(url)
        if url in _pr_flights or (cached and time.monotonic() - cached[0] < PR_STATE_TTL):
            return
        flight = _pr_pool.submit(_read_pr_state, url, cwd)
        if not flight.done():
            _pr_flights[url] = flight


def session_pr_state(db: DB, root_id: str, url: str | None) -> dict[str, Any] | None:
    """The PR line for the session's open PR at ``url``: one cached read per
    PR however many rows or clients ask (refreshed in the background once
    ``PR_STATE_TTL`` old, a failed read cached like any other, so GitHub is
    asked at most once per window). Until the first read lands: unknown.
    ``refresh_pr_states`` keeps it fresh and tells the app when it changes."""
    if not url:
        return None
    with _pr_lock:
        cached = _pr_cache.get(url)
    if cached is None or time.monotonic() - cached[0] >= PR_STATE_TTL:
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws is not None:
            _ask_pr_state(url, ws.repo_root)
            with _pr_lock:
                cached = _pr_cache.get(url)
    state = cached[1] if cached else pr_state_of(url, None)
    if state and state["state"] == "failed":
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        local = open_pr(db, root, ws) if root and ws else None
        if local and local["url"] == url:
            return {**state, "unpushed": local["unpushed"]}
    return state


PR_NONE_TTL = 10.0     # how long GitHub's "no PR is open on this HEAD" is believed
_head_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]] | None]] = {}
_head_flights: set[tuple[str, str]] = set()
_head_roots: dict[tuple[str, str], str] = {}     # the session each lookup is for
_head_changed: set[tuple[str, str]] = set()      # lookups whose answer changed, until refresh_pr_states announces


@sweep_timing.timed("read_head_pr")
def _read_head_pr(key: tuple[str, str]) -> None:
    sha, cwd = key
    started = time.monotonic()
    try:
        with spawn.deadline(workspaces.PR_CHECKS_SECONDS):
            found = workspaces.open_pull_requests_at_head(sha, cwd)
    except Exception:  # noqa: BLE001 - an unreadable answer is just no PR
        log.exception("brindle: couldn't look up the PR holding a session's HEAD")
        found = None
    with _pr_lock:
        candidates = []
        for pr in found or []:
            url = pr["url"]
            if url in _pr_closed:
                if _pr_cache.get(url, (0, None))[0] > started:
                    continue  # This lookup predates the confirmed closure.
                _pr_closed.remove(url)  # A fresh open-only search confirmed it reopened.
                _pr_cache.pop(url, None)
            candidates.append(pr)
        if found:
            found = candidates or None
        before = _head_cache[key][1] if key in _head_cache else None
        _head_cache[key] = (time.monotonic(), found)
        _head_flights.discard(key)
        if key in _head_roots and [pr["url"] for pr in found or []] != [pr["url"] for pr in before or []]:
            _head_changed.add(key)    # refresh_pr_states tells the Inbox


def note_head_pr(sha: str, cwd: str, pr: dict[str, Any]) -> None:
    """A PR brindle itself just opened on ``sha``: known at once, so the Inbox
    doesn't wait on (or trust an older "none" from) a read of GitHub."""
    with _pr_lock:
        _head_cache[(sha, cwd)] = (time.monotonic(), [pr])


def head_has_session_work(path: str, base: str | None, head: str) -> bool:
    """Whether ``head`` carries commits beyond the session's ``base``."""
    if not base:
        return True
    for ref in (base, f"origin/{base}"):
        try:
            if git.is_ancestor(path, head, ref):
                return False
        except (git.GitError, OSError):
            continue
    return True


def _available_head_pr(db: DB, root_id: str, candidates: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if candidates is None:
        return None
    with _pr_lock:
        open_candidates = [pr for pr in candidates if pr["url"] not in _pr_closed]
    return next((pr for pr in open_candidates if not _pr_tracked_elsewhere(db, root_id, pr["url"])), {})


def open_pr_for_head(db: DB, sha: str, cwd: str, root_id: str) -> dict[str, Any] | None:
    """The first available exact-head PR for this session, from a background read.

    An empty dict means no candidate is available. None means the answer is unknown.
    Callers check ``head_has_session_work`` before asking. A reviewer started on its own
    (``brindle review pr``) sits on the HEAD of the PR it reviews: that PR is never its session's."""
    if (root := db.get_agent(root_id)) and root.mode == "review":
        return {}
    key = (sha, cwd)
    with _pr_lock:
        _head_roots[key] = root_id
        cached = _head_cache.get(key)
    found = _available_head_pr(db, root_id, cached[1] if cached else None)
    with _pr_lock:
        # "No PR yet" is believed only briefly: a supervisor's ``gh pr create`` lands right after it,
        # and a 90 s-old "none" kept its card (and notification) back that long.
        ttl = PR_NONE_TTL if found == {} else PR_STATE_TTL
        if _head_cache.get(key) is cached and key not in _head_flights:
            if cached is None or time.monotonic() - cached[0] >= ttl:
                flight = _pr_pool.submit(_read_head_pr, key)
                if not flight.done():
                    _head_flights.add(key)
    return found


def head_pr_known_none(sha: str, cwd: str) -> bool:
    """Whether a completed lookup found no exact-head candidates."""
    with _pr_lock:
        cached = _head_cache.get((sha, cwd))
    return cached is not None and cached[1] == []


def recorded_open_pr_url(db: DB, root_id: str, branch: str, *, head_missed: bool) -> str | None:
    """A PR recorded on this branch can be open even when it doesn't contain local HEAD."""
    row = db.conn.execute("SELECT url, pushed_sha FROM session_prs WHERE root_id = ? AND branch = ?"
                          " AND url IS NOT NULL AND merged_at IS NULL", (root_id, branch)).fetchone()
    # Older records without a pushed commit still defer to a definitive HEAD lookup.
    if row is None or (head_missed and not row["pushed_sha"]):
        return None
    url = row["url"]
    with _pr_lock:
        cached = _pr_cache.get(url)
    return url if cached is None or cached[1] is not None else None


def _pr_open_state(db: DB, root_id: str) -> bool | None:
    """Whether the session has an open PR, or None while the answer is unknown."""
    try:
        _, ws = session(db, root_id)
        head = status_cache.read_head(ws.path)
    except (ServiceError, git.GitError, workspaces.WorkspaceError, OSError):
        return False
    if not head or not head_has_session_work(ws.path, ws.base_branch, head):
        return False
    open_pr_for_head(db, head, ws.path, root_id)
    # A refresh can finish while the lookup returns the previous answer.
    with _pr_lock:
        cached = _head_cache.get((head, ws.path))
    found = _available_head_pr(db, root_id, cached[1] if cached else None)
    if found:
        return True
    head_missed = found == {}
    if recorded_open_pr_url(db, root_id, ws.branch, head_missed=head_missed):
        return True
    return False if head_missed else None


def _reconcile_pr_merge(db: DB, row, ws: Workspace) -> bool:
    """An existing attempt excludes another submission. Reconcile a departed owner.

    A unique marker token identifies ownership without PID reuse or a time limit.
    The OS releases the marker when the owner exits. An interrupted submission's
    outcome is uncertain, so check the forge and otherwise ask the person.
    """
    url = row["url"]
    attempt = db.conn.execute("SELECT state, owner FROM session_pr_merges WHERE url = ?", (url,)).fetchone()
    if attempt is None:
        return False
    if attempt["state"] == "pushing":     # a phase landing's push (routes_actions._land_phase)
        if not (attempt["owner"] and gates.marked("session-pr-merge", attempt["owner"])):
            _reconcile_push(db, row, ws, attempt["owner"])
        return True
    if attempt["state"] != "merging" or (attempt["owner"] and gates.marked("session-pr-merge", attempt["owner"])):
        return True
    owner = uuid4().hex
    with gates.marker("session-pr-merge", owner):
        if not db.conn.execute("UPDATE session_pr_merges SET owner = ? WHERE url = ?"
                               " AND state = 'merging' AND owner IS ?", (owner, url, attempt["owner"])).rowcount:
            return True
        payload = workspaces.pull_request_checks(url, ws.repo_root)
        _set_pr_state(url, payload)
        finished = payload and payload.get("state") in ("MERGED", "CLOSED")
        error = None if finished else "The automatic PR merge was interrupted. Check the PR on GitHub before merging it."
        db.conn.execute("UPDATE session_pr_merges SET state = ?, error = ? WHERE url = ? AND owner = ?",
                        ("submitted" if finished else "failed", error, url, owner))
        bus.publish_agent(db, "session.pr_checks", row["root_id"], url=url)
    return True


INTERRUPTED_PUSH = ("A push to the PR was interrupted and its head isn't a commit brindle recorded."
                    " Check the PR on GitHub before merging it.")


def _reconcile_push(db: DB, row, ws: Workspace, departed: str | None) -> None:
    """A phase landing's push to the PR ``row`` whose owner went away: the
    merge stays blocked until the PR's head says how the push ended. Its
    intended commit (``session_pr_pushes``) on the PR: that is what the PR
    carries now (``pushed_sha``, which its merge's landing is judged by). The
    commit recorded before: it never got there. Anything else, or no head:
    the person checks the PR (a failed attempt, in the Inbox); no answer from
    GitHub: asked again next round."""
    url = row["url"]
    owner = uuid4().hex
    with gates.marker("session-pr-merge", owner):
        if not db.conn.execute("UPDATE session_pr_merges SET owner = ? WHERE url = ? AND state = 'pushing'"
                               " AND owner IS ?", (owner, url, departed)).rowcount:
            return
        intent = db.conn.execute("SELECT sha FROM session_pr_pushes WHERE url = ?", (url,)).fetchone()
        payload = workspaces.pull_request_checks(url, ws.repo_root)
        if payload is None:
            db.conn.execute("UPDATE session_pr_merges SET owner = NULL WHERE url = ? AND owner = ?", (url, owner))
            return
        head = payload.get("headRefOid")
        with db.tx() as c:
            if head and intent and head == intent["sha"]:
                c.execute("UPDATE session_prs SET pushed_sha = ? WHERE url = ? AND merged_at IS NULL", (head, url))
            if head and (intent and head == intent["sha"] or head == row["pushed_sha"]):
                c.execute("DELETE FROM session_pr_merges WHERE url = ? AND owner = ?", (url, owner))
            else:
                c.execute("UPDATE session_pr_merges SET state = 'failed', error = ? WHERE url = ? AND owner = ?",
                          (INTERRUPTED_PUSH, url, owner))
            c.execute("DELETE FROM session_pr_pushes WHERE url = ?", (url,))
    bus.publish_agent(db, "session.pr_checks", row["root_id"], url=url)


def _auto_merge_session_pr(db: DB, row, ws: Workspace) -> None:
    """Claim once across daemons; recheck both the forge and our record before acting."""
    url = row["url"]
    if _reconcile_pr_merge(db, row, ws):
        return
    with _pr_lock:
        cached = _pr_cache.get(url)
    if not cached or not cached[1] or cached[1]["state"] != "ready":
        return
    if not load_repo_config(ws.repo_root).auto_merge_session_prs:
        return
    current = ("SELECT 1 FROM session_prs WHERE root_id = ? AND branch = ? AND url = ?"
               " AND pushed_sha IS ? AND merged_at IS NULL")
    identity = (row["root_id"], row["branch"], url, row["pushed_sha"])
    owner = uuid4().hex
    with gates.marker("session-pr-merge", owner):
        if not db.conn.execute(
            f"INSERT OR IGNORE INTO session_pr_merges (url, state, owner) SELECT ?, 'merging', ? WHERE EXISTS ({current})",
            (url, owner, *identity),
        ).rowcount:
            return
        acting = False
        try:
            payload = workspaces.pull_request_checks(url, ws.repo_root)
            fresh = _set_pr_state(url, payload)
            if not payload or payload.get("state") != "OPEN" or not fresh or fresh["state"] != "ready":
                return
            head = payload.get("headRefOid")
            root = db.get_agent(row["root_id"])
            if (not head or not root or db.get_workspace(root.workspace_id) != ws
                    or not load_repo_config(ws.repo_root).auto_merge_session_prs
                    or not db.conn.execute(current, identity).fetchone()):
                return
            acting = True
            workspaces.merge_pull_request(url, ws.repo_root, head)
            db.conn.execute("UPDATE session_pr_merges SET state = 'submitted' WHERE url = ?", (url,))
        except workspaces.WorkspaceError as exc:
            db.conn.execute("UPDATE session_pr_merges SET state = 'failed', error = ? WHERE url = ?", (str(exc), url))
            bus.publish_agent(db, "session.pr_checks", row["root_id"], url=url)
        finally:
            if not acting:
                db.conn.execute("DELETE FROM session_pr_merges WHERE url = ? AND state = 'merging'", (url,))


def pr_problem(db: DB, root_id: str, url: str) -> tuple[str, str | None] | None:
    """A failed merge, or failed/conflicting PR nobody is working on, with its forge head."""
    with _pr_lock:
        cached = _pr_cache.get(url)
    if cached is not None and cached[1] is None:  # the forge knows the PR closed or merged
        return None
    if db.conn.execute("SELECT 1 FROM session_prs WHERE root_id = ? AND url = ? AND merged_at IS NOT NULL",
                       (root_id, url)).fetchone():
        return None
    state = cached[1] if cached else None
    head = state.get("head_sha") if state else None
    attempt = db.conn.execute("SELECT error FROM session_pr_merges WHERE url = ? AND state = 'failed'", (url,)).fetchone()
    if attempt:
        return (attempt["error"], head) if attempt["error"] else None
    if not state or any(a.status in ("processing", "starting") and a.dismissed_at is None
                        for a in agents.tree(db, root_id)):
        return None
    if state.get("conflicting"):
        return "The PR conflicts with its base branch.", head
    if state["state"] == "failed":
        return "The PR's CI checks failed.", head
    return None


def _notify_pr_ci_failure(db: DB, root_id: str, url: str, root: Agent, cwd: str) -> None:
    """Tell the session's supervisor that the PR's CI failed, so it fixes it
    instead of the failure only showing in the sidebar: at the first failure on
    a head, and again on that head only when a check it was told about failed
    again as a new run (a re-run that failed, even one that started and failed
    between two reads). Further checks of the same CI run failing later are
    recorded without a message. A supervisor that can't take messages now
    (paused, not running) is told on a later sweep: nothing is claimed until
    the message is queued. The cached read can be up to ``PR_STATE_TTL`` old,
    so GitHub is asked once more just before telling: a failure on a commit
    the PR no longer carries (or when GitHub can't say) is left to the next
    sweep, which reads the new head's checks."""
    with _pr_lock:
        cached = _pr_cache.get(url)
    state = cached[1] if cached else None
    head = state.get("head_sha") if state else None
    if state and state["state"] in ("ci", "ready"):
        # Checks re-ran (a re-run of a flaky job, or a new push): a failure after this is news again.
        db.conn.execute("DELETE FROM session_pr_failed_runs WHERE url = ?", (url,))
        return
    if not state or state["state"] != "failed" or not head:
        return
    told: dict[str, set[str]] = {}
    for r in db.conn.execute("SELECT check_name, run FROM session_pr_failed_runs WHERE url = ? AND head_sha = ?",
                             (url, head)):
        told.setdefault(r["check_name"], set()).add(r["run"])
    current = [(name, run) for name, run in state.get("failed_runs") or [["", ""]]]
    unseen = [(name, run) for name, run in current if run not in told.get(name, ())]
    if not unseen:
        return

    def record() -> int:
        return sum(db.conn.execute("INSERT OR IGNORE INTO session_pr_failed_runs (url, head_sha, check_name, run)"
                                   " VALUES (?, ?, ?, ?)", (url, head, name, run)).rowcount for name, run in unseen)

    if told and not any(name in told for name, _ in unseen):
        record()        # more checks of the run it was told about: no news
        return
    if not agents.is_alive(root) or identity_lock.locked_by(root.id):
        return      # the send would be refused: GitHub isn't asked for it every sweep
    now = _set_pr_state(url, workspaces.pull_request_checks(url, cwd))    # a moved head is known at once
    if not now or now["state"] != "failed" or now.get("head_sha") != head:
        return
    failed = ", ".join(state.get("failed_checks") or []) or "one or more checks"
    body = (f"CI failed on your PR {url} (commit {head[:12]}): {failed}. Find the cause"
            f" (`gh pr checks {url}`, then `gh run view <run id> --log-failed`), fix it on this"
            " session's branch (delegate it if it's more than a small fix), and push the fix to the PR."
            " If the failure isn't caused by this change (a flaky or broken runner), re-run the"
            " failed job and tell the person. If the PR has moved past this commit since, skip this.")

    try:
        agents.send_system_message_once(db, root_id, body, lambda: record() > 0)
    except agents.AgentError:
        log.info("brindle: couldn't tell %s its PR's CI failed yet", root_id)


def _notify_head_pr_ci_failures(db: DB) -> None:
    """The same for a PR a supervisor opened itself with ``gh`` that brindle
    hasn't recorded (only an autopilot goal read adopts one): found, as the
    Inbox finds it, by the session's HEAD. Reads only the HEAD lookups the
    Inbox already made (the ones behind its failed-CI card), never starts one,
    and runs no git: a lookup is only made for a HEAD with session work."""
    for row in db.conn.execute(
            "SELECT id FROM agents WHERE parent_id IS NULL AND dismissed_at IS NULL"
            " AND status NOT IN ('done', 'exited', 'failed', 'paused') AND mode != 'review'"
            " AND id NOT IN (SELECT root_id FROM session_prs WHERE url IS NOT NULL AND merged_at IS NULL)").fetchall():
        root = db.get_agent(row["id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws is None:
            continue
        try:
            head = status_cache.read_head(ws.path)    # a file read
        except (git.GitError, OSError):
            continue
        if not head:
            continue
        with _pr_lock:
            cached = _head_cache.get((head, ws.path))
        found = _available_head_pr(db, root.id, cached[1] if cached else None)
        if found:
            _ask_pr_state(found["url"], ws.repo_root)
            _notify_pr_ci_failure(db, root.id, found["url"], root, ws.repo_root)


@sweep_timing.timed("refresh_pr_states")
def refresh_pr_states(db: DB) -> None:
    """Daemon thread, every sweep: keep each open session PR's checks fresh
    and merge ready ones when enabled. Announce (``session.pr_checks``, which
    the app's goal reloads on) the ones whose line changed since it was shown."""
    for row in db.conn.execute("SELECT root_id, branch, url, pushed_sha FROM session_prs WHERE url IS NOT NULL"
                               " AND merged_at IS NULL").fetchall():
        root = db.get_agent(row["root_id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws is not None:
            _ask_pr_state(row["url"], ws.repo_root)
            with _pr_lock:
                closed = row["url"] in _pr_closed
            if closed:
                # A closed, unmerged PR cannot accept the session's next work.
                # A HEAD search alone cannot prove this: an open PR may merely
                # be behind the local branch. Only its own CLOSED result retires
                # the record that would otherwise suppress preparation forever.
                with db.tx() as c:
                    retired = c.execute("UPDATE session_prs SET url = NULL WHERE root_id = ? AND branch = ?"
                                        " AND url = ? AND merged_at IS NULL",
                                        (row["root_id"], row["branch"], row["url"])).rowcount
                    if retired:
                        c.execute("DELETE FROM session_pr_heads WHERE root_id = ? AND branch = ?",
                                  (row["root_id"], row["branch"]))
                if retired:
                    with _pr_lock:
                        for key, (read_at, candidates) in list(_head_cache.items()):
                            if candidates and any(pr["url"] == row["url"] for pr in candidates):
                                remaining = [pr for pr in candidates if pr["url"] != row["url"]]
                                if remaining:
                                    _head_cache[key] = (read_at, remaining)
                                else:
                                    del _head_cache[key]
                    bus.publish_agent(db, "session.pr_checks", row["root_id"], url=row["url"], closed=True)
                continue
            _auto_merge_session_pr(db, row, ws)
            _notify_pr_ci_failure(db, row["root_id"], row["url"], root, ws.repo_root)
    _notify_head_pr_ci_failures(db)
    with _pr_lock:
        found = {_head_roots[k] for k in _head_changed if k in _head_roots}
        _head_changed.clear()
    for root_id in found:
        bus.publish_agent(db, "session.pr_opened", root_id)    # the Inbox and goal read again
    with _pr_lock:
        changed = set(_pr_changed)
        _pr_changed.clear()
    if not changed:
        return
    for row in db.conn.execute("SELECT root_id, url FROM session_prs WHERE url IS NOT NULL").fetchall():
        if row["url"] in changed:
            bus.publish_agent(db, "session.pr_checks", row["root_id"], url=row["url"])


MERGE_POLL_SECONDS = 60.0
MERGE_CHECK_SECONDS = 3.0
# When each database's open PRs were last polled (time.monotonic). One never
# polled is due at once: monotonic counts from boot on Linux, so a 0.0 "never"
# skipped the first poll for a minute after the machine started.
_merge_polled: dict[str, float] = {}
_merge_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pr-merged")
_merge_lock = threading.Lock()
_merge_checks: dict[tuple[str, str, str, str], Future] = {}
_merge_order: dict[str, list[tuple[str, str, str, str]]] = {}


@sweep_timing.timed("poll_merged_prs")
def poll_merged(db: DB) -> None:
    """Check open PRs concurrently, with one bounded wait for the round.

    Only the daemon thread touches its DB. A check still running is shared
    by later rounds; the fixed pool bounds even a check that ignores its
    deadline. The first PR advances each round, independent of whether a
    queued check was cancelled or ran after its execution window expired.
    """
    if not _merge_lock.acquire(blocking=False):
        return
    try:
        path = str(db.path)
        now = time.monotonic()
        last = _merge_polled.get(path)
        if last is None or now - last >= MERGE_POLL_SECONDS:
            _merge_polled[path] = now
            for root_id in session_sync.unlanded(db):    # a merge whose landing an earlier round missed
                _sync_after_merge(db, root_id)
            with spawn.deadline(MERGE_CHECK_SECONDS) as limit:
                read = sweep_timing.timed("check_pr_merged")(workspaces.merged_pull_request)
                check = spawn.carry_deadline(read)
                priority = {key: n for n, key in enumerate(_merge_order.get(path, []))}
                rows = db.conn.execute("SELECT root_id, branch, url FROM session_prs"
                                       " WHERE url IS NOT NULL AND merged_at IS NULL").fetchall()
                checks = [((path, row["root_id"], row["branch"], row["url"]), row) for row in rows]
                if priority:
                    checks.sort(key=lambda item: priority.get(item[0], len(priority)))
                # Rotate by one so every PR eventually gets the first fresh
                # window, even if the gate only admits one read per round.
                if checks:
                    _merge_order[path] = [key for key, _ in checks[1:] + checks[:1]]
                for key, row in checks:
                    root = db.get_agent(row["root_id"])
                    ws = db.get_workspace(root.workspace_id) if root else None
                    if ws is not None and key not in _merge_checks:
                        _merge_checks[key] = _merge_pool.submit(check, row["url"], ws.repo_root)
                pending = [f for k, f in _merge_checks.items() if k[0] == str(db.path)]
                if pending:
                    remaining = max(0.0, limit.left())
                    wait(pending, timeout=remaining)
                for future in pending:
                    future.cancel()  # running reads stop at their deadline; queued ones never start
        for key, future in list(_merge_checks.items()):
            if key[0] != str(db.path) or not future.done():
                continue
            del _merge_checks[key]
            if future.cancelled():
                continue
            try:
                merged = future.result()
            except Exception:  # noqa: BLE001 - an unavailable PR never stops the round
                log.exception("brindle: couldn't check a session PR")
                continue
            if not merged:
                continue
            _, root_id, branch, url = key
            local_head = None
            if merged.head:
                root = db.get_agent(root_id)
                ws = db.get_workspace(root.workspace_id) if root else None
                if ws is not None and Path(ws.repo_root).is_dir():
                    try:
                        if tip := disk.tip(ws.repo_root, branch):
                            candidates = dict.fromkeys((merged.head, *merged.local_commits))
                            local_head = next((sha for sha in candidates if git.is_ancestor(ws.repo_root, sha, tip)), None)
                    except git.GitError:
                        log.exception("brindle: couldn't read the landing history of %s", branch)
                        continue
            with db.tx() as conn:
                recorded = conn.execute("UPDATE session_prs SET merged_at = ?"
                                        " WHERE root_id = ? AND branch = ? AND url = ? AND merged_at IS NULL"
                                        " RETURNING pushed_sha",
                                        (time.time(), root_id, branch, url)).fetchone()
                if recorded and merged.head:
                    landed_sha = local_head or recorded["pushed_sha"]
                    conn.execute("INSERT OR REPLACE INTO session_pr_merge_heads"
                                 " (root_id, branch, url, forge_head_sha, local_head_sha, landed_sha)"
                                 " VALUES (?, ?, ?, ?, ?, ?)",
                                 (root_id, branch, url, merged.head, local_head, landed_sha))
            if recorded:
                bus.publish_agent(db, "session.pr_merged", root_id, url=url)
                if merged.same_repo_branch == branch and merged.head:
                    _sync_after_merge(db, root_id, branch, url, merged.head)
                else:
                    _sync_after_merge(db, root_id, branch, url)
                try:   # tasks queued behind this session's work start now it has landed
                    tasks.sweep(db)
                except Exception:  # noqa: BLE001 - a queue sweep never stops the round
                    log.exception("brindle: couldn't start tasks waiting on %s", branch)
    finally:
        _merge_lock.release()


def _sync_after_merge(db: DB, root_id: str, branch: str | None = None, url: str | None = None,
                      verified_tip: str | None = None) -> None:
    """A session PR merged (``url``; none: one merged earlier whose landing
    commit wasn't known yet): note it until how it landed is known, then pull
    the default branch back into the session (brindle.session_sync)."""
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is None:
        return
    try:
        if branch is None or url is None:
            session_sync.resume_landing(db, root_id, ws)
            return
        row = db.conn.execute("SELECT CASE WHEN forge_head_sha IS NULL THEN pushed_sha ELSE landed_sha END AS landed"
                              " FROM session_prs"
                              " LEFT JOIN session_pr_merge_heads USING (root_id, branch, url)"
                              " WHERE root_id = ? AND branch = ? AND url = ?",
                              (root_id, branch, url)).fetchone()
        if row:
            # Workspace reads refresh the checked-out branch independently of the PR.
            pr_ws = replace(ws, branch=branch)
            landed = row["landed"]
            session_sync.on_pr_merged(db, root_id, pr_ws, url, landed)
            if verified_tip and verified_tip == landed and db.conn.execute(
                    "SELECT 1 FROM session_prs LEFT JOIN session_pr_heads USING (root_id, branch) "
                    "WHERE root_id=? AND branch=? AND url=? AND merged_at IS NOT NULL "
                    "AND (head_ref IS NULL OR head_ref=branch)", (root_id, branch, url)).fetchone():
                disk.delete_pushed_remote(pr_ws, landed, url)
    except Exception:  # noqa: BLE001 - one session's sync never stops the round
        log.exception("brindle: couldn't sync session %s after its PR merged", root_id)


def require_ready(db: DB, root: Agent, ws: Workspace) -> None:
    if why := reasons(db, root, ws):
        raise NotReady(why)


def open_pr(db: DB, root: Agent, ws: Workspace) -> dict[str, Any] | None:
    """The open PR the person opened for the session's branch: its ``url`` and
    ``unpushed``, how many session commits aren't on it yet (the person's
    Push sends them, POST .../pr/push; brindle pushes on its own only a
    completed phase's commit, routes_actions.land_phase_prs). A
    merged PR is none: nothing more goes onto it (the branch's next PR does)."""
    row = db.conn.execute("SELECT url, pushed_sha FROM session_prs WHERE root_id = ? AND branch = ?"
                          " AND url IS NOT NULL AND merged_at IS NULL", (root.id, ws.branch)).fetchone()
    if row is None:
        return None
    try:
        unpushed = int(git.out(["rev-list", "--count", f"{row['pushed_sha']}..HEAD"], ws.path)) if row["pushed_sha"] else 0
    except git.GitError:     # the pushed commit is gone (a rewrite): nothing to count against
        unpushed = 0
    return {"url": row["url"], "unpushed": unpushed}


# -- the diff ----------------------------------------------------------------


def _worker(db: DB, ws: Workspace, branch: str) -> dict[str, Any]:
    """Whoever's branch ``branch`` was: its worker while its workspace is
    there, else the worker that last reported on it."""
    for w in db.find_workspaces(ws.repo_root):
        if w.branch == branch and w.kind == "worktree" and (a := agents.workspace_worker(db, w)):
            return {"id": a.id, "kind": "worker", "profile": a.profile, "branch": branch}
    row = db.conn.execute(f"SELECT agent_id, profile FROM history WHERE {paths.sql_same('repo_root')}"
                          " AND branch = ? AND kind = 'worker_result' AND agent_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                          (paths.sql_arg(ws.repo_root), branch)).fetchone()
    if row:
        return {"id": row["agent_id"], "kind": "worker", "profile": row["profile"], "branch": branch}
    return {"id": branch, "kind": "worker", "profile": None, "branch": branch}


class _Lru:
    """Values by key; the least recently used go first once their total
    weight passes ``most``."""

    def __init__(self, most: int, weigh: Callable[[Any], int] = lambda value: 1) -> None:
        self.most, self.weigh, self.used = most, weigh, 0
        self.items: OrderedDict[Any, Any] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key: Any) -> Any:
        with self.lock:
            if key not in self.items:
                return None
            self.items.move_to_end(key)
            return self.items[key]

    def put(self, key: Any, value: Any) -> None:
        with self.lock:
            if key in self.items:
                self.used -= self.weigh(self.items.pop(key))
            self.items[key] = value
            self.used += self.weigh(value)
            while self.used > self.most and len(self.items) > 1:
                self.used -= self.weigh(self.items.popitem(last=False)[1])

    def clear(self) -> None:
        with self.lock:
            self.items.clear()
            self.used = 0


# Commits never change, so neither does what is kept by their shas: a diff
# between two commits (weighed by its patches' size), a merge's commits and
# a commit's files.
_DIFFS = _Lru(64 << 20, lambda files: 1 + sum(len(f[3]) for f in files))
_MERGED = _Lru(1 << 20, lambda commits: 1 + len(commits))
_TREES = _Lru(1 << 20, lambda paths: 1 + len(paths))
_RESULTS = _Lru(32)     # session id -> (its _Fingerprint, its _Facts)


@dataclass(frozen=True)
class _Facts:
    """A session diff's git side for one HEAD and base: everything but who
    its commits' authors are, which the db says on each ask."""
    path: str
    base_sha: str
    head: str
    # The first-parent history, newest first: each commit, its first parent,
    # its subject and, for a merge, each merged tip's commits.
    log: tuple[tuple[str, str, str, tuple[tuple[str, ...], ...]], ...]
    named: tuple[tuple[str, tuple[str, ...]], ...]          # each commit since the base and the files it touched
    changed: tuple[tuple[str, str | None, str, str], ...]   # _file_diffs(base_sha, head)
    deleted: dict[str, dict[int, str]]          # base path -> base line -> the commit that deleted it
    blamed: dict[str, tuple[tuple[int, ...], dict[int, str]]]   # path -> (its added lines, line -> their commit)


def _merged(ws: Workspace, first: str, tip: str) -> tuple[str, ...]:
    """The commits a merge of ``tip`` onto ``first`` brought in."""
    if (hit := _MERGED.get((first, tip))) is None:
        hit = tuple(git.out(["rev-list", f"{first}..{tip}"], ws.path).split())
        _MERGED.put((first, tip), hit)
    return hit


def _log(ws: Workspace, mb: str, head: str) -> list[tuple[str, str, str, tuple[tuple[str, ...], ...]]]:
    """``_Facts.log`` for ``mb``..``head``."""
    out = []
    for line in git.run(["log", "--first-parent", "--format=%H%x00%P%x00%s", f"{mb}..{head}"],
                        ws.path).stdout.splitlines():
        sha, parents, subject = line.split("\0", 2)
        first, *tips = parents.split()
        out.append((sha, first, subject, tuple(_merged(ws, first, tip) for tip in tips)))
    return out


def _named(ws: Workspace, mb: str, head: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Each commit since ``mb`` and the files it touched."""
    text = git.run(["-c", "core.quotePath=false", "log", "--format=%x01%H", "--name-only", f"{mb}..{head}"],
                   ws.path).stdout
    return tuple((sha, tuple(filter(None, files)))
                 for sha, *files in (chunk.split("\n") for chunk in text.split("\x01")[1:]))


def _owners(db: DB, root: Agent, ws: Workspace, facts: _Facts) -> tuple[dict[str, str], dict[str, dict]]:
    """Each commit since the base -> its author's id, and those authors."""
    people = {SUPERVISOR: {"id": SUPERVISOR, "kind": SUPERVISOR, "profile": root.profile, "branch": ws.branch},
              YOU: {"id": YOU, "kind": YOU, "profile": None, "branch": None}}
    owner: dict[str, str] = {}
    for sha, _, subject, merged in facts.log:
        m = (MERGED_RE if merged else SQUASHED_RE).match(subject)
        if m:
            who = _worker(db, ws, m.group(1))
            people.setdefault(who["id"], who)
            key = who["id"]
        else:
            key = YOU if subject.startswith(f"{EDIT_MESSAGE}: ") else SUPERVISOR
        owner[sha] = key
        for commits in merged:
            for c in commits:
                owner.setdefault(c, key)
    return owner, people


def _file_authors(facts: _Facts, owner: dict[str, str]) -> dict[str, list[str]]:
    """Path -> the authors of the commits since the base that touched it."""
    found: dict[str, list[str]] = {}
    for sha, files in facts.named:
        for f in files:
            who = owner.get(sha, SUPERVISOR)
            if who not in found.setdefault(f, []):
                found[f].append(who)
    return found


def _hunks(patch: str) -> list[dict[str, Any]]:
    """A file's hunks; ``added``: the new-side numbers of the lines each
    adds, ``deleted``: the old-side numbers of those it deletes."""
    hunks: list[dict[str, Any]] = []
    new_at = old_at = 0      # the numbers of the next line on each side
    for line in patch.split("\n"):
        if m := HUNK_RE.match(line):
            old_start, old_lines, new_start, new_lines = (int(g) if g is not None else 1 for g in m.groups())
            hunks.append({"header": line, "old_start": old_start, "old_lines": old_lines,
                          "new_start": new_start, "new_lines": new_lines, "lines": [line],
                          "added": [], "deleted": []})
            new_at, old_at = new_start, old_start
        elif hunks and line[:1] in (" ", "+", "-", "\\"):
            if line[:1] == "+":
                hunks[-1]["added"].append(new_at)
            elif line[:1] == "-":
                hunks[-1]["deleted"].append(old_at)
            new_at += line[:1] in (" ", "+")
            old_at += line[:1] in (" ", "-")
            hunks[-1]["lines"].append(line)
    return hunks


def _ranges(lines: list[int]) -> list[str]:
    """``-L`` arguments covering ``lines`` (ascending), one per run."""
    runs: list[list[int]] = []
    for n in lines:
        if runs and runs[-1][1] == n - 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return [arg for a, b in runs for arg in ("-L", f"{a},{b}")]


def _blame(ws: Workspace, mb: str, head: str, path: str, lines: list[int]) -> dict[int, str]:
    """New-side line -> the commit that wrote it, for ``lines`` of ``path`` at ``head``."""
    text = git.run(["blame", "--line-porcelain", *_ranges(lines), f"{mb}..{head}", "--", path], ws.path).stdout
    return {int(m.group(2)): m.group(1) for m in map(BLAME_RE.match, text.splitlines()) if m}


def _file_diffs(ws: Workspace, a: str, b: str, *opts: str) -> tuple[tuple[str, str | None, str, str], ...]:
    """``a``..``b`` per file: (status letter, old path if renamed, path, its
    patch). ``a`` and ``b`` are commits' shas, so what is found is kept."""
    if (hit := _DIFFS.get((a, b, opts))) is None:
        hit = tuple(_run_file_diffs(ws, a, b, *opts))
        _DIFFS.put((a, b, opts), hit)
    return hit


def _run_file_diffs(ws: Workspace, a: str, b: str, *opts: str) -> list[tuple[str, str | None, str, str]]:
    base = ["-c", "core.quotePath=false", "diff", "-M", "--no-color", "--no-ext-diff", *opts]
    names = git.run([*base, "-z", "--name-status", a, b], ws.path).stdout.split("\0")
    patches = re.split(r"^(?=diff --git )", git.run([*base, "--src-prefix=a/", "--dst-prefix=b/", "--patch", a, b],
                                                     ws.path).stdout, flags=re.M)[1:]
    out, i = [], 0
    for patch in patches:      # the same order as the names: the same diff
        status = names[i]
        old_path, path = (names[i + 1], names[i + 2]) if status[:1] in ("R", "C") else (None, names[i + 1])
        i += 3 if old_path else 2
        out.append((status[:1], old_path, path, patch))
    return out


def _touches(ws: Workspace, mb: str, head: str) -> dict[str, frozenset[str]]:
    """Each first-parent commit since ``mb`` -> the paths its diff from its
    first parent touches (a rename's both names)."""
    text = git.run(["log", "--first-parent", "-m", "--no-renames", "--name-only", "-z", "--format=%x01%H",
                    f"{mb}..{head}"], ws.path).stdout
    out: dict[str, set[str]] = {}
    sha, fresh = None, False
    for token in text.split("\0"):
        if fresh and token.startswith("\n"):    # the line break after a commit's header
            token = token[1:]
        if token.startswith("\x01"):
            sha, fresh = token[1:], True
            out[sha] = set()
        elif token and sha is not None:
            out[sha].add(token)
            fresh = False
    return {sha: frozenset(paths) for sha, paths in out.items()}


def _base_paths(ws: Workspace, mb: str) -> frozenset[str]:
    """The files at ``mb``: the only ones a base line can be deleted from."""
    if (hit := _TREES.get(mb)) is None:
        hit = frozenset(filter(None, git.run(["ls-tree", "-r", "-z", "--name-only", mb], ws.path).stdout.split("\0")))
        _TREES.put(mb, hit)
    return hit


def _deleters(ws: Workspace, chain: list[tuple[str, str]], wanted: dict[str, list[int]],
              touches: dict[str, frozenset[str]]) -> dict[str, dict[int, str]]:
    """Base path -> its deleted base lines -> the commit that deleted each. Each line is
    carried along the session's first-parent history (``chain``: each commit
    and its first parent, oldest first) and goes to the commit whose diff
    from its first parent removes it: a merge's for a merged worker's
    deletion, never a diff against a worker's branch. A commit that
    ``touches`` none of the files followed can't move a line: skipped."""
    at = {path: {n: n for n in lines} for path, lines in wanted.items()}     # base line -> its number now
    named = {path: path for path in wanted}                                  # its name now -> base path
    found: dict[str, dict[int, str]] = {path: {} for path in wanted}
    for sha, first in chain:
        if not named:
            break
        if sha in touches and touches[sha].isdisjoint(named):
            continue
        for _, old_path, path, patch in _file_diffs(ws, first, sha, "-U0"):
            base = named.pop(old_path or path, None)
            if base is None:
                continue
            hunks = [(h["old_start"], h["old_lines"], h["new_lines"]) for h in _hunks(patch)]
            moved = {}
            for line, n in at[base].items():
                if any(start <= n < start + count for start, count, _ in hunks if count):
                    found[base][line] = sha
                else:   # shifted by every hunk before it (an insertion lands after its old line)
                    moved[line] = n + sum(new - count for start, count, new in hunks
                                          if (start + count <= n if count else start < n))
            at[base] = moved
            if moved:
                named[path] = base
    return found


def _untouched_since(shas: list[str], touches: dict[str, frozenset[str]], since: str) -> set[str] | None:
    """The paths the first-parent commits after ``since`` (in ``shas``,
    oldest first) touch; None when ``since`` isn't among them or a commit's
    touches aren't known, so nothing found at ``since`` can be trusted."""
    if since not in shas:
        return None
    after = shas[shas.index(since) + 1:]
    if not all(sha in touches for sha in after):
        return None
    return set().union(*(touches[sha] for sha in after))


def _blames(ws: Workspace, mb: str, head: str, chain: list[tuple[str, str]], touches: dict[str, frozenset[str]],
            added: dict[str, tuple[int, ...]], prev: _Facts | None) -> dict[str, tuple[tuple[int, ...], dict[int, str]]]:
    """``_Facts.blamed`` for the files with ``added`` lines. A file that no
    first-parent commit since ``prev``'s HEAD ``touches`` keeps ``prev``'s blame:
    blame hands a file its first parent has unchanged wholly to that parent,
    so it walks down to ``prev``'s HEAD and finds what it found then. What
    ``prev`` doesn't hold comes from the blames kept on disk (the same rule,
    from the HEAD each was found at), and each file blamed anew is kept there
    as soon as it is done: a restart, or a run stopped part way, blames only
    what it hasn't yet."""
    shas = [sha for sha, _ in chain]
    kept: dict[str, tuple[tuple[int, ...], dict[int, str]]] = {}
    if prev is not None and prev.path == ws.path and prev.base_sha == mb:
        touched = _untouched_since(shas, touches, prev.head)
        if touched is not None:
            kept = {path: found for path, found in prev.blamed.items() if path not in touched}
    out = {}
    need = [path for path, lines in added.items() if (hit := kept.get(path)) is None or hit[0] != lines]
    blobs = _blobs(ws, mb, head) if need else {}
    for path, lines in added.items():
        if path not in need:
            out[path] = kept[path]
            continue
        blob = blobs.get(path)
        hit = _stored_blame(ws, path, blob, mb, lines, shas, touches) if blob else None
        if hit is None:
            hit = (lines, _blame(ws, mb, head, path, list(lines)))
            if blob:
                _store_blame(ws, path, blob, mb, head, hit)
        out[path] = hit
    return out


# -- blames kept on disk ---------------------------------------------------------
#
# A blame is kept per file, keyed by its repo, path, blob at HEAD and the
# session's merge base, with the HEAD it was found at. It holds at a later
# HEAD whose first-parent history since then never touched the file: the
# same rule as reusing the session's last facts, so a revert to an earlier
# blob, or history rewritten under the same blob, is blamed again.

BLAME_KEEP_SECONDS = 30 * 86400     # a kept blame not written for this long is dropped
_pruned = False


def _blame_dir() -> Path:
    return brindle_home() / "session-blame"


def _blame_file(ws: Workspace, path: str, blob: str, mb: str) -> Path:
    key = hashlib.sha256("\0".join((ws.repo_root, path, blob, mb)).encode()).hexdigest()
    return _blame_dir() / key[:2] / f"{key}.json"


def _blobs(ws: Workspace, mb: str, head: str) -> dict[str, str]:
    """Each path ``mb``..``head`` adds or changes -> its blob at ``head``."""
    tokens = git.run(["-c", "core.quotePath=false", "diff", "--raw", "--no-abbrev", "--no-renames", "-z", mb, head],
                     ws.path).stdout.split("\0")
    out = {}
    for meta, path in zip(tokens[::2], tokens[1::2]):
        fields = meta.split()
        if meta.startswith(":") and len(fields) >= 5 and fields[4] != "D":
            out[path] = fields[3]
    return out


def _stored_blame(ws: Workspace, path: str, blob: str, mb: str, lines: tuple[int, ...], shas: list[str],
                  touches: dict[str, frozenset[str]]) -> tuple[tuple[int, ...], dict[int, str]] | None:
    """``path``'s kept blame for ``lines``, when it holds at the HEAD ``shas`` end at."""
    try:
        record = json.loads(_blame_file(ws, path, blob, mb).read_text(encoding="utf-8"))
        if tuple(record["lines"]) != lines:
            return None
        touched = _untouched_since(shas, touches, record["head"])
        if touched is None or path in touched:
            return None
        commits = record["commits"]
        return lines, {n: commits[i] for n, i in zip(lines, record["by"], strict=True) if i >= 0}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
        log.debug("brindle: ignoring the kept blame of %s: %s", path, e)
        return None


def _store_blame(ws: Workspace, path: str, blob: str, mb: str, head: str,
                 found: tuple[tuple[int, ...], dict[int, str]]) -> None:
    """Keep ``found`` (``path``'s blame at ``head``) on disk, replaced into
    place whole. A blame that can't be kept is only blamed again."""
    lines, commits = found
    order = list(dict.fromkeys(commits.values()))
    index = {sha: i for i, sha in enumerate(order)}
    record = {"head": head, "lines": list(lines), "commits": order,
              "by": [index[commits[n]] if n in commits else -1 for n in lines]}
    target = _blame_file(ws, path, blob, mb)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(record, f, separators=(",", ":"))
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as e:
        log.debug("brindle: couldn't keep the blame of %s: %s", path, e)
        return
    _prune_blames()


def _prune_blames() -> None:
    """Once per process: drop the kept blames not written for
    ``BLAME_KEEP_SECONDS`` (files since changed, sessions long gone)."""
    global _pruned
    if _pruned:
        return
    _pruned = True
    oldest = time.time() - BLAME_KEEP_SECONDS
    for kept in _blame_dir().glob("*/*.json"):
        try:
            if kept.stat().st_mtime < oldest:
                kept.unlink()
        except OSError:
            pass


def _compute(ws: Workspace, base: str, fp: _Fingerprint | None, prev: _Facts | None) -> _Facts:
    """The session diff's git side, at ``fp``'s HEAD and base when there is
    one; ``prev``: the session's last, whose blame is reused where it holds."""
    head = fp.head if fp else git.out(["rev-parse", "HEAD"], ws.path)
    ref = git.base_ref(ws.path, base)
    if fp:
        ref = {base: fp.local or fp.other, f"origin/{base}": fp.origin}.get(ref) or ref
    mb = git.out(["merge-base", ref, head], ws.path)
    log_ = _log(ws, mb, head)
    chain = [(sha, first) for sha, first, _, _ in reversed(log_)]
    touches, in_base = _touches(ws, mb, head), _base_paths(ws, mb)
    renamed: set[str] = set()       # the names base files took since
    for sha, first in chain:
        # A base line deleted later may need any commit that touched its file (under any of its
        # names) to follow it: each runs once, then is kept.
        if sha in touches and touches[sha].isdisjoint(in_base) and touches[sha].isdisjoint(renamed):
            continue
        for _, old_path, path, _ in _file_diffs(ws, first, sha, "-U0"):
            if old_path is not None and (old_path in in_base or old_path in renamed):
                renamed.add(path)
    changed = _file_diffs(ws, mb, head)
    hunks = [(old_path or path, path, _hunks(patch)) for _, old_path, path, patch in changed]
    deleted = _deleters(ws, chain, {was: [n for h in hs for n in h["deleted"]]
                                    for was, _, hs in hunks if any(h["deleted"] for h in hs)}, touches)
    added = {path: tuple(n for h in hs for n in h["added"]) for _, path, hs in hunks}
    blamed = _blames(ws, mb, head, chain, touches, {path: lines for path, lines in added.items() if lines}, prev)
    return _Facts(ws.path, mb, head, tuple(log_), _named(ws, mb, head), changed, deleted, blamed)


# -- what changed, without starting git ---------------------------------------


@dataclass(frozen=True)
class _Fingerprint:
    """What a session diff's git side depends on: while it holds, so does
    the last one."""
    path: str
    base: str
    head: str
    local: str | None       # refs/heads/<base>
    origin: str | None      # refs/remotes/origin/<base>
    other: str | None       # without either: what git resolves <base> to (origin/main, refs/heads/main, a tag)
    index: int              # the index's mtime (ns); 0 without one


SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_PER_WORKTREE = ("refs/worktree/", "refs/bisect/", "refs/rewritten/")


def _git_dirs(path: str) -> tuple[Path, Path]:
    """A checkout's own git dir and its repo's common one."""
    own = Path(path) / ".git"
    if own.is_file():
        text = own.read_text().strip()
        if not text.startswith("gitdir:"):
            raise ValueError(f"{own}: not a gitdir link")
        own = Path(path) / text.removeprefix("gitdir:").strip()
    common = own
    if (own / "commondir").is_file():
        common = own / (own / "commondir").read_text().strip()
    return own, common


def _ref(own: Path, common: Path, name: str, depth: int = 0) -> str | None:
    """``name``'s commit from the loose or packed refs; None when there is no such ref."""
    if depth > 4:
        raise ValueError(f"{name}: symbolic refs too deep")
    where = own if name == "HEAD" or name.startswith(_PER_WORKTREE) else common
    try:
        text = (where / name).read_text().strip()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return git.packed_refs(common).get(name)
    if text.startswith("ref:"):
        return _ref(own, common, text.removeprefix("ref:").strip(), depth + 1)
    if not SHA_RE.fullmatch(text):
        raise ValueError(f"{name}: {text!r} is not a commit")
    return text


def _resolved(own: Path, common: Path, base: str) -> str | None:
    """What git resolves ``base`` to (its rev-parse rules), when it is
    neither a branch nor one of origin's: a qualified ref, a tag, a sha."""
    if SHA_RE.fullmatch(base):
        return base
    for name in (base, f"refs/{base}", f"refs/tags/{base}", f"refs/heads/{base}", f"refs/remotes/{base}",
                 f"refs/remotes/{base}/HEAD"):
        if (sha := _ref(own, common, name)) is not None:
            return sha
    return None


def _fingerprint(ws: Workspace, base: str) -> _Fingerprint | None:
    """The checkout's fingerprint, read from its git files; None when they
    can't be read that way (a reftable repo, no commit yet, a base only git
    itself can resolve): then nothing is reused."""
    try:
        own, common = _git_dirs(ws.path)
        if (common / "reftable").exists() or (head := _ref(own, common, "HEAD")) is None:
            return None
        local, origin = _ref(own, common, f"refs/heads/{base}"), _ref(own, common, f"refs/remotes/origin/{base}")
        other = None
        if local is None and origin is None and (other := _resolved(own, common, base)) is None:
            return None
        try:
            index = (own / "index").stat().st_mtime_ns
        except FileNotFoundError:
            index = 0
        return _Fingerprint(ws.path, base, head, local, origin, other, index)
    except (OSError, UnicodeDecodeError, ValueError):
        return None


class _Flight:
    """A session's computation under way, which whoever asks meanwhile shares."""

    def __init__(self, fp: _Fingerprint | None) -> None:
        self.fp, self.done, self.joined = fp, False, 0
        self.facts: _Facts | None = None
        self.error: BaseException | None = None


_lock = threading.Condition()
_flights: dict[str, _Flight] = {}


def _session_facts(root_id: str, ws: Workspace, base: str) -> _Facts:
    """The session's last facts while its fingerprint holds; else one
    computation, shared, kept only once it completes."""
    fp = _fingerprint(ws, base)
    while True:
        with _lock:
            stored = _RESULTS.get(root_id)
            if fp is not None and stored is not None and stored[0] == fp:
                return stored[1]
            flight = _flights.get(root_id)
            if flight is None:
                flight = _flights[root_id] = _Flight(fp)
                prev = stored[1] if stored else None
                break
            flight.joined += 1
            _lock.notify_all()
            _lock.wait_for(lambda f=flight: f.done)
            if flight.fp == fp:
                if flight.error is not None:
                    raise flight.error
                assert flight.facts is not None
                return flight.facts
            # It computed for another fingerprint: look again.
    try:
        facts = _compute(ws, base, fp, prev)
    except BaseException as e:
        with _lock:
            flight.error, flight.done = e, True
            del _flights[root_id]
            _lock.notify_all()
        raise
    with _lock:
        if fp is not None:
            _RESULTS.put(root_id, (fp, facts))
        flight.facts, flight.done = facts, True
        del _flights[root_id]
        _lock.notify_all()
    return facts


def _forget() -> None:
    """Drop everything kept."""
    for kept in (_DIFFS, _MERGED, _TREES, _RESULTS):
        kept.clear()


def diff(db: DB, root: Agent, ws: Workspace) -> dict[str, Any]:
    """The session branch against its PR base, attributed."""
    base = ws.base_branch
    if not base:
        return {"root_id": root.id, "branch": ws.branch, "base": "", "base_sha": "",
                "head": "", "files": [], "workers": []}
    facts = _session_facts(root.id, ws, base)
    owner, people = _owners(db, root, ws, facts)
    by_file = _file_authors(facts, owner)

    def author(commits: dict[int, str], n: int) -> str:
        return owner.get(commits[n], SUPERVISOR) if n in commits else SUPERVISOR

    files, seen = [], []
    for status, old_path, path, patch in facts.changed:
        hunks = _hunks(patch)
        blamed = facts.blamed[path][1] if path in facts.blamed else {}
        unblamed = facts.deleted.get(old_path or path, {})
        fallback = by_file.get(path) or [SUPERVISOR]
        for h in hunks:
            who = [author(blamed, n) for n in h["added"]] + [author(unblamed, n) for n in h["deleted"]]
            h["authors"] = list(dict.fromkeys(who)) or fallback
            h["text"] = "\n".join(h.pop("lines"))
            del h["added"], h["deleted"]
        authors = list(dict.fromkeys(a for h in hunks for a in h["authors"])) or fallback
        seen += authors
        files.append({"path": path, "old_path": old_path, "status": status,
                      "binary": "\nBinary files " in patch or patch.startswith("Binary files "),
                      "authors": authors, "hunks": hunks})
    return {"root_id": root.id, "branch": ws.branch, "base": base, "base_sha": facts.base_sha,
            "head": facts.head, "files": files, "workers": [people[k] for k in dict.fromkeys(seen)]}


# -- the PR ------------------------------------------------------------------


def goal_pr_title(ap: Autopilot | None) -> str:
    if ap is None:
        return ""
    lines = ((ap.summary or "").strip() or (ap.goal or "").strip()).splitlines()
    return lines[0].strip() if lines else ""


def draft(db: DB, root: Agent, ws: Workspace) -> dict[str, Any]:
    """The PR's title and body, from the goal and its milestones (once the
    goal is reached and cleared, from what the session last announced)."""
    ap = db.get_autopilot(root.id)
    if ap and ap.goal:
        goal, titles, detail = goal_pr_title(ap), [m.title for m in db.milestones(root.id)], ap.detail
    else:
        goal, *titles = (knowledge.last_intent(db, root.id) or "").splitlines() or [""]
        detail = None
    if not goal.strip():
        goal = git.out(["log", "-1", "--format=%s"], ws.path)
    parts = [detail.strip()] if detail and detail.strip() else []
    if titles:
        parts.append("Milestones:\n" + "\n".join(f"- {t}" for t in titles))
    return {"title": goal.strip().splitlines()[0], "body": "\n\n".join(parts),
            "base": workspaces.require_base(ws), "branch": ws.branch}


class ReadinessWatch:
    """Remembers which sessions are ready for a PR and publishes
    ``session.pr_ready`` when one becomes ready; prepares a ready session's
    PR for the person's approval (routes_actions.prepare_pr: its checks, no
    push), and forgets what it prepared for one no longer ready. The only PR
    brindle opens or pushes itself is a completed goal phase's, pinned to the
    commit its checks passed on (routes_actions.land_phase_prs, every sweep).
    The first sweep only looks."""

    def __init__(self) -> None:
        self.ready: dict[str, bool] | None = None
        self.fingerprints: dict[str, tuple] = {}
        self.idle_fetched_at: dict[str, float] = {}
        self.sync_seen = session_sync.Seen()   # idle sync and drift: sessions whose refs haven't moved
        self._tracked: dict[str, tuple[tuple[str, int], list[str] | None]] = {}
        self.announce: set[str] = set()    # became ready while GitHub's first look at its PR was pending
        self._swept_roots: tuple[tuple, ...] | None = None

    def _pr_work_pending(self, db: DB) -> bool:
        if self.ready is None or self.announce or self.fingerprints or any(self.ready.values()):
            return True
        with _pr_lock:
            if _head_changed or _pr_changed:
                return True
        if any(key[0] == str(db.path) for key in tuple(_merge_checks)):
            return True
        # Open and landing PRs depend on the forge; a ready goal depends on
        # checkout edits and PR preparation's independent in-flight state.
        # Keep inspecting these even when the database hasn't changed.
        return bool(db.conn.execute("""
            SELECT EXISTS (SELECT 1 FROM session_prs WHERE url IS NOT NULL AND merged_at IS NULL)
                OR EXISTS (SELECT 1 FROM session_pr_landings)
                OR EXISTS (SELECT 1 FROM phase_prs WHERE state = 'pending')
                OR EXISTS (SELECT 1 FROM session_pr_prep p JOIN autopilot ap ON ap.root_id = p.root_id)
                OR EXISTS (
                    SELECT 1 FROM autopilot ap JOIN agents a ON a.id = ap.root_id
                    JOIN workspaces w ON w.id = a.workspace_id
                    WHERE w.base_branch IS NOT NULL AND w.base_branch != '' AND w.branch NOT IN ('', 'HEAD')
                    AND (ap.state = 'done'
                        OR (EXISTS (SELECT 1 FROM milestones m WHERE m.root_id = ap.root_id)
                            AND NOT EXISTS (SELECT 1 FROM milestones m WHERE m.root_id = ap.root_id
                                            AND m.status IS NOT 'passed'
                                            AND NOT (m.status = 'pending' AND EXISTS (
                                                SELECT 1 FROM agent_marks a WHERE a.agent_id = m.root_id
                                                AND a.kind = 'after_push:' || m.id)))))
                )
        """).fetchone()[0])

    def _working_tree(self, ws: Workspace, fp: _Fingerprint) -> tuple | None:
        """Stat only tracked paths, including files below nested directories.

        The index supplies their names once, then only when it changes.
        Unstaged edits, deletions, restorations and mode changes invalidate
        readiness without launching git in an unchanged checkout.
        A gitlink's directory timestamps cannot describe its nested working
        tree. Keep its presence in the index cache, but let git judge its
        readiness on each round rather than keeping incomplete facts.
        """
        key = (ws.path, fp.index)
        cached = self._tracked.get(ws.id)
        if cached is None or cached[0] != key:
            entries = git.run(["ls-files", "--stage", "-z"], ws.path).stdout.split("\0")
            names = [entry.partition("\t")[2] for entry in entries if entry]
            if any(entry.startswith("160000 ") for entry in entries):
                names = None
            cached = (key, None if names is None else [os.path.join(ws.path, name) for name in names])
            self._tracked[ws.id] = cached
        if cached[1] is None:
            return None
        try:
            own, _ = _git_dirs(ws.path)
            head = (own / "HEAD").read_text()
            stamps = []
            for path in cached[1]:
                try:
                    stat = os.lstat(path)
                    stamps.append((stat.st_mode, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
                except FileNotFoundError:
                    stamps.append(None)
            return head, tuple(stamps)
        except OSError:
            return None

    def _agent_rows(self, db: DB, root_id: str) -> list:
        """The goal's agents and their queue counts from the same tree walk."""
        return db.conn.execute(_SESSION_TREE + """
            SELECT a.*, r.agent, (SELECT COUNT(*) FROM tasks t WHERE t.caller_id = a.id
                                  AND t.state IN (?, ?)) AS queued_count FROM tree
            JOIN agents a ON a.id = tree.id LEFT JOIN agent_roles r ON r.agent_id = a.id
            ORDER BY a.rowid
        """, (root_id, *tasks.QUEUED)).fetchall()

    def _state(self, db: DB, root_id: str, ws: Workspace, ap, ms) -> tuple[tuple, int] | None:
        """Readiness's git, working-tree and DB inputs.

        Worker, queue and login changes matter even when HEAD hasn't moved.
        Unknown git layouts are never cached. Preparation rows are outputs,
        so their writes must not invalidate an otherwise unchanged session.
        """
        fp = _fingerprint(ws, ws.base_branch)
        if fp is None:
            return None
        # Read for each goal, even on a checkout another shares: judging that one takes time.
        working = self._working_tree(ws, fp)
        if working is None:
            return None
        tree = self._agent_rows(db, root_id)
        state = (fp, working, ws, ap, ms, tree,
                 [db.get_workspace(ws_id) for ws_id in dict.fromkeys(row["workspace_id"] for row in tree)],
                 db.get_login_state(root_id), load_repo_config(ws.repo_root),
                 # its PR merging (or the next one opening) changes readiness without a new commit
                 tuple(tuple(r) for r in db.conn.execute("SELECT branch, url, merged_at FROM session_prs"
                                                        " WHERE root_id = ?", (root_id,))))
        return state, sum(row["queued_count"] for row in tree)

    def sweep(self, db: DB, *, sync_pending: bool = True) -> list[str]:
        """The sessions that just became ready (each announced on the bus)."""
        if sync_pending:
            try:
                sweep_timing.run("sync_idle_sessions", session_sync.refresh_idle_sessions, db,
                                 self.idle_fetched_at, self.sync_seen)
            except Exception:  # noqa: BLE001 - one missed sync never stops the sweep
                log.exception("brindle: couldn't sync idle sessions")
            try:
                sweep_timing.run("refresh_session_drift", session_sync.refresh_drift_flags, db, self.sync_seen)
            except Exception:  # noqa: BLE001 - one missed measurement never stops the sweep
                log.exception("brindle: couldn't refresh session drift flags")
        if spawn.room() < 1:
            return []
        poll_merged(db)
        # HEAD notifications consume lookup results. Discovery still runs in
        # _pr_open_state below (and on Inbox and goal reads).
        try:
            with _pr_lock:
                pr_updates = bool(_head_changed or _pr_changed or _head_flights) or any(
                    candidates is None or bool(candidates) for _, candidates in _head_cache.values())
            pr_updates = pr_updates or db.conn.execute("SELECT 1 FROM session_prs WHERE url IS NOT NULL"
                                                       " AND merged_at IS NULL LIMIT 1").fetchone() is not None
        except Exception:  # noqa: BLE001 - let the normal refresh handle an unknown result
            pr_updates = True
        if pr_updates:
            try:
                refresh_pr_states(db)
            except Exception:  # noqa: BLE001 - a missed refresh never stops the sweep
                log.exception("brindle: couldn't refresh session PR checks")
        if sync_pending:
            try:
                session_sync.tell_refused_fetches(db)
            except Exception:  # noqa: BLE001 - a missed notice never stops the sweep
                log.exception("brindle: couldn't tell a supervisor about a refused fetch")
        from brindle.daemon import routes_actions

        try:
            sweep_timing.run("land_phase_prs", routes_actions.land_phase_prs, db)
        except Exception:  # noqa: BLE001 - a missed landing is tried again next sweep
            log.exception("brindle: couldn't land a goal phase's PR")
        now: dict[str, bool] = {}
        fingerprints: dict[str, tuple] = {}
        panes = _ReadinessPanes()
        for (root_id,) in db.conn.execute("SELECT root_id FROM autopilot").fetchall():
            ap, ms = db.get_autopilot(root_id), db.milestones(root_id)
            if ap is None or not (ap.state == "done" or (ms and all(autopilot.ready_to_publish(db, m) for m in ms))):
                now[root_id] = False
                continue
            # Nor can a session with no branch and base to open a PR from (one on the repo's own
            # checkout): ``reasons`` would run its git checks every sweep only to say so again.
            root = db.get_agent(root_id)
            ws = db.get_workspace(root.workspace_id) if root else None
            if ws is None or not ws.base_branch or ws.branch in ("", "HEAD"):
                now[root_id] = False
                continue
            try:
                queued_count = None
                if snapshot := self._state(db, root_id, ws, ap, ms):
                    state, queued_count = snapshot
                    fingerprints[root_id] = state
                    if self.fingerprints.get(root_id) == state and self.ready is not None:
                        now[root_id] = self.ready.get(root_id, False)
                        continue
                now[root_id] = not reasons(db, *session(db, root_id), queued_count=queued_count, panes=panes)
            except (ServiceError, git.GitError, workspaces.WorkspaceError):
                fingerprints.pop(root_id, None)
                now[root_id] = False
        self.fingerprints = fingerprints
        was, self.ready = self.ready, now
        if was is None:
            return []
        flipped = [r for r, ok in now.items() if ok and not was.get(r)]
        self.announce = {r for r in self.announce | set(flipped) if now.get(r)}
        for r in sorted(self.announce):
            opened = _pr_open_state(db, r)
            if opened is None:
                continue        # asked again next sweep: "open the PR" would be stale advice if one exists
            self.announce.discard(r)
            if not opened:
                bus.publish_agent(db, "session.pr_ready", r)
        for r, ok in now.items():
            if not ok:      # its Inbox item goes: what was checked may no longer be what a PR would carry
                db.conn.execute("DELETE FROM session_pr_prep WHERE root_id = ?", (r,))
                continue
            try:
                # Preparation has its own pending/in-flight/backoff state;
                # cached readiness must not hide a newly eligible preparation.
                routes_actions.prepare_pr(db, r)
            except Exception:  # noqa: BLE001 - one session's PR never stops the others'
                log.exception("brindle: couldn't prepare %s's PR", r)
        return flipped

    def sweep_safely(self) -> None:
        db = DB()
        try:
            session_sync.recover_dispatched_checks(db)
            autopilot.tell_pr_askers(db)
            autopilot.return_unconfirmed_questions(db)
            roots = tuple(tuple(row) for row in db.conn.execute(
                "SELECT id, workspace_id, status FROM agents"
                " WHERE parent_id IS NULL AND status != 'done' AND dismissed_at IS NULL ORDER BY id"))
            sync_pending = (roots != self._swept_roots
                            or session_sync.sweep_pending(db, self.idle_fetched_at, self.sync_seen))
            if sync_pending or self._pr_work_pending(db):
                self.sweep(db, sync_pending=sync_pending)
                self._swept_roots = roots
            session_sync.dispatch_released_checks(db)
        except Exception:  # noqa: BLE001 - a missed notice never stops the daemon
            self._swept_roots = None
            log.exception("brindle: the PR readiness sweep failed")
        finally:
            db.conn.close()
