"""Scratch sessions: brindle outside a git repository.

Running `brindle` somewhere that isn't a git repo (your home directory, a
downloads folder) starts a scratch session: a fresh git repo under
``~/.brindle/scratch/`` that tracks the work the same way a real repo would.
Nothing is created where you ran brindle. Later, ``transfer`` replays the
scratch session's commits onto a new branch of a real repository.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from brindle import git, workspaces
from brindle.config import brindle_home
from brindle.db import DB, Workspace

ORIGIN_FILE = "brindle-origin"            # inside .git: the folder brindle was run from
TRANSFERRED_FILE = "brindle-transferred"  # inside .git: where the work was moved to
BRANCH = "main"


class ScratchError(RuntimeError):
    pass


def scratch_dir() -> Path:
    return brindle_home() / "scratch"


def is_scratch(path: str | Path) -> bool:
    try:
        Path(path).resolve().relative_to(scratch_dir().resolve())
        return True
    except ValueError:
        return False


def _git_dir(root: str | Path) -> Path:
    return Path(root) / ".git"


def origin_of(root: str | Path) -> str | None:
    f = _git_dir(root) / ORIGIN_FILE
    return f.read_text().strip() if f.is_file() else None


def transferred_to(root: str | Path) -> str | None:
    f = _git_dir(root) / TRANSFERRED_FILE
    return f.read_text().strip() if f.is_file() else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "session"


def _ensure_identity(root: str | Path) -> None:
    missing = {field for _, field in git.missing_identity(root)}
    for field, value in (("name", git.FALLBACK_NAME), ("email", git.FALLBACK_EMAIL)):
        if field in missing:
            git.run(["config", "--local", "--replace-all", f"user.{field}", value], root)


def create(db: DB, origin: str) -> Workspace:
    """A new scratch repo, with one empty commit so workers can branch from it."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = scratch_dir() / f"{_slug(Path(origin).name)}-{stamp}"
    root, n = base, 2
    while root.exists():  # two sessions started within the same second
        root, n = base.with_name(f"{base.name}-{n}"), n + 1
    root.mkdir(parents=True)
    git.run(["init", "-q", "-b", BRANCH], root)
    _ensure_identity(root)
    git.run(["commit", "-q", "--allow-empty", "-m", "Start brindle scratch session"], root)
    (_git_dir(root) / ORIGIN_FILE).write_text(str(Path(origin).resolve()) + "\n")
    return workspaces.adopt_root(db, str(root))


def sessions(db: DB) -> list[Workspace]:
    """Scratch sessions brindle knows about, newest first."""
    out = [w for w in db.find_workspaces() if w.kind == "main" and is_scratch(w.path)
           and os.path.isdir(w.path)]
    return sorted(out, key=lambda w: w.created_at, reverse=True)


def for_origin(db: DB, origin: str) -> Workspace | None:
    """The newest untransferred scratch session started from ``origin``."""
    origin = str(Path(origin).resolve())
    for ws in sessions(db):
        if origin_of(ws.path) == origin and not transferred_to(ws.path):
            _ensure_identity(ws.repo_root)
            return ws
    return None


def commit_count(ws: Workspace) -> int:
    """Commits made in the session, not counting the empty starting commit."""
    out = git.out(["rev-list", "--count", BRANCH], ws.path)
    return max(0, int(out) - 1)


def pending(db: DB) -> list[Workspace]:
    """Sessions with work that hasn't been moved into a real repo yet."""
    return [ws for ws in sessions(db)
            if not transferred_to(ws.path)
            and (commit_count(ws) > 0 or git.dirty_files(ws.path))]


@dataclass
class Transferred:
    workspace: Workspace
    commits: int
    snapshot: bool      # uncommitted work was committed first


def pause_live(db: DB, scratch: Workspace, keep: str | None = None) -> list[str]:
    """Pause the live chats in a scratch session whose work has moved on, so it
    and the repo's own session never run side by side. ``keep``: an agent to
    leave running (the chat that asked for the transfer, whose reply would
    otherwise never arrive); ``pause_transferred_to`` gets it later."""
    from brindle import agents

    owners = agents.pane_owners(db)
    paused = []
    for a in db.list_agents(scratch.id):
        if (a.id != keep and a.mode == "interactive" and a.status not in ("paused", "done")
                and agents.is_alive(a) and agents.owns_pane(db, a, owners)):
            agents.pause(db, a.id, stop_local_models=False)
            paused.append(a.id)
    return paused


def pause_transferred_to(db: DB, repo_root: str) -> list[str]:
    """Pause live chats in scratch sessions already transferred into
    ``repo_root``: a session starting there replaces them."""
    repo_root = str(Path(repo_root).resolve())
    paused = []
    for ws in sessions(db):
        moved = transferred_to(ws.path)
        if moved and str(Path(moved.split(" ", 1)[0]).resolve()) == repo_root:
            paused += pause_live(db, ws)
    return paused


def transfer(db: DB, scratch: Workspace, target: str, branch: str | None = None,
             keep_running: str | None = None) -> Transferred:
    """Replay the scratch session's commits onto a new branch of ``target``,
    as a normal brindle workspace (worktree + branch cut from the repo's base).
    The scratch repo is left in place, marked as transferred, and its live
    chats are paused (all but ``keep_running``)."""
    if not is_scratch(scratch.path):
        raise ScratchError(f"{scratch.id} is not a scratch session")
    try:
        target_root = git.main_repo_root(os.path.expanduser(target))
    except git.GitError:
        raise ScratchError(
            f"{target} isn't inside a git repository. To make it one, run "
            f"`git init` there first (brindle won't do that for you)."
        ) from None
    if is_scratch(target_root):
        raise ScratchError("the target is itself a scratch session; pick a real repository")

    snapshot = False
    if git.dirty_files(scratch.path):
        git.commit_all(scratch.path, "Work in progress from brindle scratch session")
        snapshot = True
    commits = commit_count(scratch)
    if commits == 0:
        raise ScratchError("this scratch session has no work to transfer yet")

    name = branch or f"brindle/from-{Path(scratch.path).name}"
    created = workspaces.create(db, target_root, name, run_setup=True)
    ws = created.workspace
    root_commit = git.out(["rev-list", "--max-parents=0", BRANCH], scratch.path).splitlines()[-1]
    git.run(["fetch", "-q", "--no-tags", str(scratch.path), BRANCH], ws.path)
    tip = git.out(["rev-parse", "FETCH_HEAD"], ws.path)
    proc = git.run([*git.identity_args(ws.path), "cherry-pick", "--allow-empty",
                    f"{root_commit}..{tip}"], ws.path, check=False)
    if proc.returncode != 0:
        conflicts = git.out(["diff", "--name-only", "--diff-filter=U"], ws.path).splitlines()
        raise ScratchError(
            f"the scratch work conflicts with {target_root} in: {', '.join(conflicts) or '?'}. "
            f"Resolve it in {ws.path} and run `git cherry-pick --continue` "
            f"(or `git cherry-pick --abort`)."
        )
    (_git_dir(scratch.path) / TRANSFERRED_FILE).write_text(f"{target_root} {ws.branch}\n")
    pause_live(db, scratch, keep=keep_running)
    return Transferred(ws, commits, snapshot)
