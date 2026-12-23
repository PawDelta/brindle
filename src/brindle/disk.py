"""Giving disk space back.

brindle's worktrees, archive, backups and logs only ever grew. This module
takes back what is finished or has aged out, and nothing else:

- worktrees (``trees``, ``storage_report``). Each linked worktree of a repo
  brindle knows is *merged* (its branch is merged or squash-merged into its
  base or the default branch, see ``merged``), *abandoned* (unmerged, no
  commit or checkout in ``stale_branch_days``), or *active*. A merged one
  that brindle made, with no uncommitted changes and no live or paused
  session, is removed whole with its local branch, whose tip is kept under
  ``refs/brindle-archive/<branch>`` first (``remove_tree``). This happens
  hourly from the sweep, once on the first daemon start after the upgrade
  (``upgrade_sweep``) and on ``brindle clean``. An abandoned one is only
  listed, with its size, until someone cleans it (``clean``: one, or every
  abandoned one). A worktree with uncommitted changes is only flagged here;
  ``brindle.worktree_cleanup`` (also hourly) removes a finished one once
  nothing is in it, its changes saved as a patch first, its branch kept;
- ``retain`` keeps the newest ``db_backups`` ``brindle.db.before-*`` copies,
  ages and caps the archive (whole records: a ``<repo>.jsonl`` line with the
  transcripts it names), and rotates brindle's own top-level ``*.log`` files
  past ``log_mb``, never through a symlink or hard link (settings:
  ``retention`` in ~/.brindle/config.json, see ``Retention``). The database
  itself is never touched;
- ``clean_pytest_leftovers`` removes temp folders of dead pytest runs, idle for a
  day, daily and on ``brindle clean``;
- ``low_disk`` holds a new worker, check run or setup while free space is
  under the repo's ``min_free_disk_gb`` (see ``spawn.no_room`` and
  ``workspaces.setup_admitted``);
- a branch is only ever deleted in one ref transaction with its archive ref,
  at the commit it was judged at (``drop_branch``); a worktree with a live
  agent, pane or any process in it is never removed (``live_in``);
- local branches with no worktree: merged ones go with their workspace
  (``workspaces.remove``, tip archived); others nothing uses are only listed
  (``dead_branches``) until ``brindle clean --branches``;
- remote branches are left alone unless ``delete_pushed_branches`` is on
  (``delete_pushed_remote``).

``brindle doctor`` and ``brindle clean --dry-run`` show the report; the
daemon serves it at ``GET /v1/storage`` and cleans at ``POST /v1/storage/clean``."""

from __future__ import annotations

import errno
import getpass
import glob
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from tempfile import gettempdir

from brindle import build_caches, config, filelock, git, paths, private_file, procs

log = logging.getLogger(__name__)

GB = 1024 ** 3
MB = 1024 ** 2
DAY = 86400.0
# Folders of a worktree that rebuild themselves: reported apart in its size.
BUILD_DIRS = frozenset({"target", "node_modules", ".venv", "graphify-out", ".uv-cache"})
BACKUP_GLOB = "brindle.db.before-*"
ARCHIVE_REF = "refs/brindle-archive/"
POOL_PREFIX = "brindle-pool/"           # warm pool worktrees (brindle.pool): never classified
NEVER_INDEX = ".metadata_never_index"   # Spotlight skips a folder holding this file
RETAIN_EVERY = 3600.0                    # the automatic sweep runs at most this often
FRESH = 3600.0                           # a worktree touched this recently is never removed on its own
_RETAINED = ".retained"                  # the sweep's marker in brindle's home
_CACHES_RETAINED = ".caches-retained"    # the shared target sweep's daily marker
# A dead pytest run must also be idle this long: someone may come back to its
# files, and a container's process that shares the temp folder looks dead here.
_PYTEST_QUIET = DAY
UPGRADE_SWEPT = ".disk-swept"            # the one-time upgrade sweep has run

MERGED, ABANDONED, ACTIVE = "merged", "abandoned", "active"


# -- settings ---------------------------------------------------------------------------


@dataclass
class Retention:
    """``retention`` in ~/.brindle/config.json; 0 turns a cap off."""
    db_backups: int = 2             # brindle.db.before-* copies kept, newest first
    archive_days: float = 30.0      # archived transcripts older than this go
    archive_gb: float = 1.0         # and the oldest go while the archive is bigger
    log_mb: float = 10.0            # a log past this is rotated to <name>.1
    stale_branch_days: float = 14.0  # unmerged with no commit this long: abandoned
    cache_gb: float = 30.0          # daily whole-target backstop after the shared cache sweep


def retention() -> Retention:
    r = Retention()
    try:
        raw = config.user_settings().get("retention")
    except ValueError:
        raw = None
    if isinstance(raw, dict):
        for f in fields(r):
            v = raw.get(f.name)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                setattr(r, f.name, type(getattr(r, f.name))(v))
    return r


# -- sizes ------------------------------------------------------------------------------


def size_of(path: str | Path) -> int:
    """Bytes under ``path``, symlinks not followed."""
    p = Path(path)
    try:
        if p.is_symlink() or p.is_file():
            return p.lstat().st_size
    except OSError:
        return 0
    total = 0
    stack = [p]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(Path(e.path))
                else:
                    total += e.stat(follow_symlinks=False).st_size
            except OSError:
                pass
    return total


def human(n: float) -> str:
    return f"{n / GB:.1f} GB" if n >= GB / 10 else f"{n / MB:.0f} MB"


# -- the free-disk guard ----------------------------------------------------------------


def free_bytes(path: str | Path) -> int:
    """Free space on the volume holding ``path`` (or its nearest existing parent)."""
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    return shutil.disk_usage(p).free


def low_disk(repo_root: str | None = None) -> str | None:
    """Why a new worker or check run should wait for disk ("waiting for disk:
    N GB free"), or None. Measured where the repo's worktrees go; the
    threshold is ``min_free_disk_gb`` (0: never wait)."""
    cfg = config.RepoConfig()
    where: Path = config.brindle_home()
    try:
        if repo_root is not None:
            cfg = config.load_repo_config(repo_root)
            where = config.worktree_root(repo_root, cfg)
        else:
            cfg.min_free_disk_gb = config.user_settings().get("min_free_disk_gb", cfg.min_free_disk_gb)
        need = float(cfg.min_free_disk_gb or 0)
    except (ValueError, TypeError):
        need = config.RepoConfig().min_free_disk_gb
    if need <= 0:
        return None
    try:
        free = free_bytes(where)
    except OSError:
        return None
    if free >= need * GB:
        return None
    return (f"waiting for disk: {free / GB:.1f} GB free (under {need:g} GB; "
            "`brindle clean` gives space back)")


# -- worktrees --------------------------------------------------------------------------


def regenerable(path: str | Path) -> list[Path]:
    """The build dirs in worktree ``path``: folders named in ``BUILD_DIRS``
    that git ignores and that hold no tracked file, never a symlink."""
    proc = git.run(["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
                   path, check=False)
    if proc.returncode != 0:
        return []
    found = []
    for entry in proc.stdout.split("\0"):
        p = Path(path) / entry.rstrip("/")
        if entry.endswith("/") and p.name in BUILD_DIRS and not p.is_symlink() and p.is_dir():
            found.append(p)
    return found


def _inside(child: str, parent: str) -> bool:
    if paths.windows():   # one folder, any case, a trailing backslash or not
        child, parent = os.path.normcase(child).rstrip(os.sep), os.path.normcase(parent).rstrip(os.sep)
    return child == parent or child.startswith(parent + os.sep)


def live_check_ignore(repo_root: str | Path, branch: str | None = None) -> frozenset[str]:
    """The process names the repo at ``repo_root`` (its main checkout)
    excuses from the scan (``live_check_ignore``), its shared file read as
    committed on ``branch`` (see ``config.workspace_config``); none when it
    has none or its config can't be read."""
    try:
        return frozenset(str(n) for n in config.load_repo_config(repo_root, branch=branch).live_check_ignore)
    except (OSError, ValueError):
        return frozenset()


def _ignore_for(db, path: str | Path, own=None) -> frozenset[str]:
    """``live_check_ignore`` for removing the worktree at ``path``: from its
    repo's base config (the workspace's repo and base branch, else the main
    checkout's), never from the worktree itself, so a branch can't excuse
    what holds its own worktree."""
    ws = own or db.workspace_by_path(str(path)) or db.workspace_by_path(os.path.realpath(path))
    if ws is not None:
        return live_check_ignore(ws.repo_root, ws.base_branch)
    return live_check_ignore(config.linked_main(path) or path)


def _cwds(ignore: frozenset[str] = frozenset(), why: list | None = None) -> dict[int, str] | None:
    """Every process's folder by pid (``procs.cwds``), resolved; None when
    they can't be inspected. ``ignore``: names a repo's
    ``live_check_ignore`` excuses. ``why``: gets the ``procs.Refused`` that
    made it None, if a process was what couldn't be read. A
    ``procs.Listing``: its ``unread`` as ``procs.cwds`` gave it."""
    from brindle import procs

    try:
        found = procs.cwds(ignore)
        return procs.Listing({pid: os.path.realpath(c) for pid, c in found.items()},
                             getattr(found, "unread", ()))
    except OSError as e:
        log.warning("brindle: can't see which processes use a worktree, so none is removed: %s", e)
        if why is not None and isinstance(e, procs.Refused):
            why.append(e)
        return None


def _its_own(db, ws, keep_session: bool = False, stopping=()) -> tuple[set[int], bool] | None:
    """The processes ``ws``'s removal ends itself, and whether this process
    is among the workspace's own: the pane processes of its own tmux session
    (unless ``keep_session``, which leaves them running), the shells, CLIs
    and brindle plumbing of the agents ``stopping`` (ids the removal stops),
    and this process and its ancestors, the caller doing the removal. What
    any of them started (a dev server, a test run, anything nohup'd past
    kill-session) is not among them, and nor is anything of another
    session. Told apart by command line alone (``procs.is_command``). None
    when the process table can't be read."""
    from brindle import procs, spawn, tmux

    try:
        table = procs.table()
        panes = [pid for pid, _path in tmux.session_panes(ws.tmux_session)]
    except (OSError, spawn.Busy, subprocess.SubprocessError, tmux.TmuxError) as e:
        log.warning("brindle: can't see %s's own processes, so its worktree is kept: %s", ws.id, e)
        return None
    excused = set() if keep_session else {pid for pid in panes if pid in table}
    for pids in procs.agent_pids(list(stopping), None, table).values():
        excused |= {pid for pid in pids if pid in table and not procs.is_command(table[pid], ws.path)}
    theirs = procs.descendants(panes, table) | set(panes)
    for pids in procs.agent_pids([a.id for a in db.list_agents(ws.id)], None, table,
                                 through_ancestors=True).values():
        theirs |= pids
    chain = procs._ancestors(table) & theirs
    return excused | chain, bool(chain)


def live_in(db, path: str | Path, cwds: dict[int, str] | None | bool = False, own=None,
            keep_session: bool = False, stopping=(), why: list | None = None, stops_work: bool = False) -> bool:
    """Whether anything is live in ``path``: a running agent of a workspace
    there, any process whose folder is in it (a detached dev server, a shell
    on any tmux server or terminal, this very process) or a pane of brindle's
    tmux server. ``cwds``: ``_cwds()`` already taken. Unknown counts as live.
    ``own``: the workspace being removed, whose processes its removal ends
    don't count (see ``_its_own``; ``keep_session`` and ``stopping`` say
    what that removal ends), nor do those of them the app's terminal view
    shows (a ``tmux.VIEW_PREFIX`` session), unless someone is attached to
    the session it kills. ``why``: gets the ``procs.Refused`` process that made it
    unknown, if that is why (see ``_cwds``). On Windows, last, whether
    anything holds the folder itself (``_held``): there a process whose
    folder can't be read is left out of the listing (``procs._windows_cwds``),
    and that check, then the rename every Windows removal starts with, keep
    a folder it holds. ``stops_work``: the caller stops agents or a session
    as soon as this says the folder is free, before that rename, so it asks
    right before then; when the listing left such a process out, that
    check walks every folder under ``path`` too (``_held_below``), as one
    in a subfolder holds that subfolder, which the rename alone would find
    only once the work was stopped."""
    from brindle import tmux, workspaces

    real = os.path.realpath(path)
    excused, mine = set(), False
    if own is not None:
        found = _its_own(db, own, keep_session, stopping)
        if found is None:
            return True
        excused, mine = found
    try:
        if not mine and _inside(os.path.realpath(os.getcwd()), real):
            return True
    except OSError:
        pass
    cwds = _cwds(_ignore_for(db, path, own), why) if cwds is False else cwds
    if cwds is None:
        return True
    inside = {pid for pid, c in cwds.items() if pid not in excused and _inside(c, real)}
    # This installation's own tmux server, asked on its socket, is nobody in the worktree: one
    # started before brindle started it from the home folder stays where its first client was.
    if inside and inside - {tmux.server_pid()}:
        return True
    for ws in db.find_workspaces():
        if own is not None and ws.id == own.id:
            continue
        if _inside(os.path.realpath(ws.path), real) and workspaces.live_workers(db, ws):
            return True
    try:
        for name, attached in tmux.list_sessions():
            if own is not None and name == own.tmux_session:
                if attached and not keep_session:
                    return True
                continue
            view = name.startswith(tmux.VIEW_PREFIX)
            for pid, p in tmux.session_panes(name):
                if view and pid in excused:
                    continue   # the app's view links that very pane, which the removal ends
                if p and _inside(os.path.realpath(p), real):
                    return True
    except tmux.TmuxTimeout:
        return True
    return _held(real, [c for pid, c in cwds.items() if pid in excused],
                 below=stops_work and bool(getattr(cwds, "unread", ())))


def _held(real: str, excused_in: list[str], below: bool = False) -> bool:
    """The last check on Windows (``wincwd.held``): whether something holds
    the folder ``real`` itself, which the folder listing may have missed (a
    process of another user, an open handle); unknown counts as held. Not
    asked of a folder that a process the removal ends has as its own: its
    hold would answer. ``below``: every folder under ``real`` is asked too
    (``_held_below``). Never asked elsewhere."""
    from brindle import wincwd

    api = wincwd.API   # set on Windows only
    if api is None:
        return False
    try:
        if below:
            holder = _held_below(api, real, excused_in)
        elif any(_inside(c, real) and _inside(real, c) for c in excused_in):
            holder = None
        else:
            holder = real if api.held(real) else None
    except OSError as e:
        log.warning("brindle: can't tell whether something holds %s, so it is kept: %s", real, e)
        return True
    if holder is not None:
        log.info("brindle: something holds %s open, so %s is kept", holder, real)
    return holder is not None


def _held_below(api, real: str, excused_in: list[str]) -> str | None:
    """The first folder at or under ``real`` that something holds
    (``api.held``), or None: none does. Every folder is asked, none left
    out by its name, except one that a process the removal ends has as its
    own; links and junctions aren't followed (what they lead to isn't in
    ``real``). A folder that can't be listed, or can't be asked about,
    raises OSError: unknown, never "nothing holds it". One CreateFileW per
    folder."""
    pending = [real]
    while pending:
        folder = pending.pop()
        # A folder the removal's own pane is in isn't asked: its hold would answer, and an unread process
        # (one is always there on a real machine) can't be told apart from it, so asking would keep every
        # worktree. One sharing that folder costs only the pane, which the removal ends anyway: Windows
        # then refuses the rename, which keeps the folder whole and says it is in use.
        if not any(_inside(c, folder) and _inside(folder, c) for c in excused_in) and api.held(folder):
            return folder
        with os.scandir(folder) as found:
            for entry in found:
                if entry.is_dir(follow_symlinks=False) and not _reparse_point(entry):
                    pending.append(entry.path)
    return None


def _reparse_point(entry: os.DirEntry) -> bool:
    """A junction or other reparse point. Python 3.11's DirEntry has no
    is_junction and its is_dir(follow_symlinks=False) is true for a
    junction, so this reads the attribute the listing already holds."""
    return _is_reparse(entry.stat(follow_symlinks=False))


def _is_reparse(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


@dataclass
class Tree:
    """One linked worktree in the storage report."""
    path: str
    repo_root: str
    branch: str
    sha: str                    # the branch tip it was classified at
    state: str                  # MERGED, ABANDONED or ACTIVE
    last_activity: float        # its last commit, checkout or creation
    dirty: bool                 # uncommitted changes (untracked files count)
    live: bool                  # a live session or pane, or a paused session that can resume there
    owned: bool                 # brindle made it (a workspace row, or under brindle's worktree roots)
    size: int = 0               # everything under it, build dirs included
    build_size: int = 0         # of which build dirs (BUILD_DIRS)
    workspace_id: str | None = None

    @property
    def reason(self) -> str | None:
        """Why it can't be cleaned, or None."""
        if self.dirty:
            return "it has uncommitted changes"
        if self.live:
            return "a session is live or paused in it"
        if not self.owned:
            return "brindle didn't make it"
        if self.state == ACTIVE:
            return "it is still in use (unmerged, with recent activity)"
        return None

    def to_json(self) -> dict:
        return {**asdict(self), "removable": self.reason is None, "reason": self.reason}


def _gitdir(path: str) -> Path | None:
    try:
        text = (Path(path) / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return Path(text.removeprefix("gitdir:").strip()) if text.startswith("gitdir:") else None


def _last_activity(repo_root: str, path: str, branch: str, rows: list) -> float:
    """The newest of the branch's last commit, the worktree's last checkout
    or commit (its HEAD reflog) and its workspace rows' creation."""
    tip = git.run(["log", "-1", "--format=%ct", f"refs/heads/{branch}"], repo_root, check=False).stdout.strip()
    last = float(tip) if tip.isdigit() else 0.0
    last = max([last, *(w.created_at for w in rows)])
    gitdir = _gitdir(path)
    reflog = gitdir / "logs" / "HEAD" if gitdir else None
    if reflog is not None and reflog.is_file():
        last = max(last, reflog.stat().st_mtime)
    return last


def _owned(repo_root: str, path: str) -> bool:
    try:
        roots = [config.worktree_root(repo_root), config.worktrees_dir()]
    except ValueError:
        roots = [config.worktrees_dir()]
    real = os.path.realpath(path)
    return any(_inside(real, os.path.realpath(r)) for r in roots)


def _real_key(path: str) -> str:
    """What two spellings of one worktree share once links are resolved."""
    return paths.key(os.path.realpath(path))


def trees(db, repo_root: str, now: float | None = None, *, sizes: bool = True,
          only: str | None = None) -> list[Tree]:
    """``repo_root``'s linked worktrees on a branch (not the pool's), classified;
    ``only``: just the one at that path. ``sizes``: measure them (slow)."""
    now = time.time() if now is None else now
    days = retention().stale_branch_days
    default = git.default_branch(repo_root)
    rows: dict[str, list] = {}
    for ws in db.find_workspaces(repo_root):
        rows.setdefault(_real_key(ws.path), []).append(ws)
    out = []
    cwds: list[str] | None | bool = False   # taken once, at the first worktree that needs it
    known: dict[str, frozenset[str]] = {}   # per base: its ancestor branches, one git call each
    for wt in git.list_worktrees(repo_root)[1:]:   # the first is the main checkout
        path, ref = wt.get("worktree", ""), wt.get("branch", "")
        if not path or not ref.startswith("refs/heads/") or not os.path.isdir(path):
            continue
        if only is not None and _real_key(path) != _real_key(only):
            continue
        branch = ref.removeprefix("refs/heads/")
        here = rows.get(_real_key(path), [])
        base = next((w.base_branch for w in here if w.base_branch), None) or default
        if branch.startswith(POOL_PREFIX) or branch in (base, default):
            continue
        # The tip first: whatever is decided below holds for this commit only
        # (a branch that moves on later is refused when it is deleted).
        sha = git.run(["rev-parse", "--verify", "--quiet", ref], repo_root, check=False).stdout.strip()
        if not sha:
            continue
        last = _last_activity(repo_root, path, branch, here)
        recorded = any(db.merged_sha(w.id) == sha for w in here)   # a merge of this very tip
        for b in {base, default}:
            if b not in known:
                known[b] = ancestors(repo_root, b)
        is_merged = (recorded or merged(repo_root, branch, base, known[base])
                     or (base != default and merged(repo_root, branch, default, known[default]))
                     or any(merged_pr(db, w) for w in here))
        if is_merged and (recorded or now - last >= FRESH):
            state = MERGED   # (a branch made a moment ago looks merged too: it has nothing of its own yet)
        elif not is_merged and now - last >= days * DAY:
            state = ABANDONED
        else:
            state = ACTIVE
        try:
            dirty = bool(git.dirty_files(path))
        except git.GitError:
            dirty = True
        paused = any(a.status == "paused" for w in here for a in db.list_agents(w.id))
        if cwds is False:
            cwds = _cwds(live_check_ignore(repo_root))
        t = Tree(path, repo_root, branch, sha, state, last, dirty, paused or live_in(db, path, cwds),
                 bool(here) or _owned(repo_root, path), workspace_id=here[0].id if here else None)
        if sizes:
            t.size = size_of(path)
            t.build_size = sum(size_of(d) for d in regenerable(path))
        out.append(t)
    return out


def _repos(db, here: str | None) -> list[str]:
    """Every repo brindle knows: its workspaces', and any its history names
    (a repo whose workspace rows are all gone still has worktrees on disk)."""
    roots = {ws.repo_root for ws in db.find_workspaces()} | ({here} if here else set())
    roots |= {r[0] for r in db.conn.execute("SELECT DISTINCT repo_root FROM history")}
    # One repo once, however each source spells its folder (paths.key).
    by_key: dict[str, str] = {}
    for r in sorted(r for r in roots if r):
        by_key.setdefault(paths.key(r), r)
    return sorted(r for r in by_key.values() if os.path.isdir(os.path.join(r, ".git")))


def all_trees(db, here: str | None = None, now: float | None = None, *, sizes: bool = True) -> list[Tree]:
    """Every known repo's worktrees, biggest first."""
    out = []
    for root in _repos(db, here):
        try:
            out += trees(db, root, now, sizes=sizes)
        except git.GitError as e:
            log.warning("brindle: couldn't look at %s: %s", root, e)
    return sorted(out, key=lambda t: t.size, reverse=True)


class CantClean(ValueError):
    """A worktree that must stay (the message says why)."""


def remove_tree(db, path: str, *, states: tuple[str, ...] = (MERGED, ABANDONED),
                now: float | None = None) -> dict:
    """Remove the worktree at ``path`` whole, and its local branch, keeping the
    branch's tip under ``refs/brindle-archive/<branch>`` first. Its state is
    looked at again here, so a worktree that changed since a report was
    taken is kept: only one in ``states`` that ``Tree.reason`` lets go.
    Raises ``CantClean`` otherwise. The branch goes only while it is still
    at the tip that was judged (``drop_branch``): one that got a commit
    meanwhile (in teardown, say) is kept, with ``archived`` None and
    ``branch_kept`` saying why. What was removed, as for the route."""
    from brindle import workspaces

    try:
        root = git.main_repo_root(path)
        found = trees(db, root, now, only=path)
    except git.GitError as e:
        raise CantClean(f"{path} isn't a worktree: {e}") from e
    if not found:
        raise CantClean(f"{path} isn't a worktree brindle can clean (none on a branch there)")
    t = found[0]
    if t.reason:
        raise CantClean(f"kept {path}: {t.reason}")
    if t.state not in states:
        raise CantClean(f"kept {path}: it is {t.state}")
    for ws in db.find_workspaces(root):
        if os.path.realpath(ws.path) == os.path.realpath(path):
            try:
                workspaces.remove(db, ws, delete_branch=False, stop=())   # judged from ``trees``: stop nothing
            except workspaces.WorkspaceError as e:
                raise CantClean(f"kept {path}: {e}") from e
    if os.path.isdir(path):
        if live_in(db, path):   # read afresh: ``trees`` walked the whole tree for its size since it looked
            raise CantClean(f"kept {path}: a process is in it now (or that can't be told)")
        git.remove_worktree(root, path)   # never forced: git refuses a dirty one too
    git.run(["worktree", "prune"], root, check=False)
    kept = None
    try:
        drop_branch(root, t.branch, t.sha)
    except git.GitError as e:
        kept = str(e)
        log.info("brindle: kept branch %s: %s", t.branch, e)
    return {"path": t.path, "repo_root": root, "branch": t.branch, "state": t.state, "size": t.size,
            "archived": None if kept else f"{ARCHIVE_REF}{t.branch}", "branch_kept": kept}


def clean(db, *, path: str | None = None, abandoned: bool = False, here: str | None = None) -> dict:
    """The one-step cleanups the app and ``brindle clean`` offer: the
    worktree at ``path`` (merged or abandoned), or every abandoned one.
    ``{"removed": [...], "kept": [{"path", "reason"}]}``."""
    if path:
        targets = [path]
    elif abandoned:
        targets = [t.path for t in all_trees(db, here, sizes=False) if t.state == ABANDONED]
    else:
        raise CantClean("say which worktree (path) or all abandoned ones (abandoned)")
    removed, kept = [], []
    for p in targets:
        try:
            removed.append(remove_tree(db, p))
        except (CantClean, git.GitError) as e:
            kept.append({"path": p, "reason": str(e)})
    return {"removed": removed, "kept": kept}


def sweep_merged(db, now: float | None = None) -> list[dict]:
    """Remove every merged worktree that can go (``remove_tree``), quietly:
    what the hourly sweep and the upgrade sweep do."""
    now = time.time() if now is None else now
    done = []
    for t in all_trees(db, None, now, sizes=False):
        if t.state != MERGED or t.reason or now - t.last_activity < FRESH:
            continue   # (the pipeline removes what it merges itself: this is for what it left)
        try:
            done.append(remove_tree(db, t.path, states=(MERGED,), now=now))
            log.info("brindle: removed merged worktree %s (%s)", t.path, t.branch)
        except (CantClean, git.GitError) as e:
            log.info("brindle: %s", e)
    return done


def upgrade_sweep(db, now: float | None = None) -> list[dict] | None:
    """Once per machine (recorded in ``UPGRADE_SWEPT``), the first time the
    daemon starts after the upgrade that added this: every worktree whose
    branch merged before then goes (``sweep_merged``: squash merges too).
    None when it has run already. Never raises."""
    marker = config.brindle_home() / UPGRADE_SWEPT
    if marker.exists():
        return None
    done: list[dict] = []
    try:
        done = sweep_merged(db, now)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{time.time()}\n")
    except Exception:  # noqa: BLE001 - the daemon must start whatever happens here
        log.exception("brindle: the one-time disk sweep failed")
    return done


# -- branches ---------------------------------------------------------------------------


MERGE_CHECKS = 4   # branches whose squash-merge test runs at once


def ancestors(repo_root: str, base: str) -> frozenset[str]:
    """The local branches already reachable from ``base``, in one git call
    (``merged`` would ask once per branch)."""
    proc = git.run(["for-each-ref", "--merged", f"refs/heads/{base}", "--format=%(refname:short)",
                    "refs/heads/"], repo_root, check=False)
    return frozenset(proc.stdout.split()) if proc.returncode == 0 else frozenset()


def merged(repo_root: str, branch: str, base: str, known: frozenset[str] | None = None) -> bool:
    """Whether every change on ``branch`` is in ``base``: an ancestor, or
    (a squash merge) merging it into ``base`` would change nothing, or
    ``git cherry`` finds each of its commits there. ``known``: ``ancestors``
    of ``base``, to skip the per-branch ancestor test."""
    if not base or branch == base:
        return False
    b, h = f"refs/heads/{branch}", f"refs/heads/{base}"
    if known is not None and branch in known:
        return True
    if known is None and git.ok(["merge-base", "--is-ancestor", b, h], repo_root):
        return True
    proc = git.run(["merge-tree", "--write-tree", h, b], repo_root, check=False)
    if proc.returncode == 0:
        tree = proc.stdout.split("\n", 1)[0].strip()
        if tree and tree == git.run(["rev-parse", f"{h}^{{tree}}"], repo_root, check=False).stdout.strip():
            return True
    cherry = git.run(["cherry", h, b], repo_root, check=False).stdout.split("\n")
    lines = [line for line in cherry if line.strip()]
    return bool(lines) and all(line.startswith("-") for line in lines)


def merged_pr(db, ws) -> bool:
    """Whether ``ws``'s branch landed through a session PR session_review saw
    merge, with nothing committed on it since the landing."""
    row = db.conn.execute("SELECT CASE WHEN forge_head_sha IS NULL THEN pushed_sha ELSE landed_sha END AS landed"
                          " FROM session_prs"
                          " LEFT JOIN session_pr_merge_heads USING (root_id, branch, url)"
                          " WHERE branch = ? AND merged_at IS NOT NULL"
                          " AND landed IS NOT NULL", (ws.branch,)).fetchone()
    if row is None:
        return False
    tip = git.run(["rev-parse", f"refs/heads/{ws.branch}"], ws.repo_root, check=False).stdout.strip()
    return tip == row["landed"]


def tip(repo_root: str, branch: str) -> str | None:
    return git.run(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], repo_root,
                   check=False).stdout.strip() or None


def drop_branch(repo_root: str, branch: str, sha: str) -> None:
    """Keep ``sha`` under ``refs/brindle-archive/<branch>`` (restore it with
    ``git branch <branch> refs/brindle-archive/<branch>``) and delete local
    ``branch``, in one ref transaction that happens only while the branch
    still points at ``sha``: a branch that moved since it was judged, or
    that a worktree has checked out, is left as it is (``git.GitError``)."""
    out = [wt for wt in git.list_worktrees(repo_root) if wt.get("branch") == f"refs/heads/{branch}"]
    if out:
        raise git.GitError(f"{branch} is checked out at {out[0].get('worktree')}")
    git.run(["update-ref", "--stdin"], repo_root,
            input=f"update {ARCHIVE_REF}{branch} {sha}\ndelete refs/heads/{branch} {sha}\n")
    git.run(["config", "--remove-section", f"branch.{branch}"], repo_root, check=False)


@dataclass
class Branch:
    name: str
    sha: str
    last_commit: float
    merged: bool


def _in_use(db, repo_root: str) -> set[str]:
    used = {ws.branch for ws in db.find_workspaces(repo_root)}
    used |= {wt["branch"].removeprefix("refs/heads/") for wt in git.list_worktrees(repo_root)
             if wt.get("branch")}
    return used | {git.default_branch(repo_root)}


def dead_branches(db, repo_root: str, now: float | None = None) -> list[Branch]:
    """Local branches no workspace or worktree uses: merged ones (whatever
    their age), and unmerged ones with no commit in ``stale_branch_days``.
    brindle never deletes these on its own (``brindle clean --branches``)."""
    now = time.time() if now is None else now
    days = retention().stale_branch_days
    base = git.default_branch(repo_root)
    used = _in_use(db, repo_root)
    rows = git.out(["for-each-ref", "--format=%(refname:short)\t%(objectname)\t%(committerdate:unix)",
                    "refs/heads/"], repo_root)
    out = []
    known = ancestors(repo_root, base)
    cands = []
    for line in rows.splitlines():
        name, sha, when = (line.split("\t") + ["", ""])[:3]
        if name and name not in used:
            cands.append((name, sha, float(when or 0)))
    # The squash-merge test (merge-tree, cherry) is slow and independent per
    # branch, so a few at once, under the caller's deadline.
    # Plain daemon threads, not an executor: an executor's exit hook joins its
    # workers, so one stuck probe would keep the process alive after doctor
    # gave up on it.
    import queue

    from brindle import spawn

    todo: queue.SimpleQueue = queue.SimpleQueue()
    for i, c in enumerate(cands):
        todo.put(i)
    results = [False] * len(cands)
    errors: list[BaseException] = []

    def work() -> None:
        while True:
            try:
                i = todo.get_nowait()
            except queue.Empty:
                return
            try:
                results[i] = merged(repo_root, cands[i][0], base, known)
            except BaseException as e:  # noqa: BLE001 - re-raised on the caller's thread
                errors.append(e)
                return

    threads = [threading.Thread(target=spawn.carry_deadline(work), daemon=True)
               for _ in range(min(MERGE_CHECKS, len(cands)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    for (name, sha, last), is_merged in zip(cands, results):
        if is_merged or now - last >= days * DAY:
            out.append(Branch(name, sha, last, is_merged))
    return out


def delete_branch(db, repo_root: str, b: Branch) -> None:
    """Archive ``b``'s tip and delete it (``drop_branch``), only while it is
    still a dead branch at the commit it was listed at. Raises
    ``git.GitError`` otherwise."""
    if not any(d.name == b.name and d.sha == b.sha for d in dead_branches(db, repo_root)):
        raise git.GitError(f"{b.name} changed or is in use since it was listed")
    drop_branch(repo_root, b.name, b.sha)


def delete_pushed_remote(ws, landed_sha: str | None, pr_url: str) -> str | None:
    """With the repo's ``delete_pushed_branches`` on, delete the branch brindle
    pushed for a PR that merged from origin, but only while origin's tip is
    still the recorded landing (``landed_sha``). What it did, or None."""
    try:
        if not landed_sha or not config.load_repo_config(ws.repo_root).delete_pushed_branches:
            return None
    except ValueError:
        return None
    repo = r"([\w.-]+(?::[0-9]+)?)/([\w.-]+/[\w.-]+?)"
    pr = re.fullmatch(rf"https://{repo}/pull/[0-9]+/?", pr_url, re.ASCII)
    if pr is None:
        return None
    # Git can push to multiple destinations, and pushurl and URL rewrites
    # can send a push somewhere other than the fetch remote.
    urls = git.out(["remote", "get-url", "--push", "--all", "origin"], ws.repo_root).splitlines()
    if len(urls) != 1:
        return None
    destination = urls[0]
    remote = re.fullmatch(rf"(?:https://|ssh://git@){repo}(?:\.git)?/?", destination, re.ASCII)
    if remote is None:
        remote = re.fullmatch(r"git@([\w.-]+):([\w.-]+/[\w.-]+?)(?:\.git)?/?", destination, re.ASCII)
    if remote is None or remote.groups() != pr.groups():
        return None
    ref = f"refs/heads/{ws.branch}"
    # Pin the verified URL through a full-match rewrite so Git does not
    # resolve origin again or apply a shorter rewrite to the resolved URL.
    target = "brindle-push:" + destination
    proc = git.background(["-c", f"url.{destination}.insteadOf={target}",
                           "-c", f"url.{destination}.pushInsteadOf={target}", "push",
                           f"--force-with-lease={ref}:{landed_sha}", "--", target, f":{ref}"], ws.repo_root)
    if proc is None or proc.returncode != 0:
        return None
    return f"deleted origin/{ws.branch} (its PR merged)"


# -- retention --------------------------------------------------------------------------


@dataclass
class Item:
    path: Path
    size: int
    why: str
    lines: frozenset[str] = frozenset()   # archived records to drop from the file at ``path``


LOG = "log to rotate"
RECORDS = "archived records past retention"
TRANSCRIPTS = "archived transcripts past retention"


def _own_regular(st: os.stat_result) -> bool:
    """A regular file of this user's with no other name. Windows has no uids:
    brindle's home there is in the user's own profile."""
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and (not hasattr(os, "getuid") or st.st_uid == os.getuid())


def _own_file(p: Path) -> os.stat_result | None:
    """``p``'s lstat when it is a regular file of this user's with no other
    name (not a symlink, nor a hard link to the database, say), else None."""
    try:
        st = p.lstat()
    except OSError:
        return None
    return st if _own_regular(st) else None


def _backups() -> list[Path]:
    found = [p for p in config.brindle_home().glob(BACKUP_GLOB) if p.is_file()]
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def _logs() -> list[Path]:
    """brindle's own top-level logs: never a symlink or another name of a file."""
    return sorted(p for p in config.brindle_home().glob("*.log") if _own_file(p))


def _transcripts() -> list[Path]:
    from brindle import history

    root = history.archive_dir() / "transcripts"
    if not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.is_dir() and not p.is_symlink()),
                  key=lambda p: p.stat().st_mtime)


def _record_files() -> list[Path]:
    from brindle import history

    root = history.archive_dir()
    return sorted(p for p in root.glob("*.jsonl") if _own_file(p)) if root.is_dir() else []


def _transcript_dirs(line: str) -> set[str]:
    """The ``archive/transcripts/<id>`` folders an archived record names."""
    try:
        entry = json.loads(line)
        paths = [t for a in entry.get("agents") or [] for t in a.get("transcripts") or []]
    except (ValueError, AttributeError, TypeError):
        return set()
    return {Path(t).parts[1] for t in paths
            if isinstance(t, str) and len(Path(t).parts) > 2 and Path(t).parts[0] == "transcripts"}


def _archive_entries() -> list[tuple[float, Path | None, str | None, list[Path]]]:
    """Each archived record ``(ts, file, line, its transcript folders)``, and
    each transcript folder no record names ``(mtime, None, None, [folder])``,
    oldest first. A line that can't be read is never one of them."""
    entries = []
    named: set[str] = set()
    folders = {d.name: d for d in _transcripts()}
    for f in _record_files():
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for line in lines:
            try:
                ts = float(json.loads(line)["ts"])
            except (ValueError, KeyError, TypeError):
                continue
            ids = _transcript_dirs(line)
            named |= ids
            entries.append((ts, f, line, [folders[i] for i in sorted(ids) if i in folders]))
    for name, d in folders.items():
        if name not in named:
            entries.append((d.stat().st_mtime, None, None, [d]))
    return sorted(entries, key=lambda e: e[0])


def _aged_archive(r: Retention, now: float) -> list[Item]:
    """Whole archived records (their line and transcripts) past
    ``archive_days``, then the oldest while the archive is over
    ``archive_gb``: the records count, not just the transcripts."""
    from brindle import history

    total = size_of(history.archive_dir())
    drop: dict[Path, set[str]] = {}
    dirs: list[Path] = []
    for ts, f, line, folders in _archive_entries():
        old = bool(r.archive_days) and now - ts > r.archive_days * DAY
        big = bool(r.archive_gb) and total > r.archive_gb * GB
        if not (old or big):
            continue
        if f is None and now - ts < FRESH:
            continue   # transcripts copied a moment ago, their record not written yet
        if f is not None and line is not None:
            drop.setdefault(f, set()).add(line)
            total -= len(line.encode()) + 1
        for d in folders:
            if d not in dirs:
                dirs.append(d)
                total -= size_of(d)
    out = [Item(f, sum(len(x.encode()) + 1 for x in lines), RECORDS, frozenset(lines))
           for f, lines in drop.items()]
    return out + [Item(d, size_of(d), TRANSCRIPTS) for d in dirs]


def aged(now: float | None = None) -> list[Item]:
    """brindle's own files past their retention: old DB backups, archived
    records with their transcripts past ``archive_days`` or beyond
    ``archive_gb`` (oldest first), and logs past ``log_mb`` (rotated, not
    deleted)."""
    now = time.time() if now is None else now
    r = retention()
    out = []
    if r.db_backups:
        out += [Item(p, p.stat().st_size, "old database backup") for p in _backups()[r.db_backups:]]
    if r.archive_days or r.archive_gb:
        out += _aged_archive(r, now)
    if r.log_mb:
        out += [Item(p, p.stat().st_size, LOG) for p in _logs() if p.stat().st_size > r.log_mb * MB]
    return out


def _replace(dest: Path, write, mode: int = 0o600) -> None:
    """Write ``dest`` afresh (``write(file)``) and swap it in atomically: a
    symlink at ``dest`` is replaced, never followed."""
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            if hasattr(os, "fchmod"):       # Windows: the folder's ACL decides
                os.fchmod(out.fileno(), mode)
            write(out)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def rotate(log_file: Path) -> None:
    """Copy ``log_file`` to ``<name>.1`` (replacing the last one, never
    writing through a link there) and empty it in place, so a process still
    appending to it carries on in the same file. Only a regular file of
    brindle's own with no other name: a symlink or hard link (to the
    database, say) raises OSError and is left alone."""
    if not hasattr(os, "O_NOFOLLOW") and not _own_file(log_file):
        raise OSError(f"{log_file} isn't a log file of brindle's own")
    # O_BINARY: the copy is byte for byte on Windows too.
    fd = os.open(log_file, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        st = os.fstat(fd)
        if not _own_regular(st):
            raise OSError(f"{log_file} isn't a log file of brindle's own")
        with os.fdopen(os.dup(fd), "rb") as src:
            _replace(log_file.with_name(log_file.name + ".1"), lambda out: shutil.copyfileobj(src, out),
                     stat.S_IMODE(st.st_mode))
        os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def _drop_records(f: Path, lines: frozenset[str]) -> None:
    """Rewrite archived-records file ``f`` without ``lines``, under the
    archive's lock so a record being appended is never lost."""
    from brindle import history

    with history.archive_lock():
        if not _own_file(f):
            raise OSError(f"{f} isn't an archive file of brindle's own")
        keep = [x for x in f.read_text(encoding="utf-8").splitlines() if x not in lines]
        _replace(f, lambda out: out.write("".join(x + "\n" for x in keep).encode()))


def retain(dry_run: bool = False) -> list[Item]:
    """Apply retention (``aged``); returns what was (or would be) done."""
    items = aged()
    if dry_run:
        return items
    from brindle import trash

    trash.retain()
    done = []
    named: set[str] | None = None
    for it in sorted(items, key=lambda i: i.why == TRANSCRIPTS):   # records before their transcripts
        try:
            if it.why == LOG:
                rotate(it.path)
            elif it.why == RECORDS:
                _drop_records(it.path, it.lines)
            elif it.why == TRANSCRIPTS:
                if named is None:   # what the records left still name stays
                    named = {i for f in _record_files()
                             for x in f.read_text(encoding="utf-8").splitlines() for i in _transcript_dirs(x)}
                if it.path.name in named:
                    continue
                shutil.rmtree(it.path)
            elif it.path.is_dir():
                shutil.rmtree(it.path)
            else:
                it.path.unlink()
            done.append(it)
        except (OSError, UnicodeDecodeError) as e:
            log.warning("brindle: couldn't apply retention to %s: %s", it.path, e)
    return done


def _pytest_dir(path: str) -> os.stat_result | None:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or _is_reparse(st):
        return None
    if paths.windows():
        return st if private_file.windows_owned(path) else None
    return st if st.st_uid == os.getuid() else None  # posix-only: windows() returned above


def _pytest_stamp(st: os.stat_result, *, birthtime: bool = False) -> tuple[int, int, int, int]:
    timestamp = getattr(st, "st_birthtime_ns", st.st_ctime_ns) if birthtime else st.st_ctime_ns
    return st.st_dev, st.st_ino, st.st_mtime_ns, timestamp


def _pytest_pid(path: str) -> tuple[int, os.stat_result] | None:
    st = os.lstat(path)
    if not _own_regular(st) or _is_reparse(st):
        return None
    fd = private_file.open_no_link(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as lock:
        # On Windows 3.12+, lstat's ctime is creation time while fstat's
        # ctime is change time. Both provide creation time as birthtime.
        birthtime = paths.windows()
        if _pytest_stamp(os.fstat(lock.fileno()), birthtime=birthtime) != _pytest_stamp(st, birthtime=birthtime):
            return None
        raw = lock.read(33)
    if len(raw) > 32 or not re.fullmatch(rb"[0-9]+", raw.strip()):
        return None
    pid = int(raw)
    # Windows takes a DWORD; POSIX pid_t is signed. Never let the probe wrap.
    limit = 0xffffffff if paths.windows() else 0x7fffffff
    return (pid, st) if 0 < pid <= limit else None


@contextmanager
def _pytest_open_dir(path: str, *, dir_fd: int | None = None):
    if paths.windows():
        with private_file.windows_pin_directory(path):
            yield path
    else:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)  # posix-only: see the if
        try:
            yield fd
        finally:
            os.close(fd)


def _pytest_dir_stat(directory: int | str) -> os.stat_result:
    return os.fstat(directory) if isinstance(directory, int) else os.lstat(directory)


def _pytest_sealed(st: os.stat_result) -> bool:
    """A folder of this user's that a killed permission test left unreadable."""
    return not paths.windows() and st.st_mode & 0o500 != 0o500 and st.st_uid == os.getuid()  # posix-only: see above


def _pytest_unseal(parent: int, name: str, st: os.stat_result, unsealed: ExitStack) -> os.stat_result:
    """Make a sealed folder readable, until ``unsealed`` puts its mode back."""
    mode = stat.S_IMODE(st.st_mode)
    os.chmod(name, 0o700, dir_fd=parent, follow_symlinks=False)  # mode-ok: only while it is checked and emptied
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)  # posix-only: sealed
    except OSError:
        os.chmod(name, mode, dir_fd=parent, follow_symlinks=False)  # mode-ok: the one it had
        raise
    unsealed.callback(os.close, fd)
    opened = os.fstat(fd)
    if not os.path.samestat(opened, st):
        raise OSError(errno.ESTALE, "replaced during the check", name)
    unsealed.callback(os.fchmod, fd, mode)  # posix-only: sealed  # mode-ok: the one it had
    return os.fstat(fd)


def _pytest_quiet(directory: int | str, before: os.stat_result, cutoff: float, unsealed: ExitStack | None) -> bool:
    """Whether nothing at or below ``directory`` changed since ``cutoff``.
    Sealed folders are opened through ``unsealed``; without it (a dry run)
    they are passed over."""
    if _pytest_stamp(_pytest_dir_stat(directory)) != _pytest_stamp(before):
        return False
    with os.scandir(directory) as entries:
        for entry in entries:
            child = os.lstat(entry.path) if isinstance(directory, str) else entry.stat(follow_symlinks=False)
            if max(child.st_mtime, child.st_ctime) > cutoff or child.st_dev != before.st_dev:
                return False
            if not stat.S_ISDIR(child.st_mode) or _is_reparse(child):
                continue
            fd = directory if isinstance(directory, int) else None
            if fd is not None and _pytest_sealed(child):
                if unsealed is None:
                    continue
                child = _pytest_unseal(fd, entry.name, child, unsealed)
            with _pytest_open_dir(entry.path, dir_fd=fd) as opened:
                if not _pytest_quiet(opened, child, cutoff, unsealed):
                    return False
    return _pytest_stamp(_pytest_dir_stat(directory)) == _pytest_stamp(before)


def _has_mount(folder: str | Path) -> bool:
    """Linux: whether anything is mounted at or below ``folder``; unknown
    counts as yes. A bind mount from the same disk has the same st_dev, so
    only the mount table tells."""
    if sys.platform != "linux":
        return False
    real = os.path.realpath(folder)
    try:
        for line in (procs.PROC / "self" / "mountinfo").read_bytes().splitlines():
            point = re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m[1], 8)]), line.split(b" ")[4])
            if _inside(os.fsdecode(point), real):
                return True
    except (OSError, IndexError) as e:
        log.warning("brindle: can't tell what is mounted in %s, so it is kept: %s", folder, e)
        return True
    return False


@dataclass(frozen=True)
class _PytestRun:
    directory: tuple[int, int, int, int]
    lock: tuple[int, int, int, int]
    pid: int


def _pytest_run(root: str, opened_root: int | str, folder: str, cutoff: float,
                unsealed: ExitStack | None) -> _PytestRun | None:
    """Identity of a run that is dead and quiet all the way down, or None if anything is uncertain."""
    try:
        parent = _pytest_dir_stat(opened_root)
        directory = _pytest_dir(folder)
        if (directory is None or directory.st_dev != parent.st_dev   # a mount point
                or max(directory.st_mtime, directory.st_ctime) > cutoff):
            return None
        lock_path = os.path.join(folder, ".lock")
        lock = _pytest_pid(lock_path)
        # Mounts are asked about here too: no folder in one may be unsealed.
        if lock is None or procs.alive(lock[0]) or _has_mount(folder):
            return None
        fd = opened_root if isinstance(opened_root, int) else None
        with _pytest_open_dir(os.path.basename(folder) if fd is not None else folder, dir_fd=fd) as opened:
            if not _pytest_quiet(opened, directory, cutoff, unsealed):
                return None
        if (not os.path.samestat(os.lstat(root), parent)
                or _pytest_stamp(os.lstat(folder)) != _pytest_stamp(directory)
                or _pytest_stamp(os.lstat(lock_path)) != _pytest_stamp(lock[1])):
            return None
        return _PytestRun(_pytest_stamp(directory), _pytest_stamp(lock[1]), lock[0])
    except (OSError, RuntimeError) as e:   # RuntimeError: too deep, or no chmod that leaves links alone
        if not isinstance(e, FileNotFoundError):   # a run that ended normally has no .lock
            log.warning("brindle: couldn't check pytest leftovers at %s, so they are kept: %s", folder, e)
        return None


def _pytest_in_use(folder: Path, pid: int) -> bool:
    """Whether the run is alive again, something is mounted in ``folder`` or a
    process has its folder there; unknown counts as in use."""
    cwds = _cwds()
    real = os.path.realpath(folder)
    return (cwds is None or any(_inside(c, real) for c in cwds.values())
            or _held(real, [], below=bool(cwds.unread)) or _has_mount(folder) or procs.alive(pid))


def _pytest_remove_contents(directory: int | str, *, keep_lock: bool = False) -> None:
    """Empty a folder, going on past what can't be removed, then raise the first failure."""
    fd = directory if isinstance(directory, int) else None
    if fd is not None and os.fstat(fd).st_uid == os.getuid():  # posix-only: Windows passes a path, not a descriptor
        os.fchmod(fd, 0o700)  # posix-only: as above  # mode-ok: only so it can be emptied
    with os.scandir(directory) as found:
        entries = list(found)
    failed = None
    for entry in entries:
        if keep_lock and entry.name == ".lock":
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                if not _is_reparse(st):
                    with _pytest_open_dir(entry.path, dir_fd=fd) as child:
                        if fd is not None and (st.st_dev != os.fstat(fd).st_dev
                                               or not os.path.samestat(os.fstat(child), st)):
                            raise OSError(errno.ESTALE, "replaced during the removal", entry.name)
                        _pytest_remove_contents(child)
                os.rmdir(entry.path, dir_fd=fd)
            else:
                os.unlink(entry.path, dir_fd=fd)   # Windows refuses a read-only file: it stays
        except (OSError, RecursionError) as e:
            failed = failed or e
    if failed is not None:
        raise failed


def _pytest_remove_run(parent: int | str, name: str, found: _PytestRun) -> bool:
    fd = parent if isinstance(parent, int) else None
    folder = name if fd is not None else os.path.join(parent, name)
    with _pytest_open_dir(folder, dir_fd=fd) as opened:
        lock_dir = opened if isinstance(opened, int) else None
        lock_path = ".lock" if lock_dir is not None else os.path.join(opened, ".lock")
        if (_pytest_stamp(_pytest_dir_stat(opened)) != found.directory
                or _pytest_stamp(os.lstat(lock_path, dir_fd=lock_dir)) != found.lock):
            return False
        _pytest_remove_contents(opened, keep_lock=True)
        with os.scandir(opened) as entries:
            if any(entry.name != ".lock" for entry in entries):
                raise OSError(errno.ENOTEMPTY, "something was added during the removal")
        # Keep the PID marker until every payload entry is gone. A failed
        # removal can then be picked up after the directory is quiet again.
        os.unlink(lock_path, dir_fd=lock_dir)
        empty = _pytest_dir_stat(opened)
    if not os.path.samestat(os.lstat(folder, dir_fd=fd), empty):
        return False
    try:
        os.rmdir(folder, dir_fd=fd)
    except OSError:
        # The final rmdir can fail too. Restore the marker only in the same
        # unchanged, empty directory, and never replace another writer's lock.
        with _pytest_open_dir(folder, dir_fd=fd) as opened:
            with os.scandir(opened) as entries:
                if next(entries, None) is not None or _pytest_stamp(_pytest_dir_stat(opened)) != _pytest_stamp(empty):
                    raise
            if isinstance(opened, int):
                lock_fd = os.open(".lock", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,  # posix-only: see the if
                                  0o600, dir_fd=opened)  # mode-ok: holds only a pid, and never on Windows
            else:
                lock_fd = private_file.create(os.path.join(opened, ".lock"))
            with os.fdopen(lock_fd, "w") as marker:
                marker.write(str(found.pid))
        raise
    return True


def clean_pytest_leftovers(dry_run: bool = False, now: float | None = None) -> list[Path]:
    """List or remove abandoned numbered pytest temp folders for this user:
    the run is dead, nothing in its folder changed for a day and no process
    has its current folder there. A process that only holds files open there
    isn't detected. Nothing in a run is deleted before all of it was checked,
    and what may be using it is asked last. A dry run changes nothing, so it
    also lists a run whose unreadable folders the removal then finds in use."""
    cutoff = (time.time() if now is None else now) - _PYTEST_QUIET
    removed: list[Path] = []
    try:
        user = getpass.getuser()
        if not user or any(c in user for c in "/\\:"):
            return []
        root = Path(gettempdir()) / f"pytest-of-{user}"
        root_path = paths.extended(root)
        parent = _pytest_dir(root_path)
        if parent is None:
            return []
        with _pytest_open_dir(root_path) as opened:
            if not os.path.samestat(_pytest_dir_stat(opened), parent):
                return []
            with os.scandir(opened) as entries:
                names = [e.name for e in entries if re.fullmatch(r"pytest-[0-9]+", e.name)]
            for name in sorted(names):
                folder = os.path.join(root_path, name)
                try:
                    with ExitStack() as unsealed:
                        found = _pytest_run(root_path, opened, folder, cutoff, None if dry_run else unsealed)
                        if found is None or _pytest_in_use(root / name, found.pid):
                            continue
                        if dry_run or _pytest_remove_run(opened, name, found):
                            removed.append(root / name)
                except (OSError, RuntimeError) as e:
                    log.warning("brindle: couldn't remove pytest leftovers at %s: %s", folder, e)
    except (ImportError, KeyError, OSError):   # ImportError: getuser on Windows before Python 3.13
        pass
    return removed


def now_and_then(db, now: float | None = None) -> None:
    """From the automatic sweep, at most every ``RETAIN_EVERY`` seconds:
    ``retain``, ``sweep_merged`` and the leftover-worktree sweep
    (``worktree_cleanup``). Sweep shared caches and pytest leftovers daily. Never raises."""
    now = time.time() if now is None else now
    marker = config.brindle_home() / _RETAINED
    try:
        if marker.exists() and now - marker.stat().st_mtime < RETAIN_EVERY:
            return
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        os.utime(marker, (now, now))
        retain()
        sweep_merged(db, now)
        cache_marker = marker.with_name(_CACHES_RETAINED)
        if not cache_marker.exists() or now - cache_marker.stat().st_mtime >= DAY:
            cache_marker.touch()
            os.utime(cache_marker, (now, now))
            trim_caches_in_background(db, now)
    except Exception:  # noqa: BLE001
        log.exception("brindle: the hourly disk cleanup failed")
    from brindle import worktree_cleanup

    worktree_cleanup.sweep(db, now)   # never raises; after a failure above too


# -- shared build caches ----------------------------------------------------------------
#
# ``~/.brindle/cache/<repo>-<hash>/`` (``build_caches``) holds a repo's shared
# cargo target. Ask Cargo which copies each live checkout needs before removing
# unused fingerprints and their outputs. Whole targets can still be removed to
# enforce the size cap.

_OLD = ".old-"   # a folder renamed aside for deletion: <name>.old-<ns>
_CACHE_MARK = ["cargo test --no-run --workspace --message-format=json"]
_FINGERPRINT_HASH = re.compile(r"-([0-9a-f]{16})$")
_ARTIFACT_HASH = re.compile(r"-([0-9a-f]{16})")
_UNIT_HASH = re.compile(r"[0-9a-f]{16}")   # cargo 1.100: build/<package>/<hash>
_REPO_CACHE = re.compile(r".+-[0-9a-f]{12}")   # build_caches.repo_cache_dir's names
_SWEEP_LOCK = ".sweep.lock"
_STAGED_CACHE = re.compile(r".+-[0-9a-f]{12}\.old-[0-9]+")   # one _remove_cache set aside
_MARK_LIMIT = 30 * 60   # seconds one mark command may run before the repo's cache is left alone


def cache_top() -> Path:
    from brindle import build_caches

    return config.brindle_home() / build_caches.CACHE_DIR


@contextmanager
def _cargo_locks(cache: Path):
    """Yield the held locks, or None if any Cargo lock could not be taken."""
    if not cache.is_dir() or _redirected(cache):
        yield None
        return

    with ExitStack() as held:
        try:
            held.cargo_root, held.cargo_locks, held.cargo_ids = cache, _lock_files(cache), {}
            # Setup and checks hold the cache's lease for their whole run, across
            # the gaps where Cargo's own locks are free.
            held.enter_context(filelock.locked(paths.extended(build_caches.lease_path(cache)), blocking=False))
            for lock in held.cargo_locks:
                if lock.resolve() != lock:
                    raise OSError(f"unexpected link at {lock}")
                f = held.enter_context(private_file.open_shared(paths.extended(lock)))
                filelock.acquire_cargo(f)
                st = os.fstat(f.fileno())
                held.cargo_ids[lock] = (st.st_dev, st.st_ino)
        except OSError as e:
            log.info("brindle: can't lock %s; the cache stays this time: %s", cache, e)
            yield None
        else:
            yield held


def _new_lock(locks: ExitStack) -> bool:
    """A Cargo lock appeared after ``_cargo_locks`` took them (a build began in
    a new profile, and its lock isn't ours), or one we hold is no longer the
    file at its path (its profile was replaced). Checked just before each
    removal, and in previews too, so they list only what the run would remove."""
    if _lock_files(locks.cargo_root) - locks.cargo_locks:
        return True
    for lock, held in locks.cargo_ids.items():
        try:
            st = os.stat(paths.extended(lock))
        except OSError:
            return True
        if (st.st_dev, st.st_ino) != held:
            return True
    return False


def _redirected(path: Path) -> bool:
    """A symlink, or on Windows a junction or other reparse point, which
    is_symlink misses: the sweep never follows one out of the cache."""
    try:
        st = os.lstat(paths.extended(path))
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


_CARGO_LOCKS = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")   # the last two: cargo 1.100


def _lock_files(cache: Path) -> set[Path]:
    from brindle import build_caches

    roots = [cache]
    # A CARGO_TARGET_DIR override can put the target (and its locks) deeper in the cache.
    override = os.environ.get("CARGO_TARGET_DIR")
    if override and build_caches.managed_cache(override) == cache.resolve():
        roots.append(Path(override).expanduser().resolve())
    return {lock for root in roots for name in _CARGO_LOCKS for depth in ("", "*/", "*/*/", "*/*/*/")
            for lock in root.glob(depth + name)}


def _cache_dirs(folder: Path) -> list[Path]:
    return [p for p in folder.iterdir() if not _redirected(p) and p.is_dir()]


def _pooled(db) -> list[tuple[str, str, float]]:
    """Pooled checkouts, ready, still being set up, or claimed and being handed
    to a new workspace: real worktrees that build in the shared cache,
    recorded apart from workspaces. Read in one query, and before the
    workspaces, so a checkout moving from one to the next is never missed."""
    return list(db.conn.execute(
        "SELECT path, repo_root, created_at FROM pool_entries "
        "UNION ALL SELECT path, repo_root, claimed_at FROM pool_claims WHERE state='active'"))


def _cache_checkouts(db, root: Path) -> set[Path]:
    pooled = [(path, repo) for path, repo, _ in _pooled(db)]
    found = pooled + [(ws.path, ws.repo_root) for ws in db.find_workspaces()]
    return {root} | {Path(path).resolve() for path, repo in found
                     if repo and Path(repo).resolve() == root and Path(path).exists()}


def _known_caches(db, here: str | None) -> dict[str, tuple[Path, float]]:
    from brindle import build_caches

    used: dict[Path, float] = {}
    live = set()
    pooled = _pooled(db)
    found = pooled + [(ws.path, ws.repo_root, ws.created_at) for ws in db.find_workspaces()]
    for path, repo, created_at in found:
        if not repo:
            continue
        root = Path(repo).resolve()
        used[root] = max(used.get(root, 0.0), created_at or 0.0)
        if Path(path).exists():
            live.add(root)
    for repo, ts in db.conn.execute("SELECT repo_root, MAX(ts) FROM history GROUP BY repo_root"):
        if not repo:
            continue
        root = Path(repo).resolve()
        used[root] = max(used.get(root, 0.0), ts or 0.0)
    if here:
        used.setdefault(Path(here).resolve(), 0.0)
    return {build_caches.repo_cache_dir(root).name: (root, ts) for root, ts in used.items()
            if root in live or (root / ".git").exists()}


def _busy_caches(db) -> set[str]:
    from brindle import build_caches

    from brindle import gates

    # Cargo releases the lock while tests run. Keep caches workers may be using,
    # and those a workspace's checks are running in, with every agent idle.
    busy = {r for (r,) in db.conn.execute(
        "SELECT DISTINCT w.repo_root FROM agents a JOIN workspaces w ON a.workspace_id = w.id "
        "WHERE a.status IN ('starting', 'processing', 'waiting')")}
    busy |= {ws.repo_root for ws in db.find_workspaces() if ws.repo_root and gates.marked("checks-running", ws.id)}
    # Background jobs build and test there too, whatever their owner's status;
    # and a claimed pooled checkout is mid-way to becoming a workspace.
    busy |= {job.repo_root for job in db.list_active_jobs() if job.repo_root}
    busy |= {r for (r,) in db.conn.execute("SELECT DISTINCT repo_root FROM pool_claims WHERE state='active'")}
    names = {build_caches.repo_cache_dir(r).name for r in busy}
    # A CARGO_TARGET_DIR override sends every repo's builds to one place: if it
    # is a managed cache, any repo at work may be using it.
    if names and (shared := build_caches.managed_cache(os.environ.get("CARGO_TARGET_DIR"))):
        names.add(shared.name)
    return names


def _mark_artifact(target: Path, filename: str) -> tuple[Path, str | None] | None:
    path = Path(filename)
    if not path.is_absolute():
        return None
    parts = path.relative_to(target).parts if path.is_relative_to(target) else ()
    # Cargo 1.100's layout: <profile>/build/<package>/<hash>/out/<file>, one folder per copy.
    for at in (1, 2):   # <profile>/build or <triple>/<profile>/build
        if (len(parts) in (at + 4, at + 5) and parts[at] == "build" and parts[at + 3] == "out"
                and _UNIT_HASH.fullmatch(parts[at + 2])):
            profile = target.joinpath(*parts[:at])
            return (profile, parts[at + 2]) if profile.resolve() == profile else None
    if len(parts) in (4, 5) and parts[-3] == "build":
        profile, hashes = path.parent.parent.parent, _FINGERPRINT_HASH.findall(parts[-2])
    elif len(parts) in (3, 4) and parts[-2] in ("deps", "examples"):
        profile, hashes = path.parent.parent, _ARTIFACT_HASH.findall(path.name)
    elif len(parts) in (2, 3):
        # Uplifted to the profile's top: never named by its hash, though a
        # package's own name may end in what looks like one.
        profile, hashes = path.parent, []
    else:
        return None
    if profile.resolve() != profile:
        return None
    return profile, hashes[-1] if hashes else None


def _copy_folders(package: Path) -> list[Path]:
    """Cargo 1.100's copies in build/<package>: <hash>/ folders with a
    fingerprint/. Told by what they hold, since a package's name can end in
    what looks like the older layout's hash."""
    if not package.is_dir() or _redirected(package):
        return []
    return [unit for unit in sorted(_cache_dirs(package))
            if _UNIT_HASH.fullmatch(unit.name) and (unit / "fingerprint").is_dir()]


def _uplifted_units(profile: Path, filename: str, marker: str) -> set[str]:
    """The copies (cargo 1.100's build/<package>/<hash>) that ``filename``, an
    uplifted binary, may have come from: every copy whose fingerprint names its
    target (``marker``), and every copy whose out/ file has its bytes. Which one
    it came from can't be proven (another build may have replaced the file since
    the mark, or the mark built it more than once), so keep them all."""
    import filecmp

    build = profile / "build"
    if not build.is_dir() or _redirected(build):
        return set()
    units = {fp.parent.parent.name for fp in build.glob(f"*/*/fingerprint/{glob.escape(marker)}")
             if _UNIT_HASH.fullmatch(fp.parent.parent.name)}
    try:
        size = os.stat(filename).st_size
    except OSError:
        size = None   # can't compare: keep every copy of that name
    for unit_file in build.glob(f"*/*/out/{glob.escape(Path(filename).name)}"):
        unit = unit_file.parent.parent
        if not _UNIT_HASH.fullmatch(unit.name):
            continue
        try:
            same = size is None or (unit_file.stat().st_size == size
                                    and filecmp.cmp(unit_file, filename, shallow=False))
        except OSError:
            same = True   # a copy that can't be compared is kept
        if same:
            units.add(unit.name)
    return units


def _mark_output(target: Path, output: str, marked: dict[Path, set[str]]) -> bool:
    seen = False
    for line in output.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        message = json.loads(line)
        if message.get("reason") == "compiler-artifact":
            filenames = message["filenames"]
        elif message.get("reason") == "build-script-executed":
            filenames = [message["out_dir"]]
        else:
            continue
        if not isinstance(filenames, list) or not all(isinstance(f, str) for f in filenames):
            return False
        hashes: dict[Path, set[str]] = {}
        unhashed: dict[Path, list[str]] = {}
        named: dict[Path, set[str]] = {}
        info = message.get("target")
        target_name = info.get("name") if isinstance(info, dict) else None
        uplifted = ({target_name, target_name.replace("-", "_")} if isinstance(target_name, str) else set())
        for filename in filenames:
            artifact = _mark_artifact(target, filename)
            if artifact is None:
                continue
            profile, digest = artifact
            live = hashes.setdefault(profile, set())
            stem = Path(filename).name.split(".")[0]
            if (digest and Path(filename).parent in (profile, profile / "examples")
                    and {stem, stem.removeprefix("lib")} & uplifted):
                # Named after its target (an uplifted example), not by a hash: find
                # its copy below, and keep the file itself from the examples/ scan.
                named.setdefault(profile, set()).add(digest)
                digest = None
            if digest:
                live.add(digest)
            else:
                unhashed.setdefault(profile, []).append(filename)
        for profile, live in hashes.items():
            if not live:
                # Cargo can report only a top-level binary or library path.
                # Keep the fingerprints for that target when its hash is absent.
                info = message.get("target", {})
                if not isinstance(info, dict) or not isinstance(info.get("name"), str):
                    return False
                kind = next((k for k in ("bin", "example") if k in info.get("kind", [])), "lib")
                marker = f"{kind}-{info['name']}"
                # Cargo 1.100 has no .fingerprint/: find the copy the uplifted file came from.
                for filename in unhashed.get(profile, []):
                    live.update(_uplifted_units(profile, filename, marker))
                fingerprints = profile / ".fingerprint"
                if fingerprints.is_dir() and not _redirected(fingerprints):
                    for fp in _cache_dirs(fingerprints):
                        match = _FINGERPRINT_HASH.search(fp.name)
                        if match and (fp / marker).is_file():
                            live.add(match[1])
                if not live:
                    return False
            marked.setdefault(profile, set()).update(live, named.get(profile, ()))
            seen = True
    return seen


def _mark_cache(db, root: Path, target: Path, checkouts: set[Path],
                manifests: dict | None = None) -> dict[Path, set[str]] | None:
    from brindle import permissions, spawn

    try:
        launcher, _ = spawn.trusted_sandbox_launcher(sys.platform)
        if launcher is None:
            # The launcher's reason can name credential paths: leave it out of the log.
            log.info("brindle: no confined launcher for the cache mark of %s; only the cap applies", root)
            return {}
        if not config.load_repo_config(root).shared_cargo_target:
            # Its worktrees no longer build here: marking would rebuild an unused
            # cache. Sweep nothing; the cap still applies.
            return {}
        paths = config.scope_paths(root)
        shared = config._read_json(paths["repo"])
        local = config._read_json(paths["local"])
        commands = local.get("cache_mark", shared.get("cache_mark", _CACHE_MARK))
        if not isinstance(commands, list) or not commands or not all(isinstance(c, str) for c in commands):
            return None
        if commands == _CACHE_MARK and (not (root / "Cargo.toml").is_file() or not any(
                p.is_dir() for built in ("debug/.fingerprint", "debug/build")   # older cargo, cargo 1.100
                for p in (*target.glob(built), *target.glob(f"*/{built}")))):
            # The default mark builds the test profile of a root Cargo.toml. Without
            # one (a nested crate needs `cache_mark`), or with no test profile built,
            # there is nothing it can mark: sweep nothing, and the cap still applies.
            return {}
        argv = [shlex.split(c) for c in commands]
        if not all(argv):
            return None
        home = Path.home()
        cargo_home = Path(os.environ.get("CARGO_HOME") or home / ".cargo").expanduser().resolve()
        command_path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p)) or os.defpath
        env = {"PATH": command_path, "HOME": str(home), "CARGO_TARGET_DIR": str(target),
               "CARGO_NET_OFFLINE": "true", "GIT_TERMINAL_PROMPT": "0"}
        if rustup_home := os.environ.get("RUSTUP_HOME"):
            env["RUSTUP_HOME"] = rustup_home
        cargo_credentials = (cargo_home / "credentials", cargo_home / "credentials.toml")
        marked: dict[Path, set[str]] = {}

        def as_snapshotted(checkout: Path) -> bool:
            # Checked around each checkout's own builds: one that switched branch
            # and back while another checkout built would look unchanged at the end.
            if manifests is None:
                return True
            now = _manifests({checkout})
            if all(manifests.get(key) == stamp for key, stamp in now.items()):
                return True
            log.info("brindle: %s changed while the cache was marked; the cache stays", checkout)
            return False

        with ExitStack() as cleanup:
            scratch = private_file.make_temp_dir(target.parent, prefix=".mark-")
            cleanup.callback(shutil.rmtree, scratch)
            # Cargo can write its package locks without write access to the person's Cargo home.
            private_cargo = Path(scratch) / "cargo"
            private_cargo.mkdir()
            for name in ("registry", "git", "config", "config.toml"):
                source = cargo_home / name
                if source.exists():
                    (private_cargo / name).symlink_to(source, target_is_directory=source.is_dir())
            env.update(CARGO_HOME=str(private_cargo), TMPDIR=scratch)
            for checkout in sorted(checkouts, key=lambda p: (p != root, p)):
                read_denies, reason = permissions.job_read_deny_paths(str(root), str(checkout))
                if reason is not None:
                    # The reason names deny rules and credential paths: leave it out of the log.
                    log.info("brindle: can't confine the cache mark for %s; the cache stays", checkout)
                    return None
                for command in argv:
                    # An absolute executable also keeps command arguments out of Seatbelt's options.
                    executable = str(checkout / command[0]) if os.sep in command[0] else shutil.which(
                        command[0], path=command_path)
                    if executable is None:
                        return None
                    sandboxed = spawn.sandbox_command(
                        [executable, *command[1:]], platform=sys.platform, worktree_root=str(checkout),
                        cache_roots=(str(target), scratch), read_denies=(*read_denies, *cargo_credentials),
                        allow_network=False,
                    )
                    with _cargo_locks(target.parent) as locked:
                        if not locked or target.parent.name in _busy_caches(db):
                            return None
                    if not as_snapshotted(checkout):
                        return None
                    proc = spawn.action(sandboxed, cwd=checkout, env=env, no_terminal=True, timeout=_MARK_LIMIT)
                    if proc.returncode or not _mark_output(target, proc.stdout, marked):
                        log.info("brindle: no usable cache mark for %s (exit %s); the cache stays", checkout,
                                 proc.returncode)
                        return None
                    if not as_snapshotted(checkout):
                        return None
        return marked
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as e:
        # Only the error's kind: a timed-out mark's message holds its whole sandboxed command.
        log.warning("brindle: couldn't mark the shared cache for %s (%s)", root, type(e).__name__)
        return None


def _unused_copies(profile: Path, marked: set[str]):
    fingerprints = profile / ".fingerprint"
    copies: dict[str, list[Path]] = {}
    if fingerprints.is_dir() and not _redirected(fingerprints):
        for fp in sorted(_cache_dirs(fingerprints)):
            match = _FINGERPRINT_HASH.search(fp.name)
            if match and match[1] not in marked:
                copies.setdefault(match[1], []).append(fp)
    outputs: dict[str, list[Path]] = {}
    orphan_names: dict[str, str] = {}
    # A build directory carries Cargo's package spelling, so use it first
    # when there is no fingerprint directory to name the copy.
    for name in ("build", "deps", "examples", "incremental"):
        folder = profile / name
        if not folder.is_dir() or _redirected(folder):
            continue
        pattern = _ARTIFACT_HASH if name in ("deps", "examples") else _FINGERPRINT_HASH
        for path in sorted(folder.iterdir()):
            if name == "build" and _copy_folders(path):
                continue   # cargo 1.100's build/<package>, whatever its name: handled below
            matches = list(pattern.finditer(path.name))
            if not matches or matches[-1][1] in marked:
                continue
            match = matches[-1]
            digest = match[1]
            outputs.setdefault(digest, []).append(path)
            stem = path.name[:match.start()]
            if name in ("deps", "examples") and path.suffix in (".rlib", ".rmeta", ".a", ".dylib", ".so"):
                stem = stem.removeprefix("lib")
            orphan_names.setdefault(digest, f"{stem}-{digest}")
    for digest, dirs in copies.items():
        for fp in dirs:
            # Keep the fingerprint discoverable if deleting one of its outputs fails.
            yield fp, [*outputs.pop(digest, []), fp]
    for digest, paths in outputs.items():
        yield fingerprints / orphan_names[digest], paths
    # Cargo 1.100 keeps each copy whole in build/<package>/<hash>/ (fingerprint/, out/, run/).
    build = profile / "build"
    if build.is_dir() and not _redirected(build):
        for package in sorted(_cache_dirs(build)):
            for unit in _copy_folders(package):
                if unit.name not in marked:
                    yield unit, [unit]


def _delete_cache_paths(entries: list[Path]) -> bool:
    from brindle import trash

    try:
        for entry in entries:
            path = Path(paths.extended(entry))
            if not path.is_symlink() and path.is_dir():
                trash.rmtree(path)
            else:
                path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("brindle: couldn't remove %s: %s", path, e)
        return False
    return True


def _delete_cache_copy(profile: Path, entries: list[Path]) -> bool:
    if sys.platform != "win32":
        return _delete_cache_paths(entries)

    # Windows refuses to move a file in use or a directory containing one.
    # Move every part of the copy before deleting anything, including the fingerprint.
    try:
        staging = Path(private_file.make_temp_dir(paths.extended(profile), prefix=".brindle-sweep-"))
    except OSError as e:
        log.warning("brindle: couldn't prepare to remove a copy from %s: %s", profile, e)
        return False

    moved = []
    try:
        for index, entry in enumerate(entries):
            source = Path(paths.extended(entry))
            aside = staging / str(index)
            source.rename(aside)
            moved.append((source, aside))
    except OSError as e:
        log.info("brindle: couldn't set %s aside; keeping its copy: %s", entry, e)
        for source, aside in reversed(moved):
            try:
                aside.rename(source)
            except OSError as restore_error:
                log.error("brindle: couldn't restore %s from %s: %s", source, aside, restore_error)
        try:
            staging.rmdir()
        except OSError as cleanup_error:
            log.warning("brindle: couldn't remove staging directory %s: %s", staging, cleanup_error)
        return False
    return _delete_cache_paths([staging])


def _manifests(checkouts: set[Path]) -> dict[Path, tuple | str | None]:
    """Each checkout's commit, Cargo.lock and Cargo.toml as they stand: a branch
    switch moves the commit (and with it any member crate's manifest), and
    changes which copies the checkout uses."""
    def stamp(path: Path) -> tuple | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return st.st_ino, st.st_size, st.st_mtime_ns

    def commit(checkout: Path) -> str | object:
        # An override would make git report another checkout's commit; an unreadable
        # HEAD is unknown. Either way it equals nothing, so no copy is swept.
        if any(os.environ.get(name) for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
            return object()
        try:
            return git.head(checkout) or object()
        except git.GitError:
            return object()

    found: dict[Path, tuple | str | None] = {c / "HEAD": commit(c) for c in checkouts}
    found.update({c / name: stamp(c / name) for c in checkouts for name in ("Cargo.lock", "Cargo.toml")})
    return found


def _sweep_cache(db, root: Path, target: Path, checkouts: set[Path], marked: dict[Path, set[str]],
                 dry_run: bool, manifests: dict[Path, tuple | None] | None = None) -> tuple[list[dict], int]:
    records = []
    with _cargo_locks(target.parent) as locked:
        if not locked or _redirected(target):
            return records, 0

        def unchanged() -> bool:
            # A build in a profile that had no lock when we took them holds one that isn't ours,
            # and a checkout whose manifests changed since its mark may use copies it didn't mark.
            # Manifests first: reading them can take a while (it runs git). The
            # quick checks of who is at work, and of the locks, come after it.
            return ((manifests is None or manifests == _manifests(checkouts))
                    and checkouts == _cache_checkouts(db, root) and target.parent.name not in _busy_caches(db)
                    and not _new_lock(locked))

        for profile, live in sorted(marked.items()):
            if profile.resolve() != profile:
                continue
            for fp, entries in _unused_copies(profile, live):
                size = sum(size_of(paths.extended(p)) for p in entries)
                if not unchanged():
                    return records, 0
                ok = dry_run or _delete_cache_copy(profile, entries)
                records.append({"path": str(fp), "size": size, "removed": ok,
                                "why": None if ok else "couldn't remove the copy"})
        scratch = target / "tmp"
        if scratch.is_dir() and not _redirected(scratch):
            entries = list(scratch.iterdir())
            size = sum(size_of(paths.extended(p)) for p in entries)
            if entries and unchanged():
                ok = dry_run or _delete_cache_paths(entries)
                records.append({"path": str(scratch), "size": size, "removed": ok,
                                "why": None if ok else "couldn't empty tmp"})
    return records, 0


def _remove_cache(folder: Path, locks: ExitStack, *, basename: str | None = None) -> bool:
    """After checking the Cargo locks, rename the whole cache before deleting it."""
    aside = folder.with_name(f"{basename or folder.name}{_OLD}{time.time_ns()}")
    if _new_lock(locks):
        # A build began in a new profile after the locks were taken; its lock isn't ours.
        log.info("brindle: a build started in %s; it stays this time", folder)
        return False
    try:
        if sys.platform == "win32":
            # Windows refuses to rename a directory with open files, including
            # our own lock handles. Once they close, the rename itself refuses
            # any Cargo process that opened a lock in the meantime.
            locks.close()
        os.rename(paths.extended(folder), paths.extended(aside))
    except OSError as e:
        log.warning("brindle: couldn't set %s aside: %s", folder, e)
        return False
    return _delete_cache_paths([aside])


def _old_targets(target: Path) -> list[Path]:
    """Targets a failed or interrupted whole-target deletion set aside."""
    prefix = f"{target.name}{_OLD}"
    return [old for old in sorted(target.parent.glob(f"{prefix}*"))
            if old.name.removeprefix(prefix).isdigit() and not _redirected(old) and old.is_dir()]


def _recover_old_targets(db, root: Path, target: Path, checkouts: set[Path],
                         dry_run: bool = False) -> tuple[bool, list[dict]]:
    """Clear targets left behind by a failed or interrupted whole-target
    deletion; a dry run takes the same checks and only lists them."""
    recovered, records = True, []
    for old in _old_targets(target):
        with _cargo_locks(target.parent) as locked:
            if not locked:
                return False, records
            size = size_of(paths.extended(old))
            # Revalidated after sizing, which can take a while: just before the removal.
            if (checkouts != _cache_checkouts(db, root) or target.parent.name in _busy_caches(db)
                    or _new_lock(locked)):
                return False, records
            ok = dry_run or _remove_cache(old, locked, basename=target.name)
            records.append({"path": str(old), "size": size, "removed": ok,
                            "why": None if ok else "couldn't remove the set-aside target"})
            recovered = recovered and ok
    return recovered, records


def prune_caches(db, to: int, here: str | None = None, dry_run: bool = False) -> list[dict]:
    """Sweep unmarked Cargo copies and remove dead repo caches. Wipe eligible
    targets, least recently used first, to meet ``to``. A dry run runs the marks
    and previews deletions. One sweep at a time across processes (the daemon's
    and ``brindle clean --caches``): another running makes this a no-op, else
    both would measure the same excess and each wipe a target for it."""
    top = cache_top()
    if _redirected(top) or not top.is_dir():
        return []
    sweeping = ExitStack()
    try:
        sweeping.enter_context(filelock.locked(top / _SWEEP_LOCK, blocking=False))
    except BlockingIOError:
        log.info("brindle: another shared cache sweep is running; this one stops")
        return []
    with sweeping:
        return _prune_caches(db, top.resolve(), to, here, dry_run)


def _prune_caches(db, top: Path, to: int, here: str | None, dry_run: bool) -> list[dict]:
    known = _known_caches(db, here)
    out = []
    preview = 0
    targets = []
    for cache in _cache_dirs(top):
        if _STAGED_CACHE.fullmatch(cache.name):
            # An unknown repo's cache, set aside by a removal that didn't finish.
            with _cargo_locks(cache) as locked:
                if not locked:
                    continue
                size = size_of(paths.extended(cache))
                if _new_lock(locked):
                    continue
                ok = dry_run or _delete_cache_paths([cache])
                out.append({"path": str(cache), "size": size, "removed": ok,
                            "why": None if ok else "couldn't remove the cache"})
                if dry_run:
                    preview += size
            continue
        # A CARGO_TARGET_DIR override into a managed cache sends every repo's
        # builds there: it is no dead repo's, and no one repo's mark covers it.
        overridden = cache == build_caches.managed_cache(os.environ.get("CARGO_TARGET_DIR"))
        if cache.name not in known:
            if not _REPO_CACHE.fullmatch(cache.name) or overridden:
                continue   # not a repo cache brindle made, or one every repo uses: leave it be
            with _cargo_locks(cache) as locked:
                size = size_of(paths.extended(cache))
                if not locked or cache.name in _busy_caches(db):
                    continue
                if cache.name in _known_caches(db, here) or _new_lock(locked):
                    continue
                ok = dry_run or _remove_cache(cache, locked)
                out.append({"path": str(cache), "size": size, "removed": ok,
                            "why": None if ok else "couldn't remove the cache"})
                if dry_run:
                    preview += size
            continue
        root, last_used = known[cache.name]
        target = cache / "cargo-target"
        checkouts = _cache_checkouts(db, root)
        recovered, old_records = _recover_old_targets(db, root, target, checkouts, dry_run)
        out.extend(old_records)
        if dry_run:
            preview += sum(r["size"] for r in old_records)
        if not target.is_dir() or _redirected(target):
            continue
        manifests = _manifests(checkouts)
        marked = {} if overridden else _mark_cache(db, root, target, checkouts, manifests)
        if marked is None:
            continue
        records, scratch = (_sweep_cache(db, root, target, checkouts, marked, dry_run, manifests) if marked
                            else ([], 0))
        out.extend(records)
        reclaimed = sum(r["size"] for r in records if r["removed"]) + scratch
        if dry_run:
            preview += reclaimed
        # A failed whole-target deletion should not trigger another for this repo.
        if recovered and (sys.platform != "win32" or all(r["removed"] for r in records)):
            targets.append((last_used, target, root, checkouts, reclaimed))

    total = size_of(paths.extended(top)) - preview
    for _, target, root, checkouts, reclaimed in sorted(targets):
        if total <= to:
            break
        with _cargo_locks(target.parent) as locked:
            if not locked or _redirected(target):
                continue
            size = size_of(paths.extended(target)) - (reclaimed if dry_run else 0)
            # Measure again under the locks: a `cargo clean` may have freed space since.
            total = size_of(paths.extended(top)) - preview
            if total <= to:
                break
            if (checkouts != _cache_checkouts(db, root) or target.parent.name in _busy_caches(db)
                    or _new_lock(locked)):
                continue
            ok = dry_run or _remove_cache(target, locked)
            if ok and dry_run:
                preview += size   # the preview's removals stay on disk
            if ok:
                total -= size
            out.append({"path": str(target), "size": size, "removed": ok,
                        "why": None if ok else "couldn't remove the target"})
    return out


def cache_cap(gb: float | None = None) -> int:
    """Bytes to prune the shared caches to: ``gb`` as given (0 means empty them),
    else ``retention.cache_gb``, where 0 disables the cap."""
    if gb is not None:
        return int(gb * GB)
    cap = retention().cache_gb
    return int(cap * GB) if cap else sys.maxsize


_trimming = threading.Lock()
_cache_sweep: threading.Thread | None = None   # the latest background sweep


def trim_caches_in_background(db, now: float | None = None) -> threading.Thread | None:
    """Sweep the caches, then clear pytest leftovers, on a thread and
    connection of its own: either can take minutes, and its caller (the
    daemon's watch loop) must not wait. One at a time: a sweep already
    running makes this a no-op."""
    global _cache_sweep
    if not _trimming.acquire(blocking=False):
        return None

    def work() -> None:
        from brindle.db import DB

        try:
            own = DB(db.path)
            try:
                trim_caches(own)
            finally:
                own.conn.close()
        except Exception:  # noqa: BLE001
            log.exception("brindle: the shared cache sweep failed")
        try:
            clean_pytest_leftovers(now=now)
        except Exception:  # noqa: BLE001
            log.exception("brindle: clearing pytest leftovers failed")
        finally:
            _trimming.release()

    _cache_sweep = threading.Thread(target=work, name="brindle-cache-sweep", daemon=True)
    try:
        _cache_sweep.start()
    except RuntimeError:
        _trimming.release()
        raise
    return _cache_sweep


def trim_caches(db) -> None:
    """Sweep daily, with ``retention.cache_gb`` as the cap (0 disables the cap)."""
    try:
        prune_caches(db, cache_cap())
    except Exception:  # noqa: BLE001
        log.exception("brindle: pruning the shared caches failed")


# -- Spotlight --------------------------------------------------------------------------


def cache_dirs() -> list[Path]:
    """brindle's cache folders (``BRINDLE_CACHE_DIR`` overrides them)."""
    override = os.environ.get("BRINDLE_CACHE_DIR")
    if override:
        return [Path(override)]
    caches = Path.home() / "Library" / "Caches"
    return [caches / "com.pawdelta.brindle", caches / "brindle-desktop"]


def keep_out_of_spotlight(*dirs: Path) -> None:
    """On macOS, a ``.metadata_never_index`` in each existing folder of ``dirs``
    so Spotlight doesn't index build churn. Idempotent; never raises."""
    if sys.platform != "darwin":
        return
    for d in dirs:
        try:
            if d.is_dir() and not (d / NEVER_INDEX).exists():
                (d / NEVER_INDEX).touch()
        except OSError:
            pass


# -- the storage report and `brindle clean` ---------------------------------------------


def storage_report(db, here: str | None = None, now: float | None = None) -> dict:
    """What the daemon's ``GET /v1/storage``, ``brindle doctor`` and ``brindle
    clean --dry-run`` show: every worktree (``Tree.to_json``) biggest first,
    brindle's disk use by category, free space, and dead branches."""
    from brindle import history, trash

    items = all_trees(db, here, now)
    backups, logs, past = _backups(), _logs(), aged(now)
    categories = [
        {"name": "worktrees", "size": sum(t.size for t in items), "detail": f"{len(items)} worktree(s)"},
        {"name": "build dirs", "size": sum(t.build_size for t in items),
         "detail": "of the worktrees: " + ", ".join(sorted(BUILD_DIRS))},
        {"name": "archive", "size": size_of(history.archive_dir()), "detail": str(history.archive_dir())},
        {"name": "trash", "size": size_of(trash.directory()), "detail": str(trash.directory())},
        {"name": "shared caches", "size": size_of(cache_top()),
         "detail": f"{cache_top()} (swept daily, capped by retention.cache_gb; brindle clean --caches)"},
        {"name": "database backups", "size": sum(p.stat().st_size for p in backups),
         "detail": f"{len(backups)} {BACKUP_GLOB}"},
        {"name": "logs", "size": sum(p.stat().st_size for p in logs),
         "detail": f"{config.brindle_home()}/*.log"},
        {"name": "past retention", "size": sum(i.size for i in past), "detail": f"{len(past)} item(s)"},
    ]
    branches = []
    for root in _repos(db, here):
        try:
            branches += [{"repo_root": root, "name": b.name, "sha": b.sha, "last_commit": b.last_commit,
                          "merged": b.merged} for b in dead_branches(db, root, now)]
        except git.GitError:
            continue
    try:
        free = free_bytes(here or config.brindle_home())
    except OSError:
        free = None
    return {"worktrees": [t.to_json() for t in items], "categories": categories,
            "reclaimable": sum(t.size for t in items if t.reason is None) + sum(i.size for i in past),
            "free_bytes": free, "low_disk": low_disk(here), "dead_branches": branches}


def report_lines(report: dict) -> list[str]:
    """``storage_report`` as lines for the terminal."""
    lines = [", ".join(f"{c['name']} {human(c['size'])}" for c in report["categories"])]
    for t in report["worktrees"]:
        when = time.strftime("%Y-%m-%d", time.localtime(t["last_activity"]))
        flag = f"; kept: {t['reason']}" if t["reason"] else ""
        lines.append(f"{t['state']:9} {human(t['size']):>8} (build {human(t['build_size'])}) {t['path']} "
                     f"[{t['branch']}, last activity {when}{flag}]")
    for b in report["dead_branches"]:
        when = time.strftime("%Y-%m-%d", time.localtime(b["last_commit"]))
        lines.append(f"branch {b['name']} in {b['repo_root']}: "
                     f"{'merged' if b['merged'] else 'unmerged, no worktree'}, last commit {when}")
    if report["low_disk"]:
        lines.append(report["low_disk"])
    return lines
