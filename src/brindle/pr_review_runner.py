"""Review one pinned PR range with the repository's configured reviewer.

:func:`run` is what :func:`brindle.pr_review.run_reviewer` does. It launches
nothing of its own: it goes through brindle's shared review path, so any
reviewer the repository is configured with runs (Claude Code, Codex, agy,
OpenCode, a native local model), with the selection, policy, air-gap and
health checks, read-only reviewer role and launch that every review gets.

* A temporary workspace of its own is made for the review: a worktree of a
  new branch at the pinned head, whose base is the pinned base commit. It is
  in no pipeline (no worker, so a verdict merges nothing), has no setup,
  services or copied files, and no git hook runs while it is made. The agent
  CLIs' project files (PROJECT_CONFIG) are left out of the checkout, so the
  PR can't give the reviewer settings, hooks, MCP servers or skills; they
  stay readable through git and in the diff.
* ``agents.request_review`` starts the reviewer there with the packaged
  ``pr_review.md`` and the exact range as its focus, pinned to the head
  (``expected_sha``). The verdict is the one ``submit_review`` stored for
  that reviewer at that head.
* Once it has settled (a verdict, or the reviewer gone or out of time), the
  review's own reviewer, session, worktree, branch and records are removed,
  and nothing else.

Anything short of a stored verdict for the pinned head (no reviewer could
start, it stopped without a verdict or ran out of time, the checkout moved)
raises :class:`Incomplete`, a ``RuntimeError`` whose message starts with
:data:`INCOMPLETE` and has any secret masked: the run fails closed.
"""
from __future__ import annotations

import logging
import shutil
import time
import uuid
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import git, private_file

if TYPE_CHECKING:
    from brindle.db import DB, Workspace
    from brindle.pr_review import Target, Verdict

log = logging.getLogger(__name__)

INCOMPLETE = "Review incomplete"
MAX_REASON = 600
WAIT_SECONDS = 3600.0     # how long a reviewer has to give its verdict
SHA_LENGTHS = (40, 64)
# The project files through which an agent CLI would take settings, hooks,
# MCP servers, skills or agents from the checkout it runs in.
PROJECT_CONFIG = (".claude", ".codex", ".gemini", ".opencode", ".agents", ".mcp.json",
                  "opencode.json", "opencode.jsonc")


class Incomplete(RuntimeError):
    """The review can't count. Raised inside with the bare reason; :func:`run`
    raises it again with :data:`INCOMPLETE`, the range, and secrets masked."""


def rubric() -> str:
    """The packaged whole-PR review instructions."""
    return resources.files("brindle").joinpath("pr_review.md").read_text(encoding="utf-8")


def run(target: "Target", db: "DB | None" = None) -> "Verdict":
    """Review ``target``'s merge-base-to-head diff with the configured reviewer.
    Raises :class:`Incomplete` when there is no verdict for the pinned head."""
    from brindle.db import DB
    from brindle.redact import mask

    span = f"{str(target.base_sha)[:12]}..{str(target.head_sha)[:12]}"
    try:
        return _review(target, db or DB(), span)
    except Incomplete as e:
        reason = mask(str(e))
        if len(reason) > MAX_REASON:
            reason = reason[:MAX_REASON] + "..."
        raise Incomplete(f"{INCOMPLETE} for {span}: {reason}") from None


def focus(target: "Target", merge_base: str) -> str:
    """What the reviewer is asked, besides request_review's own brief."""
    return f"""{rubric().rstrip()}

## The pinned change

Review exactly these revisions:

- Base commit: {target.base_sha}
- Head commit: {target.head_sha}
- Merge base: {merge_base}

Your checkout is the head commit. Review the whole diff
`git diff {target.base_sha}...{target.head_sha}`, across all its commits.
Give your verdict with submit_review: approve only a complete review with no
findings, and put the findings, or the reason the review is incomplete, in
its summary."""


def _review(target: "Target", db: "DB", span: str) -> "Verdict":
    from brindle import agents
    from brindle.pr_review import Verdict

    _check_commits(target)
    try:
        merge_base = git.out(["merge-base", target.base_sha, target.head_sha], target.repo_root)
    except git.GitError as e:
        raise Incomplete(f"no merge base between the pinned commits: {e}") from e
    if merge_base == target.head_sha:
        raise Incomplete("the head adds nothing to the base, so there is no change to review")
    scratch = private_file.make_temp_dir(prefix="brindle-pr-review-")
    ws = None
    try:
        ws = _workspace(db, target, scratch)
        try:
            reviewer = agents.request_review(db, None, ws, focus=focus(target, merge_base),
                                             expected_sha=target.head_sha)
        except agents.AgentError as e:
            raise Incomplete(f"no reviewer started: {e}") from e
        if reviewer is None:
            raise Incomplete("no reviewer started: another dispatcher holds this review")
        try:
            agents.wait_for_result(db, reviewer.id, WAIT_SECONDS)
        except agents.AgentError as e:
            raise Incomplete(f"the reviewer gave no verdict: {e}") from e
        review = next((r for r in reversed(db.workspace_reviews(ws.id))
                       if r.reviewer_id == reviewer.id and r.sha == target.head_sha), None)
        if review is None:
            raise Incomplete("the reviewer reported without a verdict for the pinned head")
        _check_untouched(ws.path, target.head_sha)
        word = "Approved" if review.approved else "Changes requested"
        summary = (review.summary or "").strip()
        return Verdict(bool(review.approved), f"{word} for {span}." + (f"\n\n{summary}" if summary else ""))
    finally:
        _cleanup(db, ws, target.repo_root, scratch, target.head_sha)


def _check_commits(target: "Target") -> None:
    for which, sha in (("base", target.base_sha), ("head", target.head_sha)):
        if not isinstance(sha, str) or len(sha) not in SHA_LENGTHS or sha.strip("0123456789abcdef"):
            raise Incomplete(f"the {which} revision {sha!r} isn't a full commit ID")
        if not git.ok(["cat-file", "-e", f"{sha}^{{commit}}"], target.repo_root):
            raise Incomplete(f"the {which} commit {sha} isn't in {target.repo_root}")


def _workspace(db: "DB", target: "Target", scratch: str) -> "Workspace":
    """The review's own workspace (see the module docstring), registered."""
    from brindle import workspaces
    from brindle.db import Workspace

    root = git.main_repo_root(target.repo_root)
    branch = f"brindle/pr-review-{target.head_sha[:12]}-{uuid.uuid4().hex[:6]}"
    tree = str(Path(scratch) / "tree")
    hooks = Path(scratch) / "no-hooks"
    hooks.mkdir()
    try:
        # No hook: a hooksPath inside the repo would run the PR's own script.
        git.run(["-c", f"core.hooksPath={hooks}", "worktree", "add", "-q", "-b", branch, tree,
                 target.head_sha], root)
        found = git.run(["ls-files", "-z", "--", *PROJECT_CONFIG], tree).stdout.split("\0")
        paths = [p for p in found if p]
        if paths:
            # Tracked but absent from disk, without the checkout counting as changed.
            git.run(["update-index", "--skip-worktree", "--", *paths], tree)
    except git.GitError as e:
        raise Incomplete(f"couldn't check out the head commit for review: {e}") from e
    for name in PROJECT_CONFIG:
        path = Path(tree) / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
    slug = workspaces._db_slug(db, root)
    name = workspaces._unique_name(db, root, branch)
    ws = Workspace(f"{slug}/{name}", root, name, "worktree", branch, target.base_sha, tree, None,
                   workspaces._session_name(root, name, slug), time.time())
    db.add_workspace(ws)
    return ws


def _check_untouched(tree: str, head: str) -> None:
    """The review checkout is still the head commit, unchanged."""
    try:
        now = git.out(["rev-parse", "HEAD"], tree)
        dirty = git.out(["status", "--porcelain", "--untracked-files=all"], tree)
    except git.GitError as e:
        raise Incomplete(f"couldn't confirm the review checkout afterwards: {e}") from e
    if now != head:
        raise Incomplete(f"the review checkout moved to {now} during the review")
    if dirty:
        raise Incomplete("the review checkout was changed during the review")


def _cleanup(db: "DB", ws: "Workspace | None", repo: str, scratch: str, head: str) -> None:
    """Remove what this review made, and nothing else: its agents (re-read
    now: one may have stopped or been replaced since), its tmux session, its
    worktree (no prune, which would also drop other worktrees whose folders
    are missing for now), its branch while it still points at the head, and
    its workspace's records. Each step is tried whatever the others did."""
    from brindle import agents, tmux, workspaces

    if ws is not None:
        _attempt("stop the reviewer", lambda: [agents._stop(db, a) for a in db.list_agents(ws.id)
                                               if agents.is_alive(a)])
        _attempt("end its session", lambda: tmux.kill_session(ws.tmux_session))
    tree = str(Path(scratch) / "tree")
    admin = _admin_dir(tree)
    if Path(tree).exists():
        git.run(["worktree", "remove", "--force", tree], repo, check=False)
    if admin is not None and admin.is_dir():
        # git couldn't remove it: its record under .git/worktrees is this review's alone.
        shutil.rmtree(admin, ignore_errors=True)
    if ws is not None:
        # Deleted only while it still points at the head: a branch someone moved is theirs.
        git.run(["update-ref", "-d", f"refs/heads/{ws.branch}", head], repo, check=False)
        _attempt("forget the workspace",
                 lambda: workspaces._forget(db, ws, workspaces.Removed(False, None, None)))
    shutil.rmtree(scratch, ignore_errors=True)


def _attempt(what: str, step) -> None:
    try:
        step()
    except Exception:  # noqa: BLE001 -- cleanup goes on; what's left is logged
        log.warning("brindle: the PR review couldn't %s", what, exc_info=True)


def _admin_dir(tree: str) -> Path | None:
    """The record git keeps for the worktree at ``tree`` (``.git/worktrees/<name>``),
    from the ``gitdir:`` line of its ``.git`` file."""
    try:
        line = (Path(tree) / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    admin = Path(line.removeprefix("gitdir:").strip())
    if not admin.is_absolute():     # worktree.useRelativePaths
        admin = (Path(tree) / admin).resolve()
    return admin if admin.parent.name == "worktrees" else None
