"""Keep a session branch synced with the repo's default branch on origin
(main), so a session never drifts far from it.

A session's checkout is on a branch other than the default one, cut from
it. At these moments brindle fetches ``origin/<default>`` and, when it has
commits the session lacks, merges it in (a merge commit; never a rebase or
a force):

- a worker's branch merging into the session branch (pipeline._merge);
- a session PR merging on the forge (session_review.poll_merged);
- a PR opening or being pushed from the checkout (gates.pr_checked);
- the session starting or resuming (service.sessions).
- the daemon's periodic sweep, while the session is quiet.

An active sync reports a clean merge to a supervisor at work. When the
combined tree differs from upstream, a detached helper checks the changes brought in
(with the repo's ``checks``, or its ``sync_checks`` when set: a repo whose CI already
tested main can leave its slow suites out).
The idle sweep saves that range until the session is next used. A
checkout with uncommitted changes is left alone and the supervisor told. A
conflicting merge is aborted, leaving the checkout as it was: the files go to the
supervisor and a queued resolver task. The person's inbox is involved only
if resolution cannot proceed. Merges into the session branch are
refused (``merge_block``) until the branch contains that origin commit, but
for a branch that already does (a worker resolving the conflict).

A session PR the forge squashed is recorded (``record_squash``) with the
session commit it carried. A later sync merges the squash with ``-s ours``
once git confirms it holds exactly that commit's changes, so the session's
later edits of the same lines don't conflict with their own earlier version.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field, replace

from brindle import agents, bus, filelock, git, paths, pidctl, spawn, tmux
from brindle.config import load_repo_config
from brindle.db import DB, Agent, Task, Workspace
from brindle.redact import mask

log = logging.getLogger(__name__)

FETCH_SECONDS = 30.0
MAX_LANDING_LOOKUPS = 5      # failed lookups of how a merged PR landed before a sync stops waiting on it
IDLE_FETCH_SECONDS = 300.0
MAX_CHECK_ATTEMPTS = 3
# How long a sweep believes a session's upstream (its repo's remote and default
# branch: two git runs to learn): as long as it waits between fetches.
UPSTREAM_SECONDS = IDLE_FETCH_SECONDS

_LIVE_WORKSPACES = (
    "SELECT DISTINCT w.id FROM workspaces w JOIN agents a ON a.workspace_id = w.id"
    " WHERE a.parent_id IS NULL AND a.status != 'done' AND a.dismissed_at IS NULL"
)
_ATTACHED_WORKSPACES = (
    "SELECT w.id FROM workspaces w JOIN session_repos r ON r.repo_root = w.repo_root"
    " JOIN session_repo_branches b ON b.root_id = r.root_id AND b.alias = r.alias AND b.branch = w.branch"
    " JOIN agents a ON a.id = r.root_id"
    " WHERE w.base_branch IS NOT NULL AND a.parent_id IS NULL"
    " AND a.status != 'done' AND a.dismissed_at IS NULL"
)
_FETCH_RECIPIENTS = (
    "SELECT a.id AS root_id, w.repo_root AS repo_root FROM agents a JOIN workspaces w ON w.id = a.workspace_id"
    " WHERE a.parent_id IS NULL AND a.status != 'done' AND a.dismissed_at IS NULL"
    " UNION SELECT r.root_id, r.repo_root FROM session_repos r JOIN agents a ON a.id = r.root_id"
    " WHERE a.status != 'done' AND a.dismissed_at IS NULL"
)


@dataclass
class Seen:
    """What the daemon's sweeps (every few seconds) remember between rounds,
    so a session whose refs haven't moved starts no git at all: each git run
    is a process the machine starts, and an antivirus inspects, every round."""
    upstreams: dict[str, tuple[float, str | None]] = field(default_factory=dict)   # repo root -> its default
    settled: dict[str, tuple[str, str | None]] = field(default_factory=dict)   # ws id -> refs an idle sync left synced
    drift: dict[str, tuple[tuple, int | None, int]] = field(default_factory=dict)   # ws id -> (refs, oldest, count)

    def upstream(self, ws: Workspace) -> str | None:
        """``upstream(ws)``, its repo's remote and default branch believed for
        UPSTREAM_SECONDS: learned once per repo, however many sessions it has."""
        if not ws.branch or ws.branch == "HEAD":
            return None
        key, now = ws.repo_root, time.monotonic()
        hit = self.upstreams.get(key)
        if hit is None or now - hit[0] >= UPSTREAM_SECONDS:
            hit = self.upstreams[key] = (now, _remote_default(ws.repo_root))
        return None if hit[1] is None or ws.branch == hit[1] else hit[1]


def _refs(ws: Workspace, default: str) -> tuple[str, str | None] | None:
    """The checkout's HEAD and ``origin/<default>``, read from its git files
    without running git; None when they can't be read that way (then the
    caller asks git, every time)."""
    from brindle.daemon.session_review import _fingerprint

    fp = _fingerprint(ws, default)
    return None if fp is None else (fp.head, fp.origin)


@dataclass
class Drift:
    ref: str                 # origin/<default>
    sha: str                 # what it points at
    behind: int              # its commits the session lacks
    overlap: list[str]       # files both sides changed since they parted
    head: str | None = None  # the session's HEAD it was measured from


@dataclass
class Outcome:
    state: str               # up_to_date | synced | behind | conflict | busy
    text: str | None = None
    old_sha: str | None = None
    new_sha: str | None = None
    # (HEAD, upstream) verified by this sync or the refs a merge conflicted at.
    checked: tuple[str, str] | None = None
    files: list[str] = field(default_factory=list)
    same_tree: bool = False


def default_branch(repo_root: str) -> str:
    return load_repo_config(repo_root).base_branch or git.default_branch(repo_root)


def upstream(ws: Workspace) -> str | None:
    """The default branch the session checkout ``ws`` keeps up with: when it
    is on another branch, and origin exists (whatever base the branch was
    once cut from). None otherwise. Callers decide that ``ws`` is a session's
    checkout (``keeps_up``)."""
    if not ws.branch or ws.branch == "HEAD":
        return None
    default = _remote_default(ws.repo_root)
    return None if default is None or ws.branch == default else default


def _remote_default(repo_root: str) -> str | None:
    """The default branch of ``repo_root``, which has a remote; None without one."""
    try:
        if not git.has_remote(repo_root):
            return None
        return default_branch(repo_root)
    except git.GitError:
        return None


def keeps_up(db: DB, ws: Workspace) -> bool:
    """Whether ``ws`` keeps up with the default branch: a session's checkout
    (a root agent runs there), or a branch cut from the default branch.
    Never a worker's branch of a session branch."""
    if any(a.parent_id is None for a in db.list_agents(ws.id)):
        return True
    return ws.base_branch in (None, default_branch(ws.repo_root))


def fetch(repo_root: str, default: str, *, raise_on_refusal: bool = False) -> bool:
    """Bring ``origin/<default>`` up to date. False when that failed
    (offline, no credentials a background fetch may use): it stays as it was.
    Callers can request a GitError for credential refusals."""
    return git.background_fetch(repo_root, ["--quiet", "--no-tags", "origin",
                                            f"+refs/heads/{default}:refs/remotes/origin/{default}"], FETCH_SECONDS,
                                raise_on_refusal=raise_on_refusal)


def fresh_start(repo_root: str) -> str:
    """Where a new session branch starts: ``origin/<default>`` as just
    fetched, never the local default branch (stale, or with commits of its
    own) nor a stale fetch. WorkspaceError when origin exists but can't be
    fetched; a repo without origin starts from its local default branch.

    A fetch origin refused for want of credentials is the exception: those are
    never asked for here (git.background), so refusing would close the repo to
    every new session. It starts from ``origin/<default>`` as last fetched, and
    the supervisor hears that it may be behind (tell_refused_fetches)."""
    from brindle import workspaces

    default = default_branch(repo_root)
    if not git.has_remote(repo_root):
        return git.out(["rev-parse", default if git.branch_exists(repo_root, default) else "HEAD"], repo_root)
    fetched = fetch(repo_root, default) or git.fetch_refused(repo_root)
    if not fetched or not git.remote_branch_exists(repo_root, default):
        raise workspaces.WorkspaceError(
            f"couldn't fetch origin/{default}, and a new session branch starts only from it as just "
            "fetched: check the network and your git access to origin, then start the session again")
    return git.out(["rev-parse", f"origin/{default}"], repo_root)


def drift(ws: Workspace, default: str) -> Drift | None:
    """How far ``ws``'s HEAD is behind ``origin/<default>`` as last fetched.
    Both commits are read from the git files where they can say, and what git
    works out for a pair of commits (which never changes) is asked once: a
    session behind origin while its workers are at work is measured on every
    sweep that judges its readiness."""
    if not git.remote_branch_exists(ws.path, default):
        return None
    ref = f"origin/{default}"
    head, sha = git.resolve(ws.path, "HEAD", f"refs/remotes/{ref}") or git.out(
        ["rev-parse", "HEAD", ref], ws.path).split()
    behind = int(git.out_once(["rev-list", "--count", f"{head}..{sha}"], ws.path))
    if not behind:
        return Drift(ref, sha, 0, [], head)
    mb = git.out_once(["merge-base", head, sha], ws.path)
    theirs = set(_changed(ws, mb, sha))
    mine = set(_changed(ws, mb, head))
    return Drift(ref, sha, behind, sorted(theirs & mine), head)


def _changed(ws: Workspace, old: str, new: str) -> list[str]:
    """The files that differ between commits ``old`` and ``new`` (shas)."""
    listed = git.out_once(["diff", "--name-only", "--no-renames", "-z", old, new], ws.path, raw=True)
    return [p for p in listed.split("\0") if p]


def _both(d: Drift) -> str:
    return f"; files both changed: {', '.join(d.overlap)}" if d.overlap else ""


def _drift_key(db: DB, ws: Workspace, refs: tuple[str, str | None]) -> tuple:
    return (refs, tuple(tuple(r) for r in db.conn.execute(
        f"SELECT squash_sha, covers_sha FROM session_squashes WHERE {paths.sql_same('repo_root')} AND branch = ?"
        " ORDER BY recorded_at", (paths.sql_arg(ws.repo_root), ws.branch))))


def _is_drifting(oldest: int | None, count: int) -> bool:
    return (oldest is not None and time.time() - oldest > 48 * 3600) or count > 60


def sweep_pending(db: DB, fetched_at: dict[str, float], seen: Seen) -> bool:
    """Whether sync, drift or a fetch notice can do more work on this tick."""
    live = {row["id"] for row in db.conn.execute(_LIVE_WORKSPACES)}
    attached = {row["id"] for row in db.conn.execute(_ATTACHED_WORKSPACES)}
    sync_workspaces = set(attached)
    now = time.monotonic()
    for ws_id in live | attached:
        ws = db.get_workspace(ws_id)
        if ws is None:
            continue
        if ws.base_branch is not None:
            sync_workspaces.add(ws_id)
        if not ws.branch or ws.branch == "HEAD":
            continue
        upstream = seen.upstreams.get(ws.repo_root)
        if upstream is None or now - upstream[0] >= UPSTREAM_SECONDS:
            return True
        default = upstream[1]
        if default is None or ws.branch == default:
            continue
        if ws.base_branch is not None:
            fetched = fetched_at.get(ws.repo_root)
            if fetched is None or now - fetched >= IDLE_FETCH_SECONDS:
                return True
        refs = _refs(ws, default)
        if refs is None:
            return True
        if refs[1] is None:
            continue
        # A checkout that hasn't settled can become quiet through a local edit
        # or a worker exiting, without either ref moving.
        if ws.base_branch is not None and seen.settled.get(ws_id) != refs:
            return True
        if ws_id in live:
            measured = seen.drift.get(ws_id)
            if measured is None or measured[0] != _drift_key(db, ws, refs):
                return True
            oldest, count = measured[1:]
            row = db.conn.execute("SELECT oldest_at, file_count, drifting FROM session_drift"
                                  f" WHERE {paths.sql_same('repo_root')} AND branch = ?",
                                  (paths.sql_arg(ws.repo_root), ws.branch)).fetchone()
            if row is None or tuple(row) != (oldest, count, _is_drifting(oldest, count)):
                return True
    if seen.drift.keys() - live or seen.settled.keys() - sync_workspaces:
        return True
    told = {(r["root_id"], paths.key(r["repo_root"])) for r in db.conn.execute(
        "SELECT root_id, repo_root FROM fetch_refused_notices")}
    refused: dict[str, bool] = {}
    for root_id, repo_root in db.conn.execute(_FETCH_RECIPIENTS):
        if repo_root not in refused:
            refused[repo_root] = git.fetch_refused(repo_root)
        if refused[repo_root] != ((root_id, paths.key(repo_root)) in told):
            return True
    return False


def refresh_drift_flags(db: DB, seen: Seen | None = None) -> None:
    """Measure live sessions against origin as last fetched, once per sweep.

    A notice is armed again only after the branch falls below both limits.
    Commit timestamps come from unlanded work, excluding integration merges
    and history carried by verified squash/rebase landings on origin.
    ``seen``: the measurements of earlier sweeps, reused while the session's
    HEAD, origin's branch and its recorded landings are as they were.
    """
    seen = Seen() if seen is None else seen
    rows = db.conn.execute(_LIVE_WORKSPACES).fetchall()
    for row in rows:
        ws = db.get_workspace(row["id"])
        try:
            if (default := seen.upstream(ws)) is None:
                continue
            refs = _refs(ws, default)
            if refs is not None:
                if refs[1] is None:      # no origin/<default>
                    continue
                key = _drift_key(db, ws, refs)
                last = seen.drift.get(ws.id)
                measured = _record_drift(db, ws, default, last[1:] if last and last[0] == key else None)
                seen.drift[ws.id] = (key, *measured)
            elif git.remote_branch_exists(ws.path, default):
                _record_drift(db, ws, default)
        except git.GitError:
            log.debug("brindle: couldn't measure drift for %s", ws.branch, exc_info=True)
    for gone in set(seen.drift) - {row["id"] for row in rows}:
        del seen.drift[gone]


def refresh_idle_sessions(db: DB, fetched_at: dict[str, float], seen: Seen | None = None) -> None:
    """Refresh origin once per repo every few minutes, then sync quiet sessions.

    The daemon watch tracks the last fetch; a busy checkout can become quiet
    on the next sweep without waiting for another fetch. ``seen``: a session
    an earlier sweep found synced is left alone, with no git run, while
    neither its HEAD nor ``origin/<default>`` has moved.
    """
    seen = Seen() if seen is None else seen
    rows = db.conn.execute(f"{_LIVE_WORKSPACES} AND w.base_branch IS NOT NULL UNION {_ATTACHED_WORKSPACES}").fetchall()
    for row in rows:
        ws = db.get_workspace(row["id"])
        try:
            if (default := seen.upstream(ws)) is None:
                continue
            now = time.monotonic()
            last = fetched_at.get(ws.repo_root)
            if last is None or now - last >= IDLE_FETCH_SECONDS:
                fetched_at[ws.repo_root] = now
                fetch(ws.repo_root, default)
            refs = _refs(ws, default)
            if refs is not None and (refs[1] is None or seen.settled.get(ws.id) == refs):
                continue    # no origin/<default> to sync from, or synced with it as it is
            seen.settled.pop(ws.id, None)
            # Only the refs the sync itself found synced, or found conflicting (a merge
            # tried again at the same refs conflicts again), are remembered: never a later look, which another
            # fetch or commit may have moved past what was checked. Quietness is judged
            # from the cached status (no git while the checkout is unchanged); the sync
            # judges it again with git, under its locks, before it merges anything.
            if _quiet(db, ws, cached=True) and (out := sync(db, ws, idle=True)) is not None and out.checked:
                seen.settled[ws.id] = out.checked
        except git.GitError:
            log.debug("brindle: couldn't sync idle session %s", ws.branch, exc_info=True)
    for gone in set(seen.settled) - {row["id"] for row in rows}:
        del seen.settled[gone]


def _quiet(db: DB, ws: Workspace, *, cached: bool = False) -> bool:
    """Read current activity, merge queue and checkout state, never a snapshot.
    ``cached``: the checkout's state from ``status_cache`` (git only when its
    files moved), for the sweep's look before a sync; without it, git's."""
    from brindle import autopilot, pipeline, status_cache

    current = db.get_workspace(ws.id)
    if current is None or current != ws or not current.base_branch:
        return False
    roots = supervisors(db, ws)
    if not roots or any(a.status in autopilot.BUSY for a in roots):
        return False
    if pipeline.ready_branches(db, ws.repo_root, ws.branch):
        return False
    for root in roots:
        if any(a.dismissed_at is None and a.status not in ("paused", "done") and agents.is_alive(a)
               for a in agents.tree(db, root.id)[1:]):
            return False
    if cached:      # brindle's own claimed goals.md isn't the person's work (git.CLAIMED_SEED)
        return not [p for p in status_cache.cached_status(ws.path, ws.base_branch).dirty_files
                    if p != git.CLAIMED_SEED]
    return not git.dirty_files(ws.path)


def _record_drift(db: DB, ws: Workspace, default: str,
                  measured: tuple[int | None, int] | None = None) -> tuple[int | None, int]:
    """Record whether ``ws`` drifts from ``origin/<default>``: its oldest
    unlanded commit's time and how many files differ, measured with git
    unless ``measured`` (an earlier sweep's, for the same refs) is given.
    Whether that age is too old is judged now, every time. Returns them."""
    ref = f"origin/{default}"
    if measured is None:
        covered = [f"^{covers}" for _squash, covers in verified_squashes(db, ws, ref)]
        stamps = git.out(["log", "--no-merges", "--format=%ct", f"{ref}..HEAD", *covered], ws.path).splitlines()
        measured = (min(map(int, stamps)) if stamps else None,
                    len(git.paths(["diff", "--name-only", "--no-renames", ref, "HEAD"], ws.path)))
    oldest, count = measured
    drifting = _is_drifting(oldest, count)
    same, folder = f"{paths.sql_same('repo_root')} AND branch = ?", paths.sql_arg(ws.repo_root)
    row = db.conn.execute(f"SELECT oldest_at, file_count, drifting FROM session_drift WHERE {same}",
                          (folder, ws.branch)).fetchone()
    if row is None or (row["oldest_at"], row["file_count"], bool(row["drifting"])) != (oldest, count, drifting):
        # One row per branch: one kept in another spelling of the folder is replaced too.
        db.conn.execute(f"DELETE FROM session_drift WHERE {same}", (folder, ws.branch))
        db.conn.execute(
            "INSERT INTO session_drift (repo_root, branch, oldest_at, file_count, drifting) VALUES (?, ?, ?, ?, ?)",
            (paths.native(ws.repo_root), ws.branch, oldest, count, drifting))
    if bool(row and row["drifting"]) != drifting:
        for root in db.list_agents(ws.id):
            if root.parent_id is None:
                bus.publish_agent(db, "session.pr_drift", root.id, drifting=drifting)
    if drifting and not (row and row["drifting"]):
        age = (max(0, time.time() - oldest) / 3600) if oldest is not None else 0
        _tell(db, ws, f"{ws.branch} is drifting from {ref}: its oldest unlanded commit is "
              f"{age:.1f} hours old and {count} files differ. Land its PR to keep the session close to main.")
    return measured


def drifting(db: DB, root_id: str) -> bool:
    """The persisted drift flag for this session's current branch."""
    # A join of two columns (not a column and a value, so not paths.sql_same): by key on Windows,
    # where a row kept in another spelling of the folder is the same one.
    same = "path_key(d.repo_root) = path_key(w.repo_root)" if paths.windows() else "d.repo_root = w.repo_root"
    return db.conn.execute(
        "SELECT 1 FROM agents a JOIN workspaces w ON w.id = a.workspace_id"
        f" JOIN session_drift d ON {same} AND d.branch = w.branch"
        " WHERE a.id = ? AND d.drifting = 1", (root_id,)).fetchone() is not None


def supervisors(db: DB, ws: Workspace) -> list[Agent]:
    """Live session owners, including supervisors in another attached repo."""
    roots = {a.id: a for a in db.list_agents(ws.id) if a.parent_id is None}
    for attached in db.session_repos():
        if attached.repo_root == ws.repo_root and attached.branch == ws.branch:
            if root := db.get_agent(attached.root_id):
                roots[root.id] = root
    return sorted((a for a in roots.values()
                   if a.parent_id is None and a.status != "done" and a.dismissed_at is None),
                  key=lambda a: a.created_at)


def _tell(db: DB, ws: Workspace, text: str, *, only_busy: bool = False) -> None:
    """Tell the session's newest supervisor, including an attached checkout's owner."""
    from brindle import autopilot

    roots = supervisors(db, ws)
    if roots and (not only_busy or roots[-1].status in autopilot.BUSY):
        try:
            agents.send_message(db, roots[-1].id, text)
        except agents.AgentError:
            pass


def _record(db: DB, ws: Workspace, sha: str, state: str, files: list[str] | None = None,
            tell: str | None = None) -> None:
    """Keep the branch's sync state and report conflicts or dirty checkouts once per origin commit."""
    same, root = f"{paths.sql_same('repo_root')} AND branch = ?", paths.sql_arg(ws.repo_root)
    row = db.conn.execute(f"SELECT told_sha FROM session_sync WHERE {same} ORDER BY updated_at DESC LIMIT 1",
                          (root, ws.branch)).fetchone()
    told = row["told_sha"] if row else None
    if tell and told != sha:
        _tell(db, ws, tell)
        told = sha
    # One row per branch: one kept in another spelling of the folder is replaced too.
    db.conn.execute(f"DELETE FROM session_sync WHERE {same}", (root, ws.branch))
    db.conn.execute(
        "INSERT INTO session_sync (repo_root, branch, upstream_sha, state, files, told_sha, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (paths.native(ws.repo_root), ws.branch, sha, state, json.dumps(files) if files else None, told, time.time()))


def tell_refused_fetches(db: DB) -> None:
    """Each live session's supervisor hears once that a repo it works in no
    longer refreshes on its own (git.fetch_refused), and again only if that
    starts over after origin answered: a poll's refusals add nothing."""
    rows = db.conn.execute(_FETCH_RECIPIENTS).fetchall()
    told = {(r["root_id"], paths.key(r["repo_root"])) for r in db.conn.execute(
        "SELECT root_id, repo_root FROM fetch_refused_notices")}
    for row in rows:
        key = (row["root_id"], paths.key(row["repo_root"]))
        if not git.fetch_refused(row["repo_root"]):
            if key in told:
                db.conn.execute(f"DELETE FROM fetch_refused_notices WHERE root_id = ? AND {paths.sql_same('repo_root')}",
                                (row["root_id"], paths.sql_arg(row["repo_root"])))
                told.discard(key)
        elif key not in told:
            try:
                agents.send_message(db, row["root_id"], (
                    f"brindle can't refresh origin in {row['repo_root']} on its own: origin wants credentials, "
                    "and background fetches never ask for them (no keychain dialogs). New branches and syncs "
                    "use origin as last fetched, so they may be behind it. `git fetch origin` refreshes it now "
                    "(run by hand or in a pane, it may ask for credentials). For github.com, connecting GitHub "
                    "to brindle (Settings, or `brindle github connect`) lets brindle refresh it itself with its "
                    "own sign-in. So does an SSH remote with its key in ssh-agent. On macOS, so does gh signed "
                    "in to github.com with "
                    "its token in gh's config file (`gh auth login --insecure-storage`, which keeps it in plain "
                    "text): a token in the keychain isn't used here, as reading it could raise a dialog."))
            except agents.AgentError:
                continue
            db.conn.execute("INSERT INTO fetch_refused_notices (root_id, repo_root, told_at) VALUES (?, ?, ?)",
                            (row["root_id"], paths.native(row["repo_root"]), time.time()))
            # Two recipient rows can spell one folder differently: tell once.
            told.add(key)


def session_checkout(db: DB, ws: Workspace) -> Workspace | None:
    """The session checkout ``ws`` (a worker's branch) merges into, if its
    base is a session's branch."""
    if not ws.base_branch:
        return None
    for w in db.find_workspaces(ws.repo_root):
        if (w.id != ws.id and w.branch == ws.base_branch
                and (any(a.parent_id is None for a in db.list_agents(w.id)) or supervisors(db, w))):
            return w
    return None


def sync(db: DB, ws: Workspace, *, checks: bool = True, idle: bool = False,
         require_landing: bool = False) -> Outcome | None:
    """Fetch ``origin/<default>`` and merge it into the session checkout
    ``ws`` (see the module doc). None when ``ws`` keeps up with nothing or
    git failed; ``busy`` while another merge into the branch holds it. With
    ``checks``, an active sync releases any checks owed on the changes brought in.
    ``idle`` uses the sweep's fetched ref and rechecks quietness under the locks.
    ``require_landing`` lets a poll trigger a merge only when it resolves a landing."""
    default = upstream(ws)
    if default is None or git.current_branch(ws.path) != ws.branch:
        return None
    if not idle:
        fetch(ws.repo_root, default)
    from brindle import pipeline

    try:
        with pipeline.base_lock(ws.repo_root, ws.branch, wait=False):
            with git.checkout_lock(ws.path):
                if git.current_branch(ws.path) != ws.branch:
                    return None
                if not _recover_sync_check_intent(db, ws, idle=idle):
                    return Outcome("busy")
                landed = _land_merged_prs(db, ws)
                if require_landing and not landed:
                    return None
                if _awaiting_landing(db, ws):
                    return Outcome("pending", f"waiting to learn how {ws.branch}'s merged PR landed on origin/{default}")
                if git.current_branch(ws.path) != ws.branch:
                    return None
                out = _sync_locked(db, ws, default, idle=idle, checks=checks)
                # Activity can arrive after the sweep's quietness check but before
                # the range is saved, when the activity handler would find no work.
                release = checks and (not idle or (out.state == "synced" and not out.same_tree
                                                   and not _quiet(db, ws)))
            if checks and not idle and out.state == "synced" and not out.same_tree and out.new_sha:
                _schedule_milestone_rechecks(db, ws, out.new_sha)
    except BlockingIOError:
        return Outcome("busy", f"a merge into {ws.branch} is under way; brindle syncs it with "
                               f"origin/{default} at the next merge")
    except git.GitError:
        log.exception("brindle: couldn't sync %s with origin/%s", ws.branch, default)
        return None
    if release:
        start_checks(db, ws)
    if out.state == "synced" and out.text:
        _tell(db, ws, out.text, only_busy=True)
    return out


def _sync_locked(db: DB, ws: Workspace, default: str, *, idle: bool = False, checks: bool = True) -> Outcome:
    d = drift(ws, default)
    if d is None:
        return Outcome("up_to_date")
    if not d.behind:
        _record(db, ws, d.sha, "synced")
        return Outcome("up_to_date", checked=(d.head, d.sha) if d.head else None)
    if idle and not _quiet(db, ws):
        return Outcome("busy")
    if git.dirty_files(ws.path, tracked_only=True):
        text = (f"origin/{default} has {d.behind} commit(s) {ws.branch} lacks{_both(d)}. Its checkout has "
                "uncommitted changes, so brindle didn't merge it in: commit them, and brindle syncs "
                f"at the next merge into {ws.branch}.")
        _record(db, ws, d.sha, "behind", tell=text)
        return Outcome("behind", text)
    before = git.out(["rev-parse", "HEAD"], ws.path)
    db.conn.execute(
        "INSERT INTO session_sync_check_intents (workspace_id, branch, old_sha, upstream_sha, checks, attempts)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(workspace_id, branch) DO UPDATE SET upstream_sha=excluded.upstream_sha,"
        " checks=MAX(session_sync_check_intents.checks, excluded.checks),"
        " attempts=COALESCE(session_sync_check_intents.attempts, excluded.attempts)",
        (ws.id, ws.branch, before, d.sha, checks, 0 if checks and not idle else None))
    try:
        files = _replay_squashes(db, ws, d.sha)
        new, files = (before, files) if files else git.merge_local_base(ws.path, d.sha, no_ff=True)
    except Exception:
        _discard_unapplied_sync_check_intent(db, ws)
        raise
    if files:
        _discard_unapplied_sync_check_intent(db, ws)
        text = (f"origin/{default} has {d.behind} commit(s) {ws.branch} lacks, and merging it conflicts in: "
                f"{', '.join(files)}. Brindle will try to queue a resolver for when the session is quiet. "
                f"Merges into {ws.branch} are refused until it is synced (a branch that contains "
                f"{d.sha[:8]} still merges), or resolve it in {ws.path}.")
        _record(db, ws, d.sha, "conflict", files, tell=text)
        _queue_resolver(db, ws, d, files)
        bus.publish_ws(db, "conflict", ws, files=files, source="session_sync", branch=ws.branch)
        return Outcome("conflict", text, before, files=files, checked=(d.head, d.sha) if d.head else None)
    settled = _finish_sync_check_intent(db, ws, new, d.sha)
    text = (f"brindle merged origin/{default} into {ws.branch} ({d.behind} new commit(s), "
            f"now at {new[:8]}){_both(d)}.")
    _record(db, ws, d.sha, "synced")
    return replace(settled, text=None if idle else text, checked=(new, d.sha))


# -- squashes -------------------------------------------------------------------


def record_squash(db: DB, ws: Workspace, squash_sha: str, covers_sha: str) -> bool:
    """Record that ``squash_sha`` on the default branch carries the session's
    ``covers_sha`` (a PR the forge squashed or rebased). A merge commit,
    which already has ``covers_sha`` as an ancestor, needs nothing."""
    if (not git.ok(["cat-file", "-e", f"{squash_sha}^{{commit}}"], ws.path)
            or git.ok(["merge-base", "--is-ancestor", covers_sha, squash_sha], ws.path)):
        return False
    # One row per squash: one kept in another spelling of the folder is replaced too.
    db.conn.execute(f"DELETE FROM session_squashes WHERE {paths.sql_same('repo_root')} AND squash_sha = ?",
                    (paths.sql_arg(ws.repo_root), squash_sha))
    db.conn.execute("INSERT INTO session_squashes (repo_root, branch, squash_sha, covers_sha,"
                    " recorded_at) VALUES (?, ?, ?, ?, ?)",
                    (paths.native(ws.repo_root), ws.branch, squash_sha, covers_sha, time.time()))
    return True


def verified_squashes(db: DB, ws: Workspace, ref: str, head: str = "HEAD") -> Iterator[tuple[str, str]]:
    """Landings on ``ref`` proven to carry the recorded session history.

    A record alone isn't proof: edits on the forge may differ from the
    session's changes. Replay and drift must agree on which history landed.
    """
    rows = db.conn.execute(f"SELECT squash_sha, covers_sha FROM session_squashes WHERE {paths.sql_same('repo_root')}"
                           " AND branch = ? ORDER BY recorded_at",
                           (paths.sql_arg(ws.repo_root), ws.branch)).fetchall()
    for row in rows:
        squash, covers = row["squash_sha"], row["covers_sha"]
        if (not git.ok(["merge-base", "--is-ancestor", squash, ref], ws.path)
                or not git.ok(["merge-base", "--is-ancestor", covers, head], ws.path)):
            continue
        merged = git.run(["merge-tree", "--write-tree", f"{squash}^1", covers], ws.path, check=False)
        if merged.returncode not in (0, 1):
            raise git.GitError(f"couldn't verify squash landing {squash[:12]}")
        if merged.returncode == 1 or merged.stdout.split()[:1] != [git.out(["rev-parse", f"{squash}^{{tree}}"], ws.path)]:
            continue
        yield squash, covers


def _replay_squashes(db: DB, ws: Workspace, ref: str) -> list[str]:
    """Merge each verified landing the branch lacks: its parent normally,
    then the squash with ``-s ours``. Return conflicting files, else []."""
    # Verification can fail, so finish it before changing the checkout.
    landings = list(verified_squashes(db, ws, ref))
    for squash, covers in landings:
        if git.ok(["merge-base", "--is-ancestor", squash, "HEAD"], ws.path):
            continue
        _new, files = git.merge_local_base(ws.path, f"{squash}^1", no_ff=True)
        if files:
            return files
        git.run([*git.identity_args(ws.path), "merge", "-s", "ours", "--no-edit", "-m",
                 f"Record squash {squash[:8]} of {ws.branch} at {covers[:8]} as merged", squash], ws.path)
    return []


# -- what it blocks ----------------------------------------------------------------


# Ends the brief of a resolver brindle queued itself, before the commit it is for.
_RESOLVER_MARK = "Conflicting origin commit: "


def _queue_resolver(db: DB, ws: Workspace, d: Drift, files: list[str]) -> None:
    """Queue one normal, isolated task; retain failed attempts across syncs.

    Called under the session base lock. A supervisor's explicit merge task
    takes precedence over an automatic one for the same conflict.
    """
    from brindle import autopilot, tasks

    key = (paths.sql_arg(ws.repo_root), ws.branch, d.sha)
    same = f"{paths.sql_same('repo_root')} AND branch=?"
    if db.conn.execute(f"SELECT 1 FROM session_sync_resolvers WHERE {same} AND upstream_sha=?", key).fetchone():
        return
    roots = supervisors(db, ws)
    if not roots:
        return
    owners = {a.id for a in roots}
    previous = {r["task_id"] for r in db.conn.execute(
        f"SELECT task_id FROM session_sync_resolvers WHERE {same}", key[:2])}
    existing = next((t for t in reversed(db.list_tasks(ws.repo_root))
                     if t.caller_id in owners and t.caller_ws_id == ws.id
                     and t.id not in previous
                     and _current_resolver(db, t, d.sha)
                     and d.ref.lower() in t.task_text.lower()
                     and "merg" in t.task_text.lower()
                     and "resolv" in t.task_text.lower()
                     and (d.sha in t.task_text or all(f in t.task_text for f in files)
                          or set(files).issubset(json.loads(t.files or "[]")))), None)
    task_id = existing.id if existing else None
    # Record even a refused attempt: it needs the person, not another sweep.
    db.conn.execute("INSERT INTO session_sync_resolvers (repo_root, branch, upstream_sha, task_id)"
                    " VALUES (?, ?, ?, ?)", (paths.native(ws.repo_root), *key[1:], task_id))
    if existing:
        return
    brief = f"merge {d.ref} into the session branch and resolve the conflict in {', '.join(files)}"
    try:
        decision: dict = {}
        profile, _ = autopilot.choose_profile(db, roots[-1].id, ws.repo_root, task=brief, files=files,
                                              decision=decision)
        task = tasks.enqueue(db, roots[-1], ws, profile, f"{brief}\n\n{_RESOLVER_MARK}{d.sha}.",
                             "assign", isolate=True, branch=None, done_when=None, files=files,
                             depends_on=None, plan_first=False, unanswered=True, agent=decision.get("agent"))
    except (agents.AgentError, autopilot.AutopilotError) as e:
        log.warning("brindle: couldn't queue sync resolver for %s: %s", ws.branch, e)
        return
    db.conn.execute(f"UPDATE session_sync_resolvers SET task_id=? WHERE {same} AND upstream_sha=?",
                    (task.id, *key))
    # Publish its quietness constraint before any sweep may dispatch it.
    tasks.answered(db, [task.id], start=set())


def _current_resolver(db: DB, task: Task, sha: str) -> bool:
    """Prefer explicit commit identity; filenames alone require active work."""
    if sha in task.task_text:
        return True
    if re.search(r"\b[0-9a-fA-F]{40}\b", task.task_text):
        return False
    if task.state in ("pending", "held", "unanswered", "starting"):
        return True
    if task.state != "started" or not task.agent_id:
        return False
    worker = db.get_agent(task.agent_id)
    return bool(worker and worker.dismissed_at is None and worker.status != "failed"
                and not worker.merge_failed and not db.mark(worker.id, "pipeline-escalated")
                and (worker.pipeline or worker.status != "done"))


def settle_resolver(db: DB, task: Task) -> str | None:
    """End a waiting resolver brindle queued itself that has nothing left to do, and say why.
    Once the session's branch has its commit it counts as merged, so tasks waiting on it go on.
    One replaced by a resolver for a later commit is cancelled, unless a task waits on it: that
    would be cancelled too. No message: hearing of it would cost the supervisor a turn. A
    supervisor's own merge task is left alone, as it may ask for more."""
    from brindle import tasks

    row = db.conn.execute("SELECT rowid, repo_root, branch, upstream_sha FROM session_sync_resolvers"
                          " WHERE task_id=?", (task.id,)).fetchone()
    if row is None or f"{_RESOLVER_MARK}{row['upstream_sha']}" not in task.task_text:
        return None
    branch, sha = row["branch"], row["upstream_sha"]
    if git.is_ancestor(row["repo_root"], sha, f"refs/heads/{branch}"):
        state, why = "merged", f"{branch} already contains {sha[:8]}"
    elif any(_task_resolving(db, db.get_task(r["task_id"])) for r in db.conn.execute(
            f"SELECT task_id FROM session_sync_resolvers WHERE {paths.sql_same('repo_root')}"
            " AND branch=? AND rowid>? AND task_id IS NOT NULL",
            (paths.sql_arg(row["repo_root"]), branch, row["rowid"])).fetchall()):
        state, why = "cancelled", f"a later merge of origin into {branch} is queued"
    else:
        return None
    with db.tx() as c:
        waiting = db.list_tasks(state=(tasks.UNANSWERED, *tasks.QUEUED))
        if state == "cancelled" and any(tasks._refers_to(d, task, t.repo_root) for t in waiting
                                        for d in json.loads(t.depends_on or "[]")):
            return None
        if not c.execute("UPDATE tasks SET state=? WHERE id=? AND state='pending'", (state, task.id)).rowcount:
            return None
        c.execute("DELETE FROM task_worker_consents WHERE task_id=?", (task.id,))
    bus.publish(db, f"task.{state}", repo_root=task.repo_root, task_id=task.id, reason=why)
    return why


def resolver_wait(db: DB, task_id: str) -> bool:
    """A sync resolver must wait for the same quiet session as idle sync."""
    row = db.conn.execute("SELECT 1 FROM session_sync_resolvers WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return False
    task = db.get_task(task_id)
    ws = db.get_workspace(task.caller_ws_id) if task else None
    return ws is None or not _quiet(db, ws)


def _resolving(db: DB, ws: Workspace, sha: str) -> bool:
    row = db.conn.execute(f"SELECT task_id FROM session_sync_resolvers WHERE {paths.sql_same('repo_root')}"
                          " AND branch=? AND upstream_sha=?", (paths.sql_arg(ws.repo_root), ws.branch, sha)).fetchone()
    return _task_resolving(db, db.get_task(row["task_id"]) if row and row["task_id"] else None)


def _task_resolving(db: DB, task: Task | None) -> bool:
    """Whether a resolver's task may still bring its commit in."""
    if task is None or task.state in ("cancelled", "failed", "merged"):
        return False
    if task.agent_id:
        worker = db.get_agent(task.agent_id)
        if (worker is None or worker.dismissed_at is not None or worker.status == "failed" or worker.merge_failed
                or db.mark(worker.id, "pipeline-escalated")):
            return False
        if worker.status == "done" and not worker.result and not worker.pipeline:
            return False
    return True


def conflict(db: DB, repo_root: str, branch: str) -> tuple[str, list[str]] | None:
    """(origin commit, files) while ``branch``'s last sync conflicted and it
    still lacks that commit; a branch that has since got it is synced."""
    same = f"{paths.sql_same('repo_root')} AND branch = ?"
    row = db.conn.execute(f"SELECT upstream_sha, files FROM session_sync WHERE {same} AND state = 'conflict'",
                          (paths.sql_arg(repo_root), branch)).fetchone()
    if row is None:
        return None
    if git.ok(["merge-base", "--is-ancestor", row["upstream_sha"], f"refs/heads/{branch}"], repo_root):
        db.writer.conn.execute(f"UPDATE session_sync SET state = 'synced', files = NULL WHERE {same}",
                               (paths.sql_arg(repo_root), branch))
        return None
    return row["upstream_sha"], json.loads(row["files"] or "[]")


def merge_block(db: DB, ws: Workspace) -> str | None:
    """Why ``ws``'s branch can't merge into its base yet: the base is a
    session branch whose sync with the default branch conflicted. A branch
    that already contains that commit (a worker resolving it) merges."""
    if not ws.base_branch or (got := conflict(db, ws.repo_root, ws.base_branch)) is None:
        return None
    sha, files = got
    if git.ok(["merge-base", "--is-ancestor", sha, "HEAD"], ws.path):
        return None
    default = default_branch(ws.repo_root)
    return (f"{ws.base_branch} must be synced with origin/{default} first: merging it conflicts in "
            f"{', '.join(files) or '?'}. Merge origin/{default} ({sha[:8]}) into {ws.branch} and resolve "
            "(a branch that contains it merges), or resolve it in the session's checkout.")


def needs_you(db: DB, ws: Workspace) -> str | None:
    """The session checkout ``ws``'s unresolved sync conflict, for the inbox."""
    if not ws.branch or (got := conflict(db, ws.repo_root, ws.branch)) is None:
        return None
    if _resolving(db, ws, got[0]):
        return None
    return (f"The session's branch conflicts with origin/{default_branch(ws.repo_root)} in: {', '.join(got[1]) or '?'}; "
            "merges into it are blocked until it's synced")


def pr_block(ws: Workspace) -> str | None:
    """Why ``ws``'s branch can't go to a PR yet: ``origin/<default>`` (as last
    fetched) has commits it lacks."""
    default = upstream(ws)
    if default is None:
        return None
    try:
        d = drift(ws, default)
    except git.GitError:
        return None
    if d is None or not d.behind:
        return None
    return (f"origin/{default} has {d.behind} commit(s) {ws.branch} lacks{_both(d)}; "
            f"merge origin/{default} into {ws.branch} before its PR")


# -- events ------------------------------------------------------------------------


def on_pr_merged(db: DB, root_id: str, ws: Workspace, url: str, covers_sha: str | None) -> Outcome | None:
    """Session ``root_id``'s PR from ``ws`` merged on the forge: keep that
    (``session_pr_landings``) until how it landed is known, then sync."""
    if covers_sha and not db.conn.execute(
            f"SELECT 1 FROM session_pr_landings WHERE {paths.sql_same('repo_root')} AND branch = ? AND url = ?",
            (paths.sql_arg(ws.repo_root), ws.branch, url)).fetchone():
        db.conn.execute("INSERT INTO session_pr_landings (root_id, repo_root, branch, url, covers_sha)"
                        " VALUES (?, ?, ?, ?, ?)", (root_id, paths.native(ws.repo_root), ws.branch, url, covers_sha))
    return sync(db, ws)


def unlanded(db: DB) -> list[str]:
    """The sessions with a merged PR whose landing commit isn't known yet."""
    return [r["root_id"] for r in db.conn.execute("SELECT DISTINCT root_id FROM session_pr_landings")]


def resume_landing(db: DB, root_id: str, ws: Workspace) -> Outcome | None:
    """Resume a pending landing when its recorded branch is checked out."""
    row = db.conn.execute(f"SELECT branch FROM session_pr_landings WHERE {paths.sql_same('repo_root')}"
                          " AND root_id = ? AND branch = ? LIMIT 1",
                          (paths.sql_arg(ws.repo_root), root_id, git.current_branch(ws.path))).fetchone()
    if row:
        pr_ws = replace(ws, branch=row["branch"])
        return sync(db, pr_ws, require_landing=True)
    return None


def _land_merged_prs(db: DB, ws: Workspace) -> bool:
    """Look up how each merged PR of ``ws``'s branch landed and record a
    squash: True when any became known. A lookup that fails keeps the PR for
    the next event however many times it failed (only the sync stops waiting
    on it, after MAX_LANDING_LOOKUPS), so a squash learnt late still counts."""
    from brindle import workspaces

    same = f"{paths.sql_same('repo_root')} AND branch = ?"
    rows = db.conn.execute(f"SELECT url, covers_sha FROM session_pr_landings WHERE {same}",
                           (paths.sql_arg(ws.repo_root), ws.branch)).fetchall()
    known = False
    for row in rows:
        key = (paths.sql_arg(ws.repo_root), ws.branch, row["url"])
        landed = workspaces.pull_request_merge_commit(row["url"], ws.path)
        here = bool(landed) and git.ok(["cat-file", "-e", f"{landed}^{{commit}}"], ws.path)
        if landed and not here and (default := upstream(ws)):
            here = fetch(ws.repo_root, default) and git.ok(["cat-file", "-e", f"{landed}^{{commit}}"], ws.path)
        if not here:
            db.conn.execute(f"UPDATE session_pr_landings SET attempts = attempts + 1 WHERE {same} AND url = ?", key)
            continue
        if git.current_branch(ws.path) != ws.branch:
            return known
        record_squash(db, ws, landed, row["covers_sha"])
        db.conn.execute(f"DELETE FROM session_pr_landings WHERE {same} AND url = ?", key)
        known = True
    return known


def _awaiting_landing(db: DB, ws: Workspace) -> bool:
    """A merged PR the sync still waits to learn the landing of."""
    return db.conn.execute(f"SELECT 1 FROM session_pr_landings WHERE {paths.sql_same('repo_root')}"
                           " AND branch = ? AND attempts < ?",
                           (paths.sql_arg(ws.repo_root), ws.branch, MAX_LANDING_LOOKUPS)).fetchone() is not None


def on_session_start(db: DB, ws: Workspace) -> str | None:
    """A session starting or resuming in ``ws``: pull the default branch in
    before any worker starts. What the person should hear, or None:
    what it merged, or that uncommitted changes kept it from merging. Anything
    else asks nothing of them: brindle queues a resolver or tries again, and a
    conflict that isn't getting resolved is in the Inbox (``needs_you``)."""
    try:
        out = sync(db, ws)
    except Exception:  # noqa: BLE001 - a session always starts
        log.exception("brindle: syncing %s at start failed", ws.branch)
        return None
    if out and out.state == "behind":
        return (f"{ws.path} has uncommitted changes, so brindle didn't bring in the latest "
                f"{default_branch(ws.repo_root)}. Commit them, and brindle does it at the session's next merge.")
    return out.text if out and out.state == "synced" else None


# -- checks after a sync ------------------------------------------------------------


def _detach(args: list[str]) -> None:
    from brindle import gates

    claim = args[-1]
    if pidctl.WINDOWS:
        # LockFileEx locks do not transfer to a child. An empty delete-on-close
        # file inherited as stdin stays present until the last handle closes.
        path = gates._marker_file("sync-check-child", claim)
        fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_TEMPORARY, 0o600)  # mode-ok: always empty, no secret
        try:
            spawn.detach(args, stdin=fd)
        finally:
            os.close(fd)
    else:
        # flock belongs to the open file description. Closing our descriptor
        # leaves the lock with the child until it exits, even before Python starts.
        with filelock.locked(gates._marker_file("sync-check-job", claim), shared=True) as fd:
            spawn.detach(args, pass_fds=(fd,))


_CHECK_DISPATCH_JOIN = (
    " FROM session_sync_checks c LEFT JOIN session_sync_check_dispatch d"
    " ON d.workspace_id=c.workspace_id AND d.branch=c.branch"
)


def _pending_check(db: DB, ws: Workspace):
    return db.conn.execute(
        "SELECT c.old_sha, c.new_sha, c.milestone_base, c.claim, c.released,"
        " COALESCE(d.attempts, 0) AS attempts"
        + _CHECK_DISPATCH_JOIN + " WHERE c.workspace_id=? AND c.branch=?", (ws.id, ws.branch)).fetchone()


def _save_check_dispatch(db: DB, ws: Workspace, attempts: int) -> None:
    db.conn.execute(
        "INSERT INTO session_sync_check_dispatch (workspace_id, branch, attempts) VALUES (?,?,?)"
        " ON CONFLICT(workspace_id, branch) DO UPDATE SET attempts=excluded.attempts", (ws.id, ws.branch, attempts))


def _sync_check_intent(db: DB, ws: Workspace):
    return db.conn.execute("SELECT old_sha, upstream_sha, checks, attempts FROM session_sync_check_intents"
                           " WHERE workspace_id=? AND branch=?", (ws.id, ws.branch)).fetchone()


def _discard_unapplied_sync_check_intent(db: DB, ws: Workspace) -> None:
    """Clear a failed attempt only when the checkout is still at its original base."""
    try:
        if git.current_branch(ws.path) != ws.branch:
            return
        head = git.head(ws.path)
    except (OSError, git.GitError):
        return   # The next recovery can verify the checkout.
    db.conn.execute("DELETE FROM session_sync_check_intents WHERE workspace_id=? AND branch=? AND old_sha=?",
                    (ws.id, ws.branch, head))


def _recover_sync_check_intent(db: DB, ws: Workspace, *, idle: bool = False) -> bool:
    """Recover the range under the sync locks. False parks an idle sync until use."""
    intent = _sync_check_intent(db, ws)
    if intent is None:
        return True
    if idle and intent["attempts"] is not None and not _attempt_sync_check_intent(db, ws):
        return False
    head, before = git.head(ws.path), intent["old_sha"]
    path = (git.out(["rev-list", "--first-parent", "--parents", "--reverse", f"{before}..{head}"], ws.path)
            if head != before else "")
    history = [entry.split() for entry in path.splitlines()]
    if not history or history[0][1:2] != [before]:
        db.conn.execute("DELETE FROM session_sync_check_intents WHERE workspace_id=? AND branch=?",
                        (ws.id, ws.branch))
        return True
    upstream_sha = intent["upstream_sha"]
    if not _check_range_contains(ws, upstream_sha, head):
        return True   # A partial squash replay may already have advanced HEAD.
    # Along the first-parent chain, upstream remains contained after it first lands.
    # Keep later worker commits outside the recovered check range.
    first = bisect_left(history, True, key=lambda entry: _check_range_contains(ws, upstream_sha, entry[0]))
    _finish_sync_check_intent(db, ws, history[first][0], upstream_sha)
    return True


def _attempt_sync_check_intent(db: DB, ws: Workspace) -> bool:
    return bool(db.conn.execute(
        "UPDATE session_sync_check_intents SET attempts=attempts+1 WHERE workspace_id=? AND branch=?"
        " AND attempts<?", (ws.id, ws.branch, MAX_CHECK_ATTEMPTS)).rowcount)


def _finish_sync_check_intent(db: DB, ws: Workspace, new_sha: str, upstream_sha: str) -> Outcome:
    try:
        trees = git.out(["rev-parse", f"{new_sha}^{{tree}}", f"{upstream_sha}^{{tree}}"], ws.path).splitlines()
    except git.GitError:
        trees = []   # A completed merge still needs a check if its tree couldn't be compared.
    same_tree = len(trees) == 2 and trees[0] == trees[1]
    with db.tx() as c:
        intent = _sync_check_intent(db, ws)
        if intent is None:
            return Outcome("synced", new_sha=new_sha, same_tree=same_tree)
        out = Outcome("synced", old_sha=intent["old_sha"], new_sha=new_sha, same_tree=same_tree)
        _record_checks(db, ws, out, checks=bool(intent["checks"]), release=intent["attempts"] is not None)
        c.execute("DELETE FROM session_sync_check_intents WHERE workspace_id=? AND branch=?", (ws.id, ws.branch))
    return out


def _record_checks(db: DB, ws: Workspace, out: Outcome, *, checks: bool, release: bool) -> None:
    """Under the sync's branch lock, replace the target while preserving the unchecked base."""
    if not out.old_sha or not out.new_sha:
        return
    job = _pending_check(db, ws)
    extends = False
    if job is not None:
        try:
            extends = _check_range_contains(ws, job["new_sha"], out.new_sha)
        except git.GitError:
            # The merge already happened. Keep both ranges when Git cannot compare them.
            extends = True
    if out.same_tree:
        # The new tree needs no repo checks. An earlier milestone range can still be owed.
        if extends and job["milestone_base"] is not None:
            db.conn.execute("UPDATE session_sync_checks SET old_sha=NULL,"
                            " released=MAX(released, claim IS NOT NULL, ?), claim=NULL"
                            " WHERE workspace_id=? AND branch=?", (release, ws.id, ws.branch))
        elif job:
            db.conn.execute("DELETE FROM session_sync_checks WHERE workspace_id=? AND branch=?", (ws.id, ws.branch))
    elif checks or extends:
        old_sha = job["old_sha"] if extends else None
        milestone_base = job["milestone_base"] if extends else None
        db.conn.execute(
            "INSERT INTO session_sync_checks (workspace_id, branch, old_sha, new_sha, milestone_base, released)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(workspace_id, branch) DO UPDATE SET new_sha=excluded.new_sha, claim=NULL,"
            " old_sha=excluded.old_sha, milestone_base=excluded.milestone_base,"
            " released=MAX(CASE WHEN ? THEN MAX(session_sync_checks.released, session_sync_checks.claim IS NOT NULL)"
            " ELSE 0 END, excluded.released)",
            (ws.id, ws.branch, old_sha or out.old_sha, out.new_sha, milestone_base or out.old_sha,
             release, extends))
        if not extends and job is not None:
            db.conn.execute("DELETE FROM session_sync_check_dispatch WHERE workspace_id=? AND branch=?",
                            (ws.id, ws.branch))
    elif job:
        db.conn.execute("DELETE FROM session_sync_checks WHERE workspace_id=? AND branch=?", (ws.id, ws.branch))


def _check_range_contains(ws: Workspace, old_sha: str, new_sha: str) -> bool:
    """Drop a saved range only when Git confirms it is obsolete."""
    result = git.run(["merge-base", "--is-ancestor", old_sha, new_sha], ws.path, check=False)
    if result.returncode not in (0, 1):
        raise git.GitError(result.stderr)
    return result.returncode == 0


def _schedule_milestone_rechecks(db: DB, ws: Workspace, new_sha: str) -> bool:
    """Under the branch lock, return true once this target's milestone handoff is settled."""
    from brindle import autopilot

    job = _pending_check(db, ws)
    if job is None or job["new_sha"] != new_sha or job["milestone_base"] is None:
        return True
    try:
        autopilot.recheck_after_merge(db, ws, job["milestone_base"], new_sha)
    except Exception:
        log.exception("couldn't schedule milestone rechecks after syncing %s", ws.branch)
        return False
    db.conn.execute("UPDATE session_sync_checks SET milestone_base=NULL"
                    " WHERE workspace_id=? AND branch=? AND new_sha=?", (ws.id, ws.branch, new_sha))
    return True


def on_session_use(db: DB, root_id: str) -> None:
    """Release saved work without starting a process on the message path."""
    checkouts = (
        "SELECT w.id, w.branch FROM workspaces w"
        " JOIN agents a ON a.workspace_id=w.id WHERE a.id=? AND a.parent_id IS NULL"
        " UNION SELECT w.id, w.branch FROM workspaces w"
        " JOIN session_repos r ON path_key(r.repo_root)=path_key(w.repo_root)"
        " JOIN session_repo_branches b ON b.root_id=r.root_id AND b.alias=r.alias AND b.branch=w.branch"
        " WHERE r.root_id=?")
    args = (root_id, root_id)
    if db.conn.execute(
        "WITH current_checkouts AS (" + checkouts + ")"
        " SELECT 1 FROM session_sync_check_intents i JOIN current_checkouts w ON i.workspace_id=w.id AND i.branch=w.branch"
        " WHERE i.attempts IS NULL OR i.attempts>=?"
        " UNION ALL SELECT 1" + _CHECK_DISPATCH_JOIN
        + " JOIN current_checkouts w ON c.workspace_id=w.id AND c.branch=w.branch"
        " WHERE c.claim IS NULL AND (c.released=0 OR d.attempts>=?) LIMIT 1",
        (*args, MAX_CHECK_ATTEMPTS, MAX_CHECK_ATTEMPTS)).fetchone():
        _release_checks(db, checkouts, args)


def _release_checks(db: DB, checkouts: str, args: tuple[str, str]) -> None:
    scope = f"(workspace_id, branch) IN ({checkouts})"
    # Visit the intent first so a concurrent conversion to a job cannot miss the release.
    db.conn.execute(f"UPDATE session_sync_check_intents SET attempts=0 WHERE {scope}"
                    " AND (attempts IS NULL OR attempts>=?)", (*args, MAX_CHECK_ATTEMPTS))
    db.conn.execute(f"DELETE FROM session_sync_check_dispatch WHERE {scope} AND attempts>=?"
                    " AND (workspace_id, branch) IN (SELECT workspace_id, branch FROM session_sync_checks WHERE claim IS NULL)",
                    (*args, MAX_CHECK_ATTEMPTS))
    db.conn.execute(f"UPDATE session_sync_checks SET released=1 WHERE {scope} AND released=0 AND claim IS NULL", args)


def _check_claim_alive(claim: str) -> bool:
    from brindle import gates

    if gates.marked("sync-check-job", claim):
        return True
    if not pidctl.WINDOWS:
        return False
    try:
        gates._marker_file("sync-check-child", claim).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        # An open delete-on-close file can be inaccessible by name.
        pass
    return True


def recover_dispatched_checks(db: DB) -> None:
    """Release claims after both the dispatcher and its helper have gone."""
    rows = db.conn.execute("SELECT workspace_id, claim FROM session_sync_checks"
                           " WHERE claim IS NOT NULL").fetchall()
    for row in rows:
        if not _check_claim_alive(row["claim"]):
            _clear_check_claim(db, row["workspace_id"], row["claim"])


def _recover_released_sync_check_intents(db: DB) -> None:
    """Recover released work even if the checkout is too busy for an idle merge."""
    from brindle import pipeline

    rows = db.conn.execute("SELECT workspace_id, branch FROM session_sync_check_intents"
                           " WHERE attempts<?", (MAX_CHECK_ATTEMPTS,)).fetchall()
    for row in rows:
        ws = db.get_workspace(row["workspace_id"])
        if ws is None or ws.branch != row["branch"]:
            continue
        try:
            with pipeline.base_lock(ws.repo_root, ws.branch, wait=False):
                if db.get_workspace(ws.id) == ws and _attempt_sync_check_intent(db, ws):
                    with git.checkout_lock(ws.path, 0):
                        if git.current_branch(ws.path) == ws.branch:
                            _recover_sync_check_intent(db, ws)
        except (OSError, git.GitError):
            log.debug("couldn't recover the saved sync range for %s", ws.branch, exc_info=True)


def dispatch_released_checks(db: DB) -> None:
    """The daemon starts work the session has released, even after a restart."""
    _dispatch_check_notices(db)
    _recover_released_sync_check_intents(db)
    rows = db.conn.execute(
        "SELECT c.workspace_id, c.branch, c.new_sha" + _CHECK_DISPATCH_JOIN
        + " WHERE c.claim IS NULL AND c.released=1 AND COALESCE(d.attempts, 0)<?", (MAX_CHECK_ATTEMPTS,)).fetchall()
    if not rows or spawn.room() < 1:
        return
    for row in rows:
        ws = db.get_workspace(row["workspace_id"])
        if ws is not None and ws.branch == row["branch"]:
            start_checks(db, ws, released_sha=row["new_sha"])


def start_checks(db: DB, ws: Workspace, *, released_sha: str | None = None) -> None:
    from brindle import gates
    from brindle.providers import own_invocation

    try:
        if released_sha is None:
            _release_checks(db, "SELECT ?, ?", (ws.id, ws.branch))
        if (job := _pending_check(db, ws)) is not None and job["claim"] is None:
            sha = job["new_sha"]
            if job["released"] != 1 or job["attempts"] >= MAX_CHECK_ATTEMPTS:
                return
            if released_sha is not None and sha != released_sha:
                return
            attempts = job["attempts"] + 1
            claim = secrets.token_hex(16)
            # Cover the claim before it is visible to another sweep and until the child inherits coverage.
            with ExitStack() as held:
                try:
                    held.enter_context(gates.marker("sync-check-job", claim))
                except Exception:
                    with db.tx():
                        if _pending_check(db, ws) == job:
                            _save_check_dispatch(db, ws, attempts)
                    raise
                with db.tx() as c:
                    if _pending_check(db, ws) != job:
                        return
                    c.execute("UPDATE session_sync_checks SET claim=? WHERE workspace_id=? AND branch=?",
                              (claim, ws.id, ws.branch))
                    _save_check_dispatch(db, ws, attempts)
                try:
                    _detach([*own_invocation(), "_session-sync-checks", ws.id, sha, claim])
                except Exception:
                    _clear_check_claim(db, ws.id, claim)
                    raise
    except Exception:
        log.exception("couldn't start sync checks for %s", ws.branch)


def _clear_check_claim(db: DB, ws_id: str, claim: str) -> None:
    db.conn.execute("UPDATE session_sync_checks SET claim=NULL, released=1 WHERE workspace_id=? AND claim=?",
                    (ws_id, claim))


def run_checks(db: DB, ws_id: str, new_sha: str, claim: str) -> str | None:
    """Consume one dispatch, keeping the range if this helper cannot finish."""
    from brindle import gates

    with ExitStack() as held:
        try:
            held.enter_context(gates.marker("sync-check-job", claim))
            return _run_checks(db, ws_id, new_sha, claim)
        finally:
            _clear_check_claim(db, ws_id, claim)


def _prepare_check_notice(
    db: DB, recipient: Agent, *, panes_by_server: dict[str | None, tmux.PaneSnapshot | None] | None = None,
) -> tuple[Agent, bool] | None:
    from brindle import identity_lock

    try:
        identity_lock.ensure(recipient)
        if panes_by_server is None:
            agents._ensure_message_recipient(db, recipient)
        else:
            if not agents.runs_process(recipient) or not recipient.tmux_window:
                return None
            server = recipient.tmux_server or None
            if server not in panes_by_server:
                panes_by_server[server] = None
                panes_by_server[server] = tmux.list_panes(server=server)
            panes = panes_by_server[server]
            if panes is None or not agents.is_alive(recipient, panes):
                return None
        return recipient, agents.pulls_messages(db, recipient)
    except agents.AgentError:
        return None
    except Exception as exc:
        log.warning("couldn't prepare sync check notice for %s (%s)", recipient.id, type(exc).__name__)
        return None


def _dispatch_check_notices(db: DB, *, notice_id: int | None = None) -> None:
    """Move completed failures to the checkout's current supervisor."""
    from brindle import pipeline

    query = "SELECT * FROM session_sync_check_notices"
    if notice_id is None:
        rows = db.conn.execute(query + " ORDER BY id").fetchall()
    else:
        rows = db.conn.execute(query + " WHERE id=?", (notice_id,)).fetchall()
    panes_by_server = {} if notice_id is None else None
    prepared: dict[str, tuple[Agent, bool] | None] = {}
    for row in rows:
        ws = db.get_workspace(row["workspace_id"])
        if ws is None or ws.branch != row["branch"]:
            continue
        roots = supervisors(db, ws)
        if not roots:
            continue
        root = roots[-1]
        if root.id not in prepared:
            prepared[root.id] = _prepare_check_notice(db, root, panes_by_server=panes_by_server)
        if (notice := prepared[root.id]) is None or notice[0] != root:
            continue
        recipient, pull = notice
        try:
            with pipeline.base_lock(ws.repo_root, ws.branch, wait=False):
                current = _check_range_contains(ws, row["new_sha"], f"refs/heads/{ws.branch}")
                with db.tx() as c:
                    roots = supervisors(db, ws)
                    if db.get_workspace(ws.id) != ws or not roots or roots[-1] != recipient:
                        continue
                    if not c.execute("DELETE FROM session_sync_check_notices WHERE id=?", (row["id"],)).rowcount:
                        continue
                    if current:
                        queued = agents.queue_system_message(db, recipient, row["body"], pull=pull)
        except (OSError, git.GitError):
            log.debug("couldn't verify the saved sync check failure for %s", ws.branch, exc_info=True)
            continue
        if current:
            agents.hand_over_system_message(db, recipient, queued)


def _run_checks(db: DB, ws_id: str, new_sha: str, claim: str) -> str | None:
    """Scope repo checks to the saved sync diff and run them on the live checkout.

    A pass covers that diff as exercised on the checkout during the run. Later
    commits that retain the sync target can coexist with the run and are outside
    its saved scope. A rewrite that removes the target invalidates the result.
    """
    from brindle import autopilot, check_share, gates, pipeline, workspaces

    ws = db.get_workspace(ws_id)
    if ws is None or (job := _pending_check(db, ws)) is None or (job["new_sha"], job["claim"]) != (new_sha, claim):
        return None
    owner = check_share.owning_session(db, ws)

    def superseded() -> bool:
        # Gates polls this while a command runs. Keep Git reads at command boundaries.
        pending = _pending_check(db, ws)
        return (db.get_workspace(ws_id) != ws or pending is None
                or (pending["new_sha"], pending["claim"]) != (new_sha, claim))

    def can_check() -> bool:
        return (not superseded() and git.current_branch(ws.path) == ws.branch
                and git.is_ancestor(ws.path, new_sha, "HEAD"))

    old_sha = job["old_sha"]
    failed: list[str] = []
    text = None
    notice = None
    failure_id = None
    queued = None
    with ExitStack() as held:
        held.enter_context(gates.marker("sync-check", ws_id, shared=False))
        if owner:
            held.enter_context(gates.marker("sync-check-session", owner, shared=False))
        if check_share.owning_session(db, ws) != owner:
            return None
        abandoned = not can_check()
        try:
            if not abandoned and old_sha is not None:
                cfg = load_repo_config(ws.repo_root, branch=ws.base_branch)
                checks = cfg.checks if cfg.sync_checks is None else cfg.sync_checks
                if checks:
                    files = _changed(ws, old_sha, new_sha)
                    env = workspaces.workspace_env(ws)
                    for cmd in checks:
                        if not can_check():
                            raise gates.Abandoned(cmd)
                        ok, output = gates.run_checked(db, ws, cmd, env, cfg.check_timeout, cancel=superseded,
                                                       against=(old_sha, files), kind="warm")
                        if not ok:
                            failed.append(f"{cmd}\n{autopilot.tail(output)}")
                    if failed:
                        text = (f"The checks failed after brindle merged origin into {ws.branch}:\n\n"
                                + "\n\n".join(failed)
                                + "\n\nFix them on the session branch (or have a worker do it).")
                    else:
                        text = (f"The checks passed after brindle merged origin into {ws.branch}"
                                f" ({len(files)} file(s) brought in).")
        except gates.Abandoned:
            abandoned = True
        with pipeline.base_lock(ws.repo_root, ws.branch):
            if superseded() or git.current_branch(ws.path) != ws.branch:
                return None
            obsolete = not _check_range_contains(ws, new_sha, "HEAD")
            if not obsolete and abandoned:
                return None
            if obsolete:
                text = None
            elif failed:
                # A later sync may discard the check job once the milestone range is handed off.
                with db.tx() as c:
                    if superseded():
                        return None
                    saved = f"{text}\n\nSync commit {new_sha}."
                    failure_id = c.execute("INSERT INTO session_sync_check_notices"
                                           " (workspace_id, branch, new_sha, body) VALUES (?, ?, ?, ?)",
                                           (ws_id, ws.branch, new_sha, mask(saved))).lastrowid
                    c.execute("UPDATE session_sync_checks SET old_sha=NULL"
                              " WHERE workspace_id=? AND branch=? AND claim=?", (ws_id, ws.branch, claim))
            handed_off = obsolete or _schedule_milestone_rechecks(db, ws, new_sha)
            if text is not None and not failed:
                roots = supervisors(db, ws)
                if roots and roots[-1].status in autopilot.BUSY:
                    notice = _prepare_check_notice(db, roots[-1])
            with db.tx() as c:
                if superseded():
                    return None
                if text is not None and not failed:
                    if notice is not None:
                        recipient, pull = notice
                        roots = supervisors(db, ws)
                        if roots and roots[-1].id == recipient.id:
                            queued = agents.queue_system_message(db, recipient, text, pull=pull)
                        else:
                            notice = None
                    if notice is None and bus.publish_ws(db, "session.sync.checked", ws, branch=ws.branch, ok=True,
                                                         old_sha=old_sha, new_sha=new_sha) is None:
                        return None
                if handed_off:
                    c.execute("DELETE FROM session_sync_checks WHERE workspace_id=? AND branch=? AND claim=?",
                              (ws_id, ws.branch, claim))
                elif not failed:
                    c.execute("UPDATE session_sync_checks SET old_sha=NULL"
                              " WHERE workspace_id=? AND branch=? AND claim=?", (ws_id, ws.branch, claim))
    if failure_id is not None:
        _dispatch_check_notices(db, notice_id=failure_id)
    if notice is not None:
        agents.hand_over_system_message(db, notice[0], queued)
    return text
