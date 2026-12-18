"""Review one pinned PR range with the repository's configured reviewer.

:func:`run` is what :func:`brindle.pr_review.run_reviewer` does. It launches
nothing of its own: it goes through brindle's shared review path, so any
reviewer the repository is configured with runs (Claude Code, Codex, agy,
OpenCode, a native local model), with the selection, policy, air-gap and
health checks, read-only reviewer role and launch that every review gets.

* A temporary workspace of its own is made for the review: a detached
  worktree at the pinned head, registered as an existing checkout
  (``workspaces.adopt_root``) whose base is the pinned base commit. It is in
  no pipeline (no worker, so a verdict merges nothing), has no setup,
  services or copied files, and no git hook runs while it is made. The agent
  CLIs' project files (PROJECT_CONFIG), and the git hooks folder when the
  repo's core.hooksPath points into the checkout, are left out of it, so the
  PR can't give the reviewer settings, hooks, MCP servers or skills, or run
  its own hook on a later git command there; they stay readable through git
  and in the diff.
* ``agents.request_review`` starts the reviewer there with the packaged
  ``pr_review.md`` and the exact range as its focus, pinned to the head
  (``expected_sha``). The verdict is the one ``submit_review`` stored for
  that reviewer at that head.
* Once it has settled (a verdict, or the reviewer gone or out of time), the
  review's own reviewer, session, records and worktree are removed, and
  nothing else.

Anything short of a stored verdict for the pinned head (no reviewer could
start, it stopped without a verdict or ran out of time, the checkout moved)
raises :class:`Incomplete`, a ``RuntimeError`` whose message starts with
:data:`INCOMPLETE` and has any secret masked: the run fails closed.
"""
from __future__ import annotations

import logging
import os
import shutil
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

    from brindle import agents, tmux, workspaces

    span = f"{str(target.base_sha)[:12]}..{str(target.head_sha)[:12]}"
    try:
        return _review(target, db or DB(), span)
    except (Incomplete, OSError, git.GitError, tmux.TmuxError, agents.AgentError,
            workspaces.WorkspaceError) as e:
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
    _check_commits(target)
    try:
        merge_base = git.out(["merge-base", target.base_sha, target.head_sha], target.repo_root)
    except git.GitError as e:
        raise Incomplete(f"no merge base between the pinned commits: {e}") from e
    if merge_base == target.head_sha:
        raise Incomplete("the head adds nothing to the base, so there is no change to review")
    scratch = Path(private_file.make_temp_dir(prefix="brindle-pr-review-"))
    made: list = []     # the review's workspace, once registered
    try:
        verdict = _dispatch(db, target, scratch, merge_base, span, made)
    except BaseException as e:      # an interrupt too: cleaned up, then raised as it was
        left = _cleanup(db, made[0] if made else None, target.repo_root, scratch)
        if left and isinstance(e, Incomplete):
            raise Incomplete(f"{e}; {left}") from None
        raise
    left = _cleanup(db, made[0] if made else None, target.repo_root, scratch)
    if left:
        raise Incomplete(left)
    return verdict


def _dispatch(db: "DB", target: "Target", scratch: Path, merge_base: str, span: str,
              made: list) -> "Verdict":
    from brindle import agents
    from brindle.pr_review import Verdict

    ws = _workspace(db, target, scratch)
    made.append(ws)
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
    _check_untouched(scratch, target.head_sha)
    word = "Approved" if review.approved else "Changes requested"
    summary = (review.summary or "").strip()
    return Verdict(bool(review.approved), f"{word} for {span}." + (f"\n\n{summary}" if summary else ""))


def _check_commits(target: "Target") -> None:
    for which, sha in (("base", target.base_sha), ("head", target.head_sha)):
        if not isinstance(sha, str) or len(sha) not in SHA_LENGTHS or sha.strip("0123456789abcdef"):
            raise Incomplete(f"the {which} revision {sha!r} isn't a full commit ID")
        if not git.ok(["cat-file", "-e", f"{sha}^{{commit}}"], target.repo_root):
            raise Incomplete(f"the {which} commit {sha} isn't in {target.repo_root}")


def _no_hooks(scratch: Path) -> list[str]:
    """For this module's own git calls in the review checkout: no hook runs."""
    return ["-c", f"core.hooksPath={scratch / 'no-hooks'}"]


def _left_out(tree: Path) -> tuple[str, ...]:
    """What the checkout must not hold: the agent CLIs' project files, and,
    when the repo's core.hooksPath points inside the checkout (as a relative
    path does), the whole top-level entry it is under, whose scripts the PR
    itself would supply: the top-level entry, so a tracked symlink on the way
    can't lead around it. Any git command in the checkout (an index write, a
    status refresh) would run them, the reviewer's included. Read before
    anything is checked out, so the path is taken as written, not through
    the PR's symlinks. A hooks path that is the checkout itself can't be
    left out: the review stops."""
    hooks = git.run(["config", "--get", "core.hooksPath"], tree, check=False).stdout.strip()
    if not hooks:
        return PROJECT_CONFIG
    inside = os.path.relpath(os.path.normpath(os.path.join(tree, os.path.expanduser(hooks))), tree)
    if inside == os.curdir:
        raise Incomplete("core.hooksPath is the checkout itself, so the PR would supply its git hooks")
    if inside == os.pardir or inside.startswith(os.pardir + os.sep):
        return PROJECT_CONFIG       # outside the checkout: the person's own hooks
    return (*PROJECT_CONFIG, Path(inside).parts[0])


def _workspace(db: "DB", target: "Target", scratch: Path) -> "Workspace":
    """The review's own workspace (see the module docstring), registered."""
    from brindle import workspaces

    root = git.main_repo_root(target.repo_root)
    tree = scratch / "tree"
    (scratch / "no-hooks").mkdir()
    quiet = _no_hooks(scratch)
    try:
        # The files are written only once what is left out is marked, so they never land.
        git.run([*quiet, "worktree", "add", "-q", "--no-checkout", "--detach", str(tree),
                 target.head_sha], root)
        git.run([*quiet, "read-tree", "HEAD"], tree)
        # Matched in any case: on a case-insensitive disk `.HUSKY` is `.husky`.
        specs = [f":(icase,literal){p}" for p in _left_out(tree)]
        found = git.run([*quiet, "ls-files", "-z", "--", *specs], tree).stdout
        paths = [p for p in found.split("\0") if p]
        if paths:
            # Tracked but kept off disk, without the checkout counting as changed.
            git.run([*quiet, "update-index", "--skip-worktree", "--", *paths], tree)
        git.run([*quiet, "checkout-index", "-a", "-u"], tree)
    except git.GitError as e:
        raise Incomplete(f"couldn't check out the head commit for review: {e}") from e
    # An existing checkout as far as brindle is concerned: removing it deletes no files.
    return workspaces.adopt_root(db, str(tree), base_branch=target.base_sha)


def _check_untouched(scratch: Path, head: str) -> None:
    """The review checkout is still the head commit, unchanged."""
    tree = scratch / "tree"
    try:
        now = git.out([*_no_hooks(scratch), "rev-parse", "HEAD"], tree)
        dirty = git.out([*_no_hooks(scratch), "status", "--porcelain", "--untracked-files=all"], tree)
    except git.GitError as e:
        raise Incomplete(f"couldn't confirm the review checkout afterwards: {e}") from e
    if now != head:
        raise Incomplete(f"the review checkout moved to {now} during the review")
    if dirty:
        raise Incomplete("the review checkout was changed during the review")


def _cleanup(db: "DB", ws: "Workspace | None", repo: str, scratch: Path) -> str | None:
    """Remove what this review made, and nothing else: its live agents,
    stopped and then seen to be gone; its workspace (workspaces.remove ends
    its session and drops its records, leaving the checkout); then its own
    worktree, by path, with no prune (which would also drop other worktrees
    whose folders are away for now). The checkout goes only once nothing of
    brindle's owns or runs in it any more; otherwise it and its registration
    are kept, and what was kept is returned."""
    from brindle import agents, workspaces

    tree = scratch / "tree"
    if ws is not None:
        try:
            for agent in [a for a in db.list_agents(ws.id) if agents.is_alive(a)]:
                agents._stop(db, agent)
        except Exception:  # noqa: BLE001 -- reported below, by what is still running
            log.warning("brindle: the PR review couldn't stop its reviewer", exc_info=True)
        if any(agents.is_alive(a) for a in db.list_agents(ws.id)):
            return f"its review checkout {tree} was kept: its reviewer is still running"
        try:
            workspaces.remove(db, ws, stop=())
        except Exception:  # noqa: BLE001 -- reported below, by what is still there
            log.warning("brindle: the PR review couldn't remove its workspace %s", ws.id, exc_info=True)
        if db.get_workspace(ws.id) is not None:
            return f"its review checkout {tree} was kept: its workspace couldn't be removed"
    if tree.exists() and not git.ok(["worktree", "remove", "--force", str(tree)], repo):
        return f"its review checkout {tree} was kept: git couldn't remove the worktree"
    shutil.rmtree(scratch, ignore_errors=True)
    return None
