"""Workspaces: a git worktree on its own branch, plus the tmux session its
agents run in.

Lifecycle:
  create  -> fetch base, ``git worktree add``, record base, copy local files,
             reserve a port block, run setup
  work    -> diff vs. base, sync (rebase/merge base in), commit, push, PR,
             merge back
  remove  -> refuse if dirty (unless forced), run teardown, kill tmux,
             remove worktree, and its branch once fully merged (delete_merged_branches)
"""

from __future__ import annotations

import filecmp
import glob
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

# rewind and history are imported here, not when they're needed: brindle may
# be running from the very worktree ``remove`` deletes (a reviewer's `uv run`
# in it), and a module first imported after that can't be found, which left
# the row behind.
from brindle import build_caches, disk, git, github_checks, github_prs, history, paths, rewind, services, spawn, tmux
from brindle.config import (
    PORT_BLOCK_SIZE,
    PORT_RANGE_START,
    PR_FOOTER as PR_FOOTER,
    PR_LOGO as PR_LOGO,
    RepoConfig,
    brindle_home,
    load_repo_config,
    workspace_config,
    worktree_root,
    worktrees_dir,
)
from brindle.db import DB, GoalArchiveError, Workspace

log = logging.getLogger(__name__)

ROOT_NAME = "root"


class WorkspaceError(RuntimeError):
    pass


@dataclass
class SetupResult:
    ok: bool
    log: str
    waiting: str | None = None   # not run: why it waits ("waiting for disk: ..."), see setup_admitted


# -- lookup ----------------------------------------------------------------


def config_for(db: DB, ws: Workspace) -> RepoConfig:
    """``ws``'s config: a session's own workspace (it holds a supervisor) reads
    its own branch, a worker's reads the session branch it was cut from."""
    return workspace_config(ws, session=any(a.profile == "supervisor" for a in db.list_agents(ws.id)))


def workspace_env(ws: Workspace, cfg: RepoConfig | None = None) -> dict[str, str]:
    env = {
        "BRINDLE_ROOT_PATH": ws.repo_root,
        "BRINDLE_WORKSPACE_PATH": ws.path,
        "BRINDLE_WORKSPACE_NAME": ws.name,
        "BRINDLE_WORKSPACE_ID": ws.id,
        "BRINDLE_BRANCH": ws.branch,
    }
    if ws.base_branch:
        env["BRINDLE_BASE_BRANCH"] = ws.base_branch
    if ws.port_base is not None:
        env["BRINDLE_PORT_BASE"] = str(ws.port_base)
    for key in ("BRINDLE_HOME", "BRINDLE_TMUX_SOCKET", "BRINDLE_CLAUDE_BIN"):
        if key in os.environ:
            env[key] = os.environ[key]
    if ws.kind != "main" and os.path.isdir(ws.repo_root):
        try:
            cfg = cfg or workspace_config(ws)
            env.update(build_caches.env(ws.repo_root, cfg))
            env.update(services.env(ws, cfg))
        except ValueError:
            pass  # a broken config is reported elsewhere
    return env


def run_setup_commands(ws: Workspace, cfg: RepoConfig, *, anyway: bool = False) -> SetupResult:
    """Run ``cfg.setup`` in a new worktree, cloning node_modules from a base
    checkout instead of installing where the lockfile matches (build_caches).
    Held while free disk is low, as ``setup_admitted`` is, unless ``anyway``."""
    why = None if anyway or not cfg.setup else disk.low_disk(ws.repo_root)
    if why is not None:
        return SetupResult(False, f"{why}; setup not run (`brindle setup --anyway` runs it now)", why)
    bases = [ws.repo_root]
    if ws.base_branch:
        try:
            found = git.worktree_for_branch(ws.repo_root, ws.base_branch)
        except git.GitError:
            found = None
        if found:
            bases.insert(0, found)
    env = workspace_env(ws, cfg)
    log: list[str] = []
    with build_caches.in_use({**os.environ, **env}, ws.path):   # a later step may run what an earlier one built
        for cmd in cfg.setup:
            cloned = build_caches.clone_node_modules(cmd, ws.path, bases)
            if cloned:
                log.append(cloned)
                continue
            result = run_commands([cmd], ws.path, env)
            log.append(result.log)
            if not result.ok:
                return SetupResult(False, "\n".join(log).strip())
    return SetupResult(True, "\n".join(log).strip())


@contextmanager
def checkout_for_check(ws: Workspace, sha: str, cfg: RepoConfig):
    """Run a pinned check without moving the session's branch or checkout."""
    if git.head(ws.path) == sha:
        yield ws
        return
    from brindle import trash

    if not trash._windows():
        with tempfile.TemporaryDirectory(prefix="brindle-phase-") as directory:
            path = str(Path(directory) / "checkout")
            try:
                yield _pinned_checkout(ws, sha, cfg, path)
            finally:
                git.run(["worktree", "remove", "--force", "--", path], ws.path, check=False)
        return
    # Windows: deleted whole or not at all. A process the check started may still
    # hold one of its files; the check's own result stands either way, and the
    # checkout is left (registered, so git knows it) rather than half deleted.
    directory = tempfile.mkdtemp(prefix="brindle-phase-")
    path = str(Path(directory) / "checkout")
    try:
        yield _pinned_checkout(ws, sha, cfg, path)
    finally:
        try:
            if os.path.isdir(path):
                trash.delete_whole(path)
            git.run(["worktree", "prune"], ws.path, check=False)
            trash.rmtree(directory)
        except OSError as e:
            log.warning("brindle: the pinned check's checkout was kept, at %s: %s", directory, e)


def _pinned_checkout(ws: Workspace, sha: str, cfg: RepoConfig, path: str) -> Workspace:
    git.run(["worktree", "add", "--detach", "--", path, sha], ws.path)
    pinned = replace(ws, path=path)
    _copy_local_files(ws.repo_root, path, cfg.copy)
    if cfg.setup:
        setup = run_setup_commands(pinned, cfg)
        if not setup.ok:
            raise WorkspaceError(f"couldn't set up the checkout for {sha[:12]}:\n{setup.log}")
    return pinned


def resolve(db: DB, ref: str, cwd: str | None = None) -> Workspace:
    """Find a workspace by id, by name within the current repo, or by a
    unique name across all repos."""
    ws = db.get_workspace(ref)
    if ws:
        return ws
    repo_root = None
    try:
        repo_root = git.main_repo_root(cwd or os.getcwd())
    except git.GitError:
        pass
    if repo_root:
        for ws in db.find_workspaces(repo_root):
            if ws.name == ref or ws.branch == ref:
                return ws
    matches = [w for w in db.find_workspaces() if w.name == ref or w.branch == ref]
    if len(matches) == 1:
        return matches[0]
    if matches:
        ids = ", ".join(w.id for w in matches)
        raise WorkspaceError(f"{ref!r} is ambiguous; use one of: {ids}")
    raise WorkspaceError(f"no workspace named {ref!r}")


def current(db: DB, cwd: str | None = None) -> Workspace | None:
    try:
        top = git.toplevel(cwd or os.getcwd())
    except git.GitError:
        return None
    return db.workspace_by_path(top)


# -- creation --------------------------------------------------------------


def _repo_slug(repo_root: str) -> str:
    return git.slug(Path(repo_root).name) or "repo"


def _db_slug(db: DB, repo_root: str) -> str:
    """The id prefix for ``repo_root``'s workspaces. It is the folder slug,
    unless another repo already uses it (two repos in same-named folders);
    then a numeric suffix keeps ids distinct. A repo keeps the prefix its
    existing workspaces have."""
    base = _repo_slug(repo_root)
    owners: dict[str, str] = {}
    for w in db.find_workspaces():
        owners.setdefault(w.id.split("/", 1)[0], w.repo_root)
    # Pool worktrees from before #182 live under ~/.brindle/worktrees/<slug>/_w/<token>.
    legacy = worktrees_dir()
    for row in db.conn.execute("SELECT path, repo_root FROM pool_entries"):
        if paths.same(Path(row["path"]).parent.parent.parent, legacy):
            owners.setdefault(Path(row["path"]).parent.parent.name, row["repo_root"])
    slug, n = base, 2
    while not paths.same(owners.get(slug, repo_root), repo_root):
        slug, n = f"{base}-{n}", n + 1
    return slug


def new_worktree_root(repo_root: str, cfg: RepoConfig | None = None) -> Path:
    """``worktree_root`` for a worktree about to be added there, kept out of
    the repo's ``git status`` when it lies inside the checkout."""
    root = worktree_root(repo_root, cfg)
    git.exclude(repo_root, root)
    root.mkdir(parents=True, exist_ok=True)   # a worktree is added there next
    disk.keep_out_of_spotlight(root, brindle_home())
    return root


def _session_name(repo_root: str, name: str, slug: str | None = None) -> str:
    # tmux forbids '.' and ':' in session names.
    return f"brindle_{slug or _repo_slug(repo_root)}_{name}".replace(".", "_").replace(":", "_")


def _unique_name(db: DB, repo_root: str, branch: str) -> str:
    base = git.slug(branch) or "ws"
    taken = {w.name for w in db.find_workspaces(repo_root)} | {ROOT_NAME}
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    return name


def _next_port_base(db: DB) -> int:
    used = db.used_port_bases()
    port = PORT_RANGE_START
    while port in used:
        port += PORT_BLOCK_SIZE
    return port


def _copy_local_files(
    repo_root: str, dest: str, patterns: list[str], overwrite_changed: bool = False
) -> list[str]:
    """Copy gitignored/untracked files (``.env`` etc.) that a fresh checkout
    lacks. Never overwrites a directory, or a file whose content already
    matches. With ``overwrite_changed`` (a pool claim, where the file was
    copied whenever the entry was built and the root's copy may have moved on
    since), a file that already exists but differs is overwritten too."""
    copied = []
    for pattern in patterns:
        for src in glob.glob(os.path.join(repo_root, pattern), recursive=True):
            rel = os.path.relpath(src, repo_root)
            if rel.startswith(".."):
                continue
            target = os.path.join(dest, rel)
            if os.path.exists(target):
                if (
                    overwrite_changed
                    and os.path.isfile(src)
                    and os.path.isfile(target)
                    and not filecmp.cmp(src, target, shallow=False)
                ):
                    shutil.copy2(src, target)
                    copied.append(rel)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.isdir(src):
                shutil.copytree(src, target)
            else:
                shutil.copy2(src, target)
            copied.append(rel)
    return copied


def run_commands(commands: list[str], cwd: str, env: dict[str, str]) -> SetupResult:
    log: list[str] = []
    full_env = {**os.environ, **env}
    with build_caches.in_use(full_env, cwd):
        for cmd in commands:
            log.append(f"$ {cmd}")
            proc = spawn.action(spawn.shell_line(cmd), cwd=cwd, env=full_env)
            if proc.stdout:
                log.append(proc.stdout.rstrip())
            if proc.stderr:
                log.append(proc.stderr.rstrip())
            if proc.returncode != 0:
                log.append(f"(exit {proc.returncode})")
                return SetupResult(False, "\n".join(log))
    return SetupResult(True, "\n".join(log))


def setup_admitted(commands: list[str], cwd: str, env: dict[str, str], repo_root: str, *,
              anyway: bool = False) -> SetupResult:
    """``run_commands`` for setup, which builds (dependencies, a venv,
    node_modules): held while free disk is low (``disk.low_disk``), unless
    ``anyway`` (the person's ``brindle setup --anyway``, or a start a
    supervisor forced). Held, it runs nothing and says why in ``waiting``."""
    why = None if anyway or not commands else disk.low_disk(repo_root)
    if why is not None:
        return SetupResult(False, f"{why}; setup not run (`brindle setup --anyway` runs it now)", why)
    return run_commands(commands, cwd, env)


def live_workers(db: DB, ws: Workspace) -> list:
    """Agents in ``ws`` whose process is still running."""
    from brindle import agents

    return [a for a in db.list_agents(ws.id) if agents.is_alive(a)]


def _is_worktree_gutted(path: str | Path) -> bool:
    """True if directory is missing, or is a worktree where files were wiped by an interrupted removal."""
    p = Path(path)
    if not p.is_dir():
        return True
    if not (p / ".git").exists():
        return True
    try:
        deleted = git.out(["ls-files", "--deleted"], p).splitlines()
        tracked = git.out(["ls-files"], p).splitlines()
        if not any(p.glob("[!.]*")):
            return True
        if tracked and len(deleted) > 0 and len(deleted) >= len(tracked) / 2:
            return True
    except git.GitError:
        return True
    return False


def _reuse_registered(db: DB, repo_root: str, branch: str, base: str) -> Created | None:
    """A workspace already registered for ``branch``: refuse if a worker is
    live in it, else hand it back (recreating its worktree if the folder is
    gone or gutted) rather than registering a second row on the same branch and path."""
    registered = db.workspaces_sharing(repo_root, branch=branch)
    if not registered:
        return None
    for ws in registered:
        live = live_workers(db, ws)
        if live:
            raise WorkspaceError(
                f"branch {branch!r} already has workspace {ws.id} with a live worker "
                f"({live[0].id}); message that worker, or wait for it to finish, instead of "
                "starting another on the same branch"
            )
    ws = registered[0]
    how = "existing"
    if not os.path.isdir(ws.path) or _is_worktree_gutted(ws.path):
        if os.path.isdir(ws.path):
            git_file = Path(ws.path) / ".git"
            if git_file.exists():
                try:
                    proc = git.run(["status", "--porcelain", "--untracked-files=all"], ws.path)
                    lines = [l for l in proc.stdout.splitlines() if l.strip()]
                    dirty_work = []
                    for line in lines:
                        code = line[:2]
                        path_str = line[3:]
                        if code == " D":
                            continue
                        dirty_work.append(path_str)
                    if dirty_work:
                        shown = ", ".join(dirty_work[:5])
                        raise WorkspaceError(
                            f"workspace {ws.id} at {ws.path} appears damaged but has uncommitted or untracked work ({shown}). "
                            "brindle won't overwrite it: commit or move those files, then assign again."
                        )
                    git.run(["checkout", "HEAD", "--", "."], ws.path)
                    return Created(ws, "existing", branch, [], None)
                except git.GitError:
                    pass

            surviving = [f.name for f in Path(ws.path).iterdir() if f.name != ".git"]
            if surviving:
                shown = ", ".join(surviving[:5])
                raise WorkspaceError(
                    f"workspace {ws.id} at {ws.path} appears damaged but has surviving files ({shown}). "
                    "brindle won't overwrite them: move them out of the folder, then assign again."
                )
            # Nothing but a lost or broken .git link: check the branch out into this
            # very folder, so panes, shells and a tmux server sitting in it keep a
            # live directory (same inode). Only the link file goes.
            if git_file.is_file() or git_file.is_symlink():
                git_file.unlink()
            git.run(["worktree", "prune"], repo_root, check=False)
            try:
                return Created(ws, git.add_worktree(repo_root, ws.path, branch, base), branch, [], None)
            except git.GitError:
                pass
            # Repairing in place failed: replacing the folder would strand anything in it.
            if disk.live_in(db, ws.path, own=ws, stops_work=True):   # the last check: its session goes next
                raise WorkspaceError(
                    f"workspace {ws.id} at {ws.path} is damaged and can't be repaired in place, and it "
                    "is in use: a process or a pane is in it, someone is attached to its session (or "
                    "that can't be told). It is kept; leave the folder (or close what runs there), "
                    "then assign again."
                )
        # The folder is deleted (or already gone) and made again at the same path:
        # every pane of the workspace's session (no live worker, see above) would be
        # left in the dead copy, so the session ends first, as remove() ends it.
        _rescue_sidebar(db, ws)
        tmux.kill_session(ws.tmux_session)
        try:
            git.remove_worktree(repo_root, ws.path, force=True)
        except git.GitError:
            pass  # add_worktree below says why if the folder is still there
        git.run(["worktree", "prune"], repo_root, check=False)
        how = git.add_worktree(repo_root, ws.path, branch, base)
    return Created(ws, how, branch, [], None)


@dataclass
class Created:
    workspace: Workspace
    how: str               # "new", "existing", "remote" branch, or "pool"
    start_point: str
    copied: list[str]
    setup: SetupResult | None
    # create(defer_setup=True): the services and setup commands still to run, for the
    # caller to run once what it needs first (a supervisor's launch) is done.
    finish: Callable[[], SetupResult | None] | None = None


def _is_base_tip(repo_root: str, base: str, sha: str) -> bool:
    """Whether ``sha`` is ``base``'s tip, locally or on origin as last fetched."""
    for ref in (f"refs/heads/{base}", f"refs/remotes/origin/{base}"):
        proc = git.run(["rev-parse", "--verify", "--quiet", ref], repo_root, check=False)
        if proc.returncode == 0 and proc.stdout.strip() == sha:
            return True
    return False


def branch_name(repo_root: str, branch: str, apply_prefix: bool = True) -> str:
    """The branch ``create`` makes for ``branch``: with the repo's
    ``branch_prefix`` (unless ``apply_prefix`` is off), sanitized."""
    prefix = load_repo_config(repo_root).branch_prefix if apply_prefix else ""
    # A takeover supplies the old branch's full name, already prefixed.
    return git.sanitize_branch(branch if branch.startswith(prefix) else f"{prefix}{branch}")


def _taken_branch_names(repo_root: str, cfg: RepoConfig) -> list[str]:
    """Local branch names and the worktree folders (relative to the worktree
    root) already there, for ``windows_branch_problem``."""
    names = git.run(["for-each-ref", "--format=%(refname:short)", "refs/heads"], repo_root).stdout.split()
    root = worktree_root(repo_root, cfg)
    for wt in git.list_worktrees(repo_root):
        try:
            names.append(Path(wt["worktree"]).relative_to(root).as_posix())
        except ValueError:
            pass
    return names


def create(
    db: DB,
    repo_path: str,
    branch: str,
    base: str | None = None,
    *,
    fetch: bool | None = None,
    start: str | None = None,
    run_setup: bool = True,
    apply_prefix: bool = True,
    reuse_registered: bool = False,
    session_root: str | None = None,
    setup_anyway: bool = False,
    defer_setup: bool = False,
    exclusive: bool = False,
) -> Created:
    """``reuse_registered`` (assign/handoff): a branch that already has a
    registered workspace reuses it, or is refused while a worker is live in
    it. Otherwise (``brindle new``) a taken branch is an error from git.
    ``exclusive``: ``branch`` must be new, made here by git (which refuses a
    name taken by then), never an existing local or remote branch or a pool entry.
    Setup waits while free disk is low (``setup_admitted``; ``setup_anyway``:
    run it regardless). ``defer_setup``: the worktree's services and setup
    commands don't run here; the result's ``finish`` runs them."""
    repo_root = git.main_repo_root(repo_path)
    cfg: RepoConfig = load_repo_config(repo_root)
    branch = branch_name(repo_root, branch, apply_prefix)
    base = base or cfg.base_branch or git.default_branch(repo_root)
    if branch == base:
        raise WorkspaceError(f"branch {branch!r} is the base branch; pick a new branch name")
    if git.WINDOWS_NAMES:     # before anything is created
        if problem := git.windows_branch_problem(branch, _taken_branch_names(repo_root, cfg)):
            raise WorkspaceError(f"branch {branch!r} can't get a worktree on Windows: {problem}")
    cfg = load_repo_config(repo_root, branch=base)  # setup, copy and checks as committed on the base

    if reuse_registered:
        existing = _reuse_registered(db, repo_root, branch, base)
        if existing is not None:
            return existing

    name = _unique_name(db, repo_root, branch)

    start_point = start or git.resolve_start_point(
        repo_root, base, cfg.fetch if fetch is None else fetch
    )
    start_sha = git.out(["rev-parse", start_point], repo_root)

    # A pool entry is only a safe substitute for `git worktree add` when
    # `branch` doesn't already exist locally or on origin -- claiming would
    # otherwise reset an existing branch's history onto the pool's base sha --
    # and when the new branch is meant to start at the base branch's current
    # tip, the same thing a pool fill builds from: either the caller didn't
    # ask for a specific `start` at all (the common case -- a worker's base
    # is the caller's own branch), or an explicit `start` happens to resolve
    # to the base branch's own tip, locally or on origin as last fetched (a
    # new session's worktree starts there: rebind moves the entry forward, and
    # setup runs again only if the lockfiles differ). Not, e.g., create_from_pr,
    # where `start` is a fetched PR head unrelated to `base`.
    claimed = None
    pool_workspace = None
    eligible_pool_claim = (
        run_setup
        and not exclusive
        and not git.branch_exists(repo_root, branch)
        and not git.remote_branch_exists(repo_root, branch)
        and (start is None or _is_base_tip(repo_root, base, start_sha))
    )
    if eligible_pool_claim:
        from brindle import pool

        rebind_failure: tuple[str, str, git.GitError | OSError] | None = None
        with pool.claim_lock(repo_root):
            candidate = pool.claim(db, repo_root, base)
            if candidate is not None:
                db.mark_pool_claim_target(candidate.claim_token, branch)
                try:
                    pool.rebind(repo_root, candidate, branch, start_sha)
                except (git.GitError, OSError) as error:
                    db.mark_pool_claim_cleanup_pending(candidate.claim_token)
                    rebind_failure = (candidate.claim_token, candidate.path, error)
                    candidate = None
                if candidate is not None:
                    claimed = candidate
                    path = claimed.path
                    how = "pool"
                    git.install_attribution_hook(path)
                    git.set_base(repo_root, branch, base)

                    slug = _db_slug(db, repo_root)
                    pool_workspace = Workspace(
                        id=f"{slug}/{name}",
                        repo_root=repo_root,
                        name=name,
                        kind="worktree",
                        branch=branch,
                        base_branch=base,
                        path=path,
                        port_base=(
                            claimed.port_base
                            if claimed.port_base is not None
                            else _next_port_base(db)
                        ),
                        tmux_session=_session_name(repo_root, name, slug),
                        created_at=time.time(),
                        session_root=session_root,
                    )
                    db.add_pool_claimed_workspace(
                        pool_workspace,
                        claimed.claim_token,
                    )

        if rebind_failure is not None:
            claim_token, claim_path, rebind_error = rebind_failure
            try:
                reservation = db.pool_cleanup_reservation(repo_root, claim_path)
                cleanup_succeeded = (
                    reservation is not None
                    and reservation.claim_token == claim_token
                    and pool._cleanup_reservation(db, repo_root, reservation, cfg)
                )
            except Exception as cleanup_error:
                raise rebind_error from cleanup_error
            if not cleanup_succeeded or any(
                claim.claim_token == claim_token for claim in db.pool_claims(repo_root)
            ):
                raise rebind_error

    if pool_workspace is None:
        wt_root = new_worktree_root(repo_root, cfg)
        path = str(wt_root / git.worktree_folder(wt_root, branch))
        if os.path.exists(path):
            raise WorkspaceError(f"{path} already exists; remove it or choose another branch")
        how = git.add_worktree(repo_root, path, branch, start_point, **({"exclusive": True} if exclusive else {}))
        if exclusive:
            check_fresh(repo_root, path, branch)      # before anything is done in it
        git.install_attribution_hook(path)
        git.set_base(repo_root, branch, base)

        slug = _db_slug(db, repo_root)
        ws = Workspace(
            id=f"{slug}/{name}",
            repo_root=repo_root,
            name=name,
            kind="worktree",
            branch=branch,
            base_branch=base,
            path=path,
            port_base=_next_port_base(db),
            tmux_session=_session_name(repo_root, name, slug),
            created_at=time.time(),
            session_root=session_root,
        )
        db.add_workspace(ws)
    else:
        ws = pool_workspace
    copied = _copy_local_files(repo_root, path, cfg.copy, overwrite_changed=claimed is not None)

    def finish() -> SetupResult | None:
        if run_setup:
            services.up(ws, cfg)  # before setup, so setup commands can reach them
        if claimed is None:
            return run_setup_commands(ws, cfg, anyway=setup_anyway) if run_setup and cfg.setup else None
        from brindle import pool

        setup = None
        if cfg.setup and pool.fingerprint(repo_root, start_sha, cfg) != claimed.fingerprint:
            setup = run_setup_commands(ws, cfg, anyway=setup_anyway)
        pool.fill_in_background(repo_root)
        return setup

    if defer_setup:
        return Created(ws, how, start_point, copied, None, finish)
    return Created(ws, how, start_point, copied, finish())


GH_SECONDS = 60          # a gh call that talks to GitHub
GH_REPO_SECONDS = 20     # gh repo view, which only asks about the repo


def gh_pr_view(repo_path: str, number: int) -> dict:
    """Read the PR's branch names and exact GitHub commit IDs together."""
    args = ["gh", "pr", "view", str(number), "--json", "headRefName,baseRefName,headRefOid,baseRefOid,title,body"]
    try:
        proc = github_prs.read(args, cwd=repo_path, timeout=GH_SECONDS)
    except FileNotFoundError as e:
        raise WorkspaceError("`gh` (GitHub CLI) is not installed; it's needed for --pr") from e
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorkspaceError(f"gh pr view {number}: {e}") from e
    if proc.returncode != 0:
        msg = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise WorkspaceError(f"gh pr view {number} failed: {msg}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise WorkspaceError(f"gh pr view {number}: unexpected output: {proc.stdout[:200]!r}") from e


def check_fresh(repo_root: str, path: str, branch: str) -> None:
    """Refuse unless ``path`` is still the worktree git made there for ``branch`` (git.check_live_worktree):
    checked as git makes a fresh checkout, once it is placed, and just before a session starts in it."""
    try:
        git.check_live_worktree(repo_root, path, branch)
    except git.GitError as e:
        raise WorkspaceError(str(e)) from e


def checkout_for(db: DB, repo_path: str, *, branch: str | None = None,
                 worktree: str | None = None,
                 deferred: list[Callable[[], SetupResult | None]] | None = None,
                 fresh: bool = False) -> Workspace:
    """The checkout a supervisor should run in for ``branch`` and/or
    ``worktree`` (a path): the worktree where it already is, else a new one.
    Created worktrees are brindle's own (like ``brindle new``) unless ``worktree``
    names where to put it. The repo's ``.brindle`` config applies there either
    way (see ``config.config_root``). ``deferred``: a worktree created here
    leaves its setup (``Created.finish``) on it, for after the supervisor starts.
    ``fresh`` (with ``branch`` alone): always a new worktree on a new branch,
    refused if the branch exists by the time git makes it; nothing is adopted."""
    repo_root = git.main_repo_root(repo_path)
    if fresh:
        if worktree or not branch:
            raise WorkspaceError("a fresh checkout is made for a branch alone")
        from brindle import codemap, session_sync

        made = create(db, repo_path, branch, apply_prefix=False, start=session_sync.fresh_start(repo_root),
                      defer_setup=deferred is not None, exclusive=True)
        if made.finish is not None and deferred is not None:
            deferred.append(made.finish)
        check_fresh(repo_root, made.workspace.path, branch)      # still it, once placed
        codemap.seed_session(made.workspace.path, made.workspace.repo_root)
        return made.workspace
    if worktree:
        path = Path(worktree).expanduser().resolve()
        if (path / ".git").exists():
            live = git.current_branch(path)
            if branch and live != branch:
                raise WorkspaceError(f"{path} has {live or 'a detached HEAD'} checked out, not {branch!r}")
            ws = adopt_root(db, str(path))
            from brindle import codemap
            codemap.seed_session(ws.path, ws.repo_root)
            return ws
        if not branch:
            raise WorkspaceError(f"{path} isn't a worktree yet; pass --branch to create one there")
        from brindle import session_sync

        # A new session branch: from origin's default branch as just fetched.
        git.add_worktree(repo_root, path, branch, session_sync.fresh_start(repo_root))
        ws = adopt_root(db, str(path))
        from brindle import codemap
        codemap.seed_session(ws.path, ws.repo_root)
        return ws
    if not branch:
        raise WorkspaceError("give a branch or a worktree path")
    existing = git.worktree_for_branch(repo_root, branch)
    if existing:
        ws = adopt_root(db, existing)
    else:
        from brindle import session_sync

        # A new session branch starts from origin's default branch as just fetched.
        new = not git.branch_exists(repo_root, branch) and not git.remote_branch_exists(repo_root, branch)
        made = create(db, repo_path, branch, apply_prefix=False,
                      start=session_sync.fresh_start(repo_root) if new else None,
                      defer_setup=deferred is not None)
        ws = made.workspace
        if made.finish is not None and deferred is not None:
            deferred.append(made.finish)
    from brindle import codemap
    codemap.seed_session(ws.path, ws.repo_root)
    return ws


def checkout_for_target(db: DB, repo_path: str, target: str) -> Workspace:
    """``checkout_for`` for one argument that is a worktree path (absolute,
    starting with . or ~, or an existing directory; a new one is named for its
    folder) or a branch name, which may contain slashes (``fix/foo``)."""
    path = os.path.expanduser(target)
    if not (os.path.isabs(path) or target.startswith((".", "~")) or os.path.exists(path)):
        return checkout_for(db, repo_path, branch=target)
    branch = None if os.path.exists(path) else git.sanitize_branch(os.path.basename(path.rstrip(os.sep)))
    return checkout_for(db, repo_path, branch=branch, worktree=target)


def create_from_pr(
    db: DB,
    repo_path: str,
    number: int,
    *,
    run_setup: bool = True,
) -> Created:
    """A workspace on pull request ``number``'s head branch, based on the PR's
    base branch. The head branch is fetched from origin and checked out
    tracking it, under its own name (no ``branch_prefix``) so pushes update
    the PR."""
    info = gh_pr_view(repo_path, number)
    head, base = info.get("headRefName"), info.get("baseRefName")
    if not head or not base:
        raise WorkspaceError(f"gh pr view {number}: missing headRefName/baseRefName in {info!r}")
    repo_root = git.main_repo_root(repo_path)
    try:
        start = git.fetch_remote_branch(repo_root, head)
    except git.GitError as e:
        raise WorkspaceError(
            f"couldn't fetch PR #{number}'s branch {head!r} from origin "
            f"(PRs from forks aren't supported): {e}"
        ) from e
    return create(db, repo_path, head, base, start=start, run_setup=run_setup, apply_prefix=False)


def adopt_root(db: DB, repo_path: str, *, base_branch: str | None = None,
               private_name: str | None = None) -> Workspace:
    """Register an existing checkout (usually the main one) so agents can run
    there. Nothing is created on disk; removing it never deletes files."""
    top = git.toplevel(repo_path)
    existing = db.workspace_by_path(top)
    if existing:
        if private_name is not None:
            raise WorkspaceError(f"Checkout already registered at {top}")
        return refresh_branch(db, existing)
    repo_root = git.main_repo_root(repo_path)
    cfg = load_repo_config(repo_root)
    branch = git.current_branch(top) or "HEAD"
    is_main = paths.same(top, repo_root)
    name = private_name or (ROOT_NAME if is_main else _unique_name(db, repo_root, branch))
    base = base_branch or (git.get_base(repo_root, branch) if branch != "HEAD" else None)
    if base is None and not is_main:
        base = cfg.base_branch or git.default_branch(repo_root)
    slug = _db_slug(db, repo_root)
    ws = Workspace(
        id=f"{slug}/{name}",
        repo_root=repo_root,
        name=name,
        kind="main",
        branch=branch,
        base_branch=base,
        path=top,
        port_base=None,
        tmux_session=_session_name(repo_root, name, slug),
        created_at=time.time(),
    )
    db.add_workspace(ws)
    return ws


def refresh_branch(db: DB, ws: Workspace) -> Workspace:
    """A checkout's branch can change under us (e.g. ``git switch`` in root)."""
    live = git.current_branch(ws.path) or ws.branch
    if live != ws.branch:
        with db.tx() as c:
            c.execute("UPDATE workspaces SET branch=? WHERE id=?", (live, ws.id))
        ws.branch = live
    return ws


# -- removal ---------------------------------------------------------------


@dataclass
class Removed:
    branch_deleted: bool
    branch_note: str | None
    teardown: SetupResult | None
    trash_entry: str | None = None      # the trash entry its worktree went to (``brindle trash restore``)


# Records that couldn't be archived stay (see history.archive): the cull
# sweep tries again, as for any workspace whose folder is gone.
_UNARCHIVED = "its records were kept: they couldn't be archived (see the log)"


def _rescue_sidebar(db: DB, ws: Workspace) -> None:
    """A root's sidebar may be sitting in ``ws``'s session: move it back to
    the root's own session before that session is killed."""
    from brindle.sidebar_follow import rescue_sidebar

    rescue_sidebar(db, ws)


def remove(db: DB, ws: Workspace, *, force: bool = False, delete_branch: bool | None = None,
           keep_session: bool = False, stop=None, guard=None) -> Removed:
    """``delete_branch``: True deletes the branch (only if merged, unless
    ``force``), False keeps it, and None (the default) follows the repo's
    ``delete_merged_branches``: the branch goes once it is fully merged into
    its base, so finished branches don't pile up, and is kept otherwise.
    ``keep_session`` leaves the workspace's tmux session running: for a
    caller that itself runs in it (the pipeline's reviewer), which killing
    the session would take down mid-cleanup. ``stop``: agents of it to stop
    first, once the worktree is known to go: kept, it keeps them. None (the
    default, for a removal someone asked for): every live agent of a
    worktree's, read just before the check (none with ``keep_session``),
    whose own CLI and plumbing in the worktree then don't keep it. A sweep
    that chose the workspace from an earlier look passes ``()``: a worker
    back at work since then keeps it. Unless ``force``, whether anything is
    in the worktree (``disk.live_in``) is asked before teardown and again
    right before the worktree goes. ``guard``: called before anything is
    stopped or torn down, and again after teardown right before the session
    and the worktree go; a reason it returns keeps the worktree
    (``WorkspaceError``): for a sweep that forces past changes it saved, so
    the checks force skips are made at the last moments."""
    from brindle import agents, plan_ownership

    expected_agents = {a.id for a in db.list_agents(ws.id)}

    def stop_them():
        for a in stop or ():
            agents._stop(db, a)

    def guarded() -> None:
        if any(a.id not in expected_agents for a in db.list_agents(ws.id)):
            raise WorkspaceError(f"{ws.name} is kept: an agent joined its workspace")
        why_kept = guard() if guard is not None else None
        if why_kept:
            raise WorkspaceError(f"{ws.name}'s worktree {ws.path} is kept: {why_kept}")

    if ws.kind == "main":
        guarded()
    plan_ownership.keep_work(db, ws)    # a plan worker's branch, named past its workspace (never raises)

    # Before anything is torn down: the goal file may sit in the worktree, and
    # the branch may go. Deleting the rows (_forget) archives again.
    try:
        db.archive_goals(workspace_id=ws.id)
    except GoalArchiveError as e:
        raise WorkspaceError(f"{ws.name} is kept: {e}") from e
    if ws.kind == "main":
        from brindle import pipeline

        guarded()
        stop_them()
        if not keep_session:
            _rescue_sidebar(db, ws)
            guarded()
            tmux.kill_session(ws.tmux_session)
        guarded()
        if not history.archive(db, ws, db.list_agents(ws.id), "workspace removed"):
            return Removed(False, f"existing checkout left untouched; {_UNARCHIVED}", None)
        guarded()
        settle_landed(db, ws)
        guarded()
        pipeline.on_workspace_cleanup(db, ws)
        guarded()
        _delete_record(db, ws, expected_agents)
        return Removed(False, "existing checkout left untouched", None)

    sharing = db.workspaces_sharing(ws.repo_root, path=ws.path, exclude_id=ws.id)
    if sharing:
        live = [(o, live_workers(db, o)) for o in sharing]
        live = [(o, w) for o, w in live if w]
        if live and not force:
            o = live[0][0]
            raise WorkspaceError(
                f"{ws.name} shares its worktree {ws.path} with {o.id}, which has a live "
                "worker; removing it would delete that worker's checkout. Pass force to "
                "remove it anyway."
            )
        if not live:
            # Only stale rows share the folder: drop this row, keep the worktree.
            guarded()
            stop_them()
            if not keep_session:
                _rescue_sidebar(db, ws)
                guarded()
                tmux.kill_session(ws.tmux_session)
            settle_landed(db, ws)
            guarded()
            return _forget(db, ws, Removed(
                False, f"worktree kept (shared with {sharing[0].id})", None), expected_agents, guarded)

    if stop is None:   # its agents as they are now, right before the check and the stop
        stop = [] if keep_session else [a for a in db.list_agents(ws.id) if agents.is_alive(a)]
    exists = os.path.isdir(ws.path)
    if exists and not force:
        dirty = git.dirty_files(ws.path)
        if dirty:
            shown = ", ".join(dirty[:8]) + (" ..." if len(dirty) > 8 else "")
            raise WorkspaceError(
                f"{ws.name} has uncommitted changes ({shown}). "
                "Commit them, or pass --force to keep them in the trash."
            )

    def in_use() -> None:
        if not exists or force:
            return
        why: list = []
        if disk.live_in(db, ws.path, own=ws, keep_session=keep_session, stopping=[a.id for a in stop],
                        why=why, stops_work=True):
            cause = ("a process or a pane of another session is in it, someone is attached to its "
                     "session (or that can't be told)")
            if why:   # a process whose folder can't be read: it could be anywhere
                cause = (f"the folder of process {why[0].name} (pid {why[0].pid}) can't be read, so it "
                         "could be in it (add it to live_check_ignore if it never runs in your projects)")
            raise WorkspaceError(
                f"{ws.name}'s worktree {ws.path} is in use: {cause}. It is kept "
                "for a later sweep; pass --force to remove it anyway."
            )

    guarded()   # before anything is stopped or torn down
    in_use()    # the last check before teardown, its agents or its session go
    stop_them()

    cfg = config_for(db, ws)
    teardown = None
    if exists and cfg.teardown:
        teardown = run_commands(cfg.teardown, ws.path, workspace_env(ws, cfg))
        if not teardown.ok and not force:
            raise WorkspaceError(f"teardown failed; fix it or pass --force:\n{teardown.log}")

    services.down(ws, cfg)
    guarded()   # and both again after teardown, which can take long, right before the worktree goes
    in_use()
    if not keep_session:
        _rescue_sidebar(db, ws)
        guarded()
        in_use()
        tmux.kill_session(ws.tmux_session)
    entry = None
    if exists:
        recorded = db.get_workspace(ws.id)   # right before it goes: still the folder brindle recorded
        if recorded is None or not paths.same(recorded.path, ws.path):
            now = f"its record now says {recorded.path}" if recorded else "its record is gone"
            raise WorkspaceError(f"{ws.name}'s worktree {ws.path} is kept: {now}")
        try:
            entry = git.remove_worktree(ws.repo_root, ws.path, force=force)
        except git.GitError as e:
            raise WorkspaceError(f"could not remove worktree directory at {ws.path}: {e}") from e
        if os.path.exists(ws.path):
            raise WorkspaceError(f"could not remove worktree directory at {ws.path}")
    else:
        git.run(["worktree", "prune"], ws.repo_root, check=False)

    settle_landed(db, ws)   # as late as the branch is sure to be there: a merge can land during teardown
    deleted, note = False, None
    if delete_branch is None:
        tip = disk.tip(ws.repo_root, ws.branch)   # before judging it: only this commit goes
        if tip and cfg.delete_merged_branches and _landed(db, ws):
            try:
                disk.drop_branch(ws.repo_root, ws.branch, tip)   # restorable from refs/brindle-archive/
                return _forget(db, ws, Removed(True, f"merged branch {ws.branch} deleted", teardown, entry),
                               expected_agents)
            except git.GitError:
                pass  # checked out in another worktree, or it moved on since
        note = f"branch {ws.branch} kept"
    elif delete_branch:
        deleted, note = _drop_if_merged(ws, force)
    else:
        note = f"branch {ws.branch} kept"
    return _forget(db, ws, Removed(deleted, note, teardown, entry), expected_agents)


def settle_landed(db: DB, ws: Workspace) -> None:
    """Right before a worker of ``ws`` is deleted: record whether its reported
    work is in its base (merged by hand, so no merge is recorded) while the
    branch still shows it, if its task doesn't name it yet. Once it is
    deleted, the task would count as removed unmerged."""
    from brindle import learning, tasks

    launched = {r["agent_id"] for r in db.conn.execute("SELECT agent_id FROM task_launches")}
    for worker in db.list_agents(ws.id):
        if worker.id in launched and worker.result is not None:
            # A recorded merge needs no note: the delete reads it.
            recorded = tasks._worker_merged(db, ws.id, worker.created_at)
            db.record_launch_landing(
                worker.id, not recorded and not learning.produced_nothing(worker, ws) and _landed(db, ws))
    tasks.settle_ended_launches(db)


def _landed(db: DB, ws: Workspace) -> bool | None:
    """``_merged_into_base``, or None when git can't tell: the repo or either
    branch is gone, or git fails."""
    try:
        if _merged_into_base(ws, db):
            return True
        branches = [ws.branch, ws.base_branch] if ws.base_branch else []
        return False if all(disk.tip(ws.repo_root, b) for b in branches) else None
    except git.GitError:
        return None


def _drop_if_merged(ws, force: bool) -> tuple[bool, str | None]:
    """Delete ``ws.branch`` (archived, restorable) when it is merged into the base
    it was cut from, or ``force``. Judged against that base, not the checkout's
    HEAD (``git branch -d`` checks HEAD). The tip is judged and then deleted only
    while the branch still points at it: drop_branch refuses a moved branch.
    Returns (deleted, note)."""
    base = ws.base_branch or git.default_branch(ws.repo_root)
    sha = disk.tip(ws.repo_root, ws.branch)
    try:
        if sha and (force or git.is_ancestor(ws.repo_root, sha, base)):
            disk.drop_branch(ws.repo_root, ws.branch, sha)
            return True, None
        return False, f"kept branch {ws.branch}: not merged into {base} (use --force to delete anyway)"
    except git.GitError as e:
        return False, f"kept branch {ws.branch}: {e} (use --force to delete anyway)"


def _delete_record(db: DB, ws: Workspace, expected_agents: set[str]) -> None:
    if not db.delete_workspace(ws.id, expected_agents=expected_agents):
        raise WorkspaceError(f"{ws.name}'s workspace record is kept: an agent joined its workspace")


def _forget(db: DB, ws: Workspace, removed: Removed, expected_agents: set[str] | None = None,
            guard=None) -> Removed:
    from brindle import pipeline

    if expected_agents is None:
        expected_agents = {a.id for a in db.list_agents(ws.id)}
    git.run(["update-ref", "-d", f"refs/brindle/review-base/{ws.id}"], ws.repo_root, check=False)
    if not history.archive(db, ws, db.list_agents(ws.id), "workspace removed"):
        note = "; ".join(n for n in (removed.branch_note, _UNARCHIVED) if n)
        return replace(removed, branch_note=note)
    if guard is not None:
        guard()
    rewind.forget_workspace(db, ws)  # its workers' turn snapshots (before the agents go)
    pipeline.on_workspace_cleanup(db, ws)
    if guard is not None:
        guard()
    _delete_record(db, ws, expected_agents)
    return removed


def _merged_into_base(ws: Workspace, db: DB | None = None) -> bool:
    """Every change on ``ws.branch`` is already in its base branch: merged,
    squash-merged (``disk.merged``), or landed through a session PR
    session_review saw merge, unchanged since (``disk.merged_pr``)."""
    if not ws.base_branch or not git.branch_exists(ws.repo_root, ws.branch):
        return False
    return (disk.merged(ws.repo_root, ws.branch, ws.base_branch)
            or (db is not None and disk.merged_pr(db, ws)))


# -- review and integration ------------------------------------------------


def require_base(ws: Workspace) -> str:
    if not ws.base_branch:
        raise WorkspaceError(f"{ws.name} has no base branch to compare against")
    return ws.base_branch


@dataclass
class SyncResult:
    status: str  # "skipped", "up_to_date", "synced" or "conflict"
    new_sha: str | None = None
    conflicts: list[str] | None = None
    old_sha: str | None = None   # HEAD before a "synced" merge


def sync_with_base(ws: Workspace) -> SyncResult:
    """Merge the branch's local base into it before merge gates run, so a
    passing check reflects the code as it will actually be merged. Only acts
    when tracked files are clean; tracked changes are left for the gates
    to report as usual ("skipped"). Untracked scratch files are allowed;
    git itself refuses the merge if it would overwrite one. Compares
    against the local base branch (what merge_back targets), never origin."""
    if git.dirty_files(ws.path, tracked_only=True):
        return SyncResult("skipped")
    base = require_base(ws)
    behind, _ahead = git.ahead_behind(ws.path, base)
    if behind == 0:
        return SyncResult("up_to_date")
    before = git.out(["rev-parse", "HEAD"], ws.path)
    new_sha, conflicts = git.merge_local_base(ws.path, base)
    if conflicts:
        return SyncResult("conflict", conflicts=conflicts)
    if new_sha == before:
        return SyncResult("up_to_date")
    return SyncResult("synced", new_sha=new_sha, old_sha=before)


_PR_FOOTER_LINK = re.compile(r"Built with \[brindle\]\(https://(?:getbrindle\.io/|pawdelta\.com/brindle)\)")
_LOGO_TAG = re.compile(r'<img src="[^"]*brindle-mark\.png"[^>]*>')   # any size brindle ever wrote
_PR_FOOTER_LINE = re.compile(rf"(?:{_LOGO_TAG.pattern} )?{_PR_FOOTER_LINK.pattern}(?: · .*)?")   # nothing else on the line
_CLAUDE_PR_FOOTER = "🤖 Generated with [Claude Code](https://claude.com/claude-code)"


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def footer_summary(db: DB, ws: Workspace, sha: str) -> list[str]:
    """What brindle knows of ``ws``'s PR range, as footer parts: workers whose
    branch tips or merge commits are in that range, and reviews of those
    branches. Not CI: GitHub shows that. A part brindle has no record of is
    left out."""
    base = git.base_ref(ws.path, ws.base_branch) if ws.base_branch else ""
    merge_subjects = (git.out(["log", "--merges", "--format=%s", f"{base}..{sha}"], ws.path).splitlines()
                      if base else [])
    in_range = []
    for task in db.list_tasks(ws.repo_root):
        if not task.agent_id or not task.branch or task.state not in ("started", "merged"):
            continue
        tip = git.run(["rev-parse", "--verify", f"refs/heads/{task.branch}"], ws.path, check=False)
        branch_tip_in_range = False
        if tip.returncode == 0:
            tip = tip.stdout.strip()
            branch_tip_in_range = (git.ok(["merge-base", "--is-ancestor", tip, sha], ws.path)
                                   and (not base or not git.ok(["merge-base", "--is-ancestor", tip, base], ws.path)))
        # Brindle removes merged worker refs when configured to do so. Its
        # no-ff merge subject retains the worker branch name in that case.
        merged_branch_in_range = any(f"'{task.branch}'" in subject for subject in merge_subjects)
        if branch_tip_in_range or merged_branch_in_range:
            in_range.append(task)
    workers = {task.agent_id for task in in_range}
    # Include reviews attached to worker workspaces represented in this PR,
    # along with reviews of the session branch itself.
    branch_ids = {task.branch for task in in_range}
    review_ids = {ws.id} | {w.id for w in db.find_workspaces(ws.repo_root) if w.branch in branch_ids}
    reviews = sum(len(db.workspace_reviews(i)) for i in review_ids)
    parts = [_plural(len(workers), "worker")] if workers else []
    if reviews:
        parts.append(_plural(reviews, "review"))
    return parts


def with_footer(body: str, repo_root: str, ws: Workspace | None = None, sha: str | None = None) -> str:
    """``body`` ending with one brindle footer: logo, "Built with brindle" and,
    given ``ws``, what its DB records say. It takes the place of every closing
    attribution line, Claude Code's included, in any order; the same words above
    those are the person's. When the footer is off for the repo, the body is left alone."""
    if not load_repo_config(repo_root).pr_footer:
        return body
    lines = body.split("\n")
    end = len(lines)
    # Only the end is stripped: an indented line is a Markdown code block, so the person's own example.
    while end and (not (line := lines[end - 1].rstrip()) or line == _CLAUDE_PR_FOOTER or _PR_FOOTER_LINE.fullmatch(line)):
        end -= 1
    text = "\n".join(lines[:end]).rstrip()
    closing = [line.rstrip() for line in lines[end:] if line.strip()]
    ours = [line for line in closing if line != _CLAUDE_PR_FOOTER]
    if not ours and any(_LOGO_TAG.search(line) and _PR_FOOTER_LINK.search(line) for line in lines[:end]):
        # The person wrote below brindle's footer: leave it there, at today's logo size.
        text = "\n".join(_LOGO_TAG.sub(PR_LOGO, line) if _PR_FOOTER_LINK.search(line) else line for line in lines[:end])
        return text.rstrip() if closing else "\n".join([text, *lines[end:]])
    counted = next((line for line in reversed(ours) if " · " in line), None)
    if counted:
        footer = f"{PR_LOGO} {counted[counted.index('Built with'):]}"
    else:
        parts = []
        if ws is not None:
            try:
                parts = footer_summary(DB(), ws, sha or git.out(["rev-parse", ws.branch], ws.path))
            except Exception:
                parts = []  # unknown: say nothing rather than guess
        footer = " · ".join([f"{PR_LOGO} {PR_FOOTER}", *parts])
    if closing == [footer]:
        return body
    return f"{text}\n\n{footer}" if text else footer


def pull_request(ws: Workspace, title: str | None = None, draft: bool = False,
                 body: str | None = None, sha: str | None = None) -> str:
    """Push, then open a PR (github_prs: ``gh``, or brindle's own sign-in)
    when possible, else return the compare URL for the browser."""
    return open_pull_request(ws, title, draft, body, sha) or compare_url(ws)


def existing_pull_request(ws: Workspace, *, pushed_repo: str | None = None) -> str | None:
    """The URL of the PR ``gh`` finds open for ``ws``'s branch, or None."""
    if not github_prs.available(ws.path, pushed_repo):
        return None
    existing = github_prs.read(["gh", "pr", "view", ws.branch, "--json", "url", "-q", ".url"], cwd=ws.path,
                               pushed_repo=pushed_repo)
    return existing.stdout.strip() if existing.returncode == 0 and existing.stdout.strip() else None


PR_STATE_SECONDS = 3.0
PR_CHECKS_SECONDS = 15.0


def _merged_payload(url: str, cwd: str) -> dict | None:
    if not github_prs.available(cwd):
        return None
    try:
        out = github_prs.read(["gh", "pr", "view", url, "--json", "state,headRefOid,commits,headRefName,isCrossRepository"],
                         cwd=cwd, text=True, timeout=PR_STATE_SECONDS)
        payload = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, spawn.Busy, ValueError):
        return None
    return payload if isinstance(payload, dict) and payload.get("state") == "MERGED" else None


@dataclass(frozen=True)
class MergedPullRequest:
    head: str | None
    local_commits: tuple[str, ...] = ()
    same_repo_branch: str | None = None


def _local_pr_commits(cwd: str, head: str, commits: object) -> tuple[str, ...]:
    """Return the locally available PR commits, newest first."""
    if not isinstance(commits, list):
        return ()
    oids = []
    for commit in commits:
        oid = commit.get("oid") if isinstance(commit, dict) else None
        if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
            return ()
        oids.append(oid)
    # A truncated history could omit a later local push. Don't guess a boundary.
    if not oids or oids[-1] != head:
        return ()
    info = git.run(["cat-file", "--batch-check=%(objectname) %(objecttype)"], cwd,
                   input="\n".join(oids) + "\n")
    available = set(info.stdout.splitlines())
    return tuple(oid for oid in reversed(oids) if f"{oid} commit" in available)


def merged_pull_request(url: str, cwd: str) -> MergedPullRequest | None:
    """Read the PR's final head alongside its merge state, even after branch deletion."""
    payload = _merged_payload(url, cwd)
    if payload is None:
        return None
    head = payload.get("headRefOid")
    if isinstance(head, str) and head.strip():
        head = head.strip()
        try:
            branch = payload.get("headRefName") if payload.get("isCrossRepository") is False else None
            return MergedPullRequest(head, _local_pr_commits(cwd, head, payload.get("commits")), branch)
        except git.GitError:
            # Leave the PR open for the next poll if the local probe was interrupted.
            return None
    return MergedPullRequest(None)


def pull_request_checks(url: str, cwd: str) -> dict | None:
    """``gh``'s view of the PR at ``url``: state, mergeable and its check rollup
    (None when ``gh`` is missing or can't say)."""
    if not github_prs.available(cwd):
        return None
    try:
        out = github_prs.read(["gh", "pr", "view", url, "--json", "state,mergeable,statusCheckRollup,headRefOid"],
                         cwd=cwd, text=True, timeout=PR_CHECKS_SECONDS)
        payload = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, spawn.Busy, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def merge_pull_request(url: str, cwd: str, head: str) -> None:
    """Merge exactly the checked head, leaving branch cleanup to session sync."""
    try:
        result = github_prs.action(["gh", "pr", "merge", url, "--squash", "--match-head-commit", head],
                                   cwd=cwd, timeout=GH_SECONDS, no_terminal=True)
    except (OSError, subprocess.SubprocessError, spawn.Busy) as exc:
        raise WorkspaceError("The automatic PR merge could not complete. Check the PR on GitHub.") from exc
    if result.returncode:
        if result.stderr == github_prs.MERGE_UNAVAILABLE:
            raise WorkspaceError(github_prs.MERGE_UNAVAILABLE)
        # Forge output can contain credential details; keep it out of the Inbox.
        raise WorkspaceError("GitHub refused the automatic PR merge. Check the PR's merge requirements.")


_pr_patches: dict[tuple[str, str], str | None] = {}
_pr_no_matches: dict[tuple[str, str], tuple] = {}


def _pr_patch(base: str, head: str, cwd: str) -> str | None:
    # Only successful reads are reusable: missing local objects may arrive later.
    try:
        return _pr_patches[base, head]
    except KeyError:
        pass
    patch = _read_pr_patch(base, head, cwd)
    _pr_patches[base, head] = patch
    while len(_pr_patches) > 256:
        _pr_patches.pop(next(iter(_pr_patches), None), None)
    return patch


def _read_pr_patch(base: str, head: str, cwd: str) -> str | None:
    diff = git.run(["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                    "--full-index", "--binary", f"{base}...{head}"], cwd).stdout
    if not diff:
        return None
    # Keep coordinates and function context: identical edits to repeated
    # blocks are different work. When the PR base advanced, require its edits
    # to preserve line locations and stay outside our full context ranges.
    ancestor = git.out(["merge-base", base, head], cwd)
    base_files = {}
    if ancestor != base:
        delta = git.run(["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                         "--unified=0", f"{ancestor}..{base}"], cwd).stdout
        base_files = {p.split("\n", 1)[0]: p for p in re.split(r"(?=^diff --git )", delta, flags=re.MULTILINE) if p}

    def ranges(patch):
        return [(int(start), int(count) if count else 1, int(new_count) if new_count else 1)
                for start, count, new_count in re.findall(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", patch, re.MULTILINE)]

    files = re.split(r"(?=^diff --git )", diff, flags=re.MULTILINE)
    for i, patch in enumerate(files):
        changed_base = base_files.get(patch.split("\n", 1)[0])
        if changed_base:
            ours, theirs = ranges(patch), ranges(changed_base)
            if not ours or not theirs:
                raise ValueError("PR base changes have no safe line mapping")
            for start, count, new_count in theirs:
                if count != new_count or any(start < pos + size and pos < start + count for pos, size, _ in ours):
                    raise ValueError("PR base changes may shift or overlap the session patch")
        # Only text blob IDs are presentation differences. Retain whitespace,
        # modes, binary data and every hunk's location and function context.
        if "\nGIT binary patch\n" not in patch and "\nBinary files " not in patch:
            patch = re.sub(r"^index [^\n]+\n", "", patch, flags=re.MULTILINE)
        files[i] = patch
    return "".join(files)


def ensure_pr_footer(pr: dict, sha: str, cwd: str) -> None:
    """Give an open PR holding a brindle workspace's commit ``sha`` (``cwd``
    is that workspace) brindle's footer once, for PRs opened without
    ``brindle pr``. Checked or added once per PR (recorded), so a person's
    later edit is never undone. Respects ``pr_footer: false``."""
    url = pr.get("url")
    if not url or not github_prs.available(cwd):
        return
    db = DB()
    ws = db.workspace_by_path(cwd)
    if ws is None or not load_repo_config(ws.repo_root).pr_footer:
        return
    if db.conn.execute("SELECT 1 FROM pr_footer_done WHERE url=?", (url,)).fetchone():
        return
    out = github_prs.read(["gh", "pr", "view", url, "--json", "state,body"], cwd=cwd, text=True,
                          timeout=PR_STATE_SECONDS)
    info = json.loads(out.stdout) if out.returncode == 0 else None
    if not isinstance(info, dict) or info.get("state") != "OPEN" or not isinstance(info.get("body"), str):
        return
    body = info["body"]
    wanted = with_footer(body, ws.repo_root, ws, sha)
    if wanted != body:
        edit = github_prs.action(["gh", "pr", "edit", url, "--body", wanted], cwd=cwd)
        if edit.returncode != 0:
            return
    with db.conn:
        db.conn.execute("INSERT OR IGNORE INTO pr_footer_done (url) VALUES (?)", (url,))


def open_pull_request_for_commit(sha: str, cwd: str) -> dict | None:
    """The open PR (``{number, title, url, headRefName}``) that contains commit
    ``sha``, whatever its head branch, or a unique PR carrying the same complete
    changes under new commit identities. ``{}`` when none matches; None when
    ``gh`` is missing or couldn't say (nothing is known). A match without
    brindle's footer gets it (``ensure_pr_footer``)."""
    found = _open_pull_request_for_commit(sha, cwd)
    if found:
        try:
            ensure_pr_footer(found, sha, cwd)
        except Exception:  # noqa: BLE001 - the footer is a courtesy: never lose the PR lookup
            log.exception("brindle: couldn't add the footer to PR %s", found.get("url"))
    return found


def _search_open_pull_requests(sha: str, cwd: str, *, limit: int | None = None) -> list[object] | None:
    if not github_prs.available(cwd):
        return None
    args = ["gh", "pr", "list", "--state", "open", "--search", sha, "--json", "number,title,url,headRefName,headRefOid"]
    if limit is not None:
        args += ["--limit", str(limit)]
    try:
        out = github_prs.read(args, cwd=cwd, text=True, timeout=PR_CHECKS_SECONDS, exact_head=limit is not None)
        found = json.loads(out.stdout) if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, spawn.Busy, ValueError):
        return None
    return found if isinstance(found, list) else None


def open_pull_requests_at_head(sha: str, cwd: str) -> list[dict] | None:
    """Read the exact-head candidates from GitHub's commit search."""
    limit = 30
    while (found := _search_open_pull_requests(sha, cwd, limit=limit)) is not None:
        if len(found) < limit:
            return [pr for pr in found if isinstance(pr, dict) and pr.get("headRefOid") == sha and pr.get("url")]
        limit *= 2
    return None


def _open_pull_request_for_commit(sha: str, cwd: str) -> dict | None:
    found = _search_open_pull_requests(sha, cwd)
    if found is None:
        return None
    if found:
        return found[0] if isinstance(found[0], dict) else {}
    # A supervisor may copy the session's changes onto a fresh branch from
    # main. Its commits have new identities, so GitHub's SHA search misses it.
    # Bind only a unique PR with the same complete diff against its base. All
    # objects must already be local; discovery never fetches someone else's PR.
    try:
        limit = 30
        while True:
            out = github_prs.read(["gh", "pr", "list", "--state", "open", "--limit", str(limit), "--json",
                                   "number,title,url,headRefName,headRefOid,baseRefOid"],
                                  cwd=cwd, text=True, timeout=PR_CHECKS_SECONDS)
            candidates = json.loads(out.stdout) if out.returncode == 0 else None
            if not isinstance(candidates, list):
                return None
            if len(candidates) < limit:
                break
            # gh paginates internally up to --limit. A full result could be
            # truncated, so ask for more before deciding a match is unique.
            limit *= 2
        # Preserve duplicate candidates as well as order independence: duplicates
        # can prevent a match from being unique. Scope negative answers to cwd.
        candidate_key = tuple(sorted(
            ((pr.get("number"), pr.get("headRefOid"), pr.get("baseRefOid"))
             for pr in candidates if isinstance(pr, dict)), key=repr))
        lookup_key = (cwd, sha)
        if _pr_no_matches.get(lookup_key) == candidate_key:
            return {}
        matches = []
        identities: dict[tuple[str, str], str | None] = {}
        for pr in candidates:
            if not isinstance(pr, dict) or not pr.get("headRefOid") or not pr.get("baseRefOid"):
                continue
            base, head = pr["baseRefOid"], pr["headRefOid"]
            try:
                for commit in (sha, head):
                    if (base, commit) not in identities:
                        identities[base, commit] = _pr_patch(base, commit, cwd)
                identity = identities[base, sha]
                if identity and identity == identities[base, head]:
                    matches.append(pr)
            except git.GitError:
                return None  # An unreadable candidate prevents proving uniqueness.
        if len(matches) == 1:
            return matches[0]
        _pr_no_matches[lookup_key] = candidate_key
        while len(_pr_no_matches) > 256:
            _pr_no_matches.pop(next(iter(_pr_no_matches), None), None)
        return {}
    except (OSError, subprocess.SubprocessError, spawn.Busy, ValueError):
        return None


def pull_request_merge_commit(url: str, cwd: str) -> str | None:
    """The commit a merged PR landed as on its base (``gh``'s mergeCommit), or None."""
    if not github_prs.available(cwd):
        return None
    try:
        out = github_prs.read(["gh", "pr", "view", url, "--json", "mergeCommit", "-q", ".mergeCommit.oid"],
                         cwd=cwd, text=True, timeout=PR_STATE_SECONDS)
    except (OSError, subprocess.SubprocessError, spawn.Busy):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def compare_url(ws: Workspace) -> str:
    """The browser page for opening ``ws``'s PR by hand."""
    web = git.remote_web_url(ws.repo_root)
    if not web:
        raise WorkspaceError("pushed, but couldn't work out a web URL for origin")
    return f"{web}/compare/{require_base(ws)}...{ws.branch}?expand=1"


def _default_pr_body(ws: Workspace, target: str, head: str) -> str:
    from brindle import session_sync

    covered = [covers for _squash, covers in session_sync.verified_squashes(DB(), ws, target, head)]
    commits = git.unlanded_pr_commits(ws.path, target, head, covered)
    subjects = "\n".join(f"- {subject}" for _sha, subject in commits)
    if len(commits) == 1:
        detail = git.out(["log", "-1", "--format=%b", commits[0][0]], ws.path)
        if detail:
            return f"{subjects}\n\n{detail}"
    return subjects


def open_pull_request(ws: Workspace, title: str | None = None, draft: bool = False,
                      body: str | None = None, sha: str | None = None) -> str | None:
    """Push (``sha``: exactly that commit), then open a PR with ``gh``: its
    URL (or the one already open for the branch), or None when ``gh`` isn't
    there or can't open one. Refuse to push a head with no changes to land."""
    base = require_base(ws)
    target = git.out(["rev-parse", "--verify", git.pr_base_ref(ws.path, base)], ws.path)
    head = sha or git.out(["rev-parse", "--verify", f"refs/heads/{ws.branch}"], ws.path)
    if not git.has_pr_changes(ws.path, target, head):
        raise WorkspaceError(f"{ws.branch} has no changes to open a PR against {base}")
    serves = github_prs.serves(ws.path, push=True)
    args = []
    if serves or shutil.which("gh"):
        args = ["gh", "pr", "create", "--base", base, "--head", ws.branch]
        if body is None:
            body = _default_pr_body(ws, target, head)
        if not title:
            args.append("--fill")
        args += (["--title", title] if title else []) + ["--body", with_footer(body, ws.repo_root, ws, head)]
        if draft:
            args.append("--draft")
    pushed_repo = ""
    if serves:
        destination = git.push(ws.path, ws.branch, head, report_destination=True)
        remote = github_checks.repo_gh_env(ws.path, destination) if destination else None
        if remote and "." not in remote["GH_HOST"] and not destination.startswith(("http://", "https://")):
            raise WorkspaceError("Pushed, but brindle can't open a PR through an SSH host alias. Use the forge hostname.")
        if not remote or not github_prs.available(ws.path, remote["GH_REPO"]):
            return None
        # A fork: the PR usually belongs in ``upstream``, and one opened in the fork could be
        # merged there on its own. Leave the person to choose, on the compare page.
        pushed = (github_prs.github_slug(destination) or "").lower()
        for remote_name in ("origin", "upstream"):      # fetched from, or forked from, somewhere else
            at = git.run(["remote", "get-url", remote_name], ws.path, check=False)
            if at.returncode == 0 and (github_prs.github_slug(at.stdout.strip()) or "").lower() != pushed:
                return None
        if not pushed or github_prs.may_be_fork(pushed):
            return None
        pushed_repo = remote["GH_REPO"]
    else:
        git.push(ws.path, ws.branch, head)
        if not args:
            return None
    proc = github_prs.action(args, cwd=ws.path, pushed_repo=pushed_repo)
    if proc.returncode == 0:
        return proc.stdout.strip()
    return existing_pull_request(ws, pushed_repo=pushed_repo)


def keeps_merged_branches(repo_root: str) -> bool:
    """Once per repo: True if GitHub keeps a PR's branch after it merges (so
    pushed branches pile up). False when unknown, already asked, or fine."""
    if not github_prs.available(repo_root) or git.ok(["config", "--get", "brindle.deleteOnMergeTip"], repo_root):
        return False
    try:
        proc = github_prs.read(["gh", "repo", "view", "--json", "deleteBranchOnMerge", "-q", ".deleteBranchOnMerge"],
                               cwd=repo_root, timeout=GH_REPO_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    git.run(["config", "brindle.deleteOnMergeTip", "shown"], repo_root, check=False)
    return proc.stdout.strip() == "false"


def delete_branches_on_merge(repo_root: str) -> bool:
    """Turn on GitHub's automatic deletion of merged PR branches (needs admin)."""
    try:
        proc = github_prs.action(["gh", "repo", "edit", "--delete-branch-on-merge"], cwd=repo_root,
                                 timeout=GH_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def merge_back(db: DB, ws: Workspace, squash: bool = False, *, commit: str | None = None) -> str:
    """Merge the workspace branch into its base, in whichever checkout has the
    base branch checked out (usually the main one)."""
    base = require_base(ws)
    target = git.worktree_for_branch(ws.repo_root, base)
    if not target:
        raise WorkspaceError(
            f"{base!r} isn't checked out anywhere; check it out in {ws.repo_root} first"
        )
    # Tracked changes only, as in the gates: untracked files (check output,
    # the reviewer's scratch) don't travel with the branch, and the gates
    # already approved this tree.
    if git.dirty_files(ws.path, tracked_only=True):
        raise WorkspaceError(f"{ws.name} has uncommitted changes; commit them first")
    git.merge_into(ws.repo_root, target, commit or ws.branch, squash, branch_label=ws.branch if commit else None)
    from brindle import plan_ownership

    try:
        landed = git.head(target)
    except git.GitError:
        landed = None
    if landed:      # where a plan worker's merge landed, kept past its workspace (never raises)
        plan_ownership.keep_work(db, ws, landed)
    return target
