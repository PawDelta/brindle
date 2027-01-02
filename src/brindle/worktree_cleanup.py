"""Leftover worktrees, cleaned up on their own (the hourly sweep, see
``disk.now_and_then``), conservatively:

1. A brindle workspace kept at merge or report is looked at again. Once it
   is idle and quiet for ``disk.FRESH``, it can go if its branch is merged or
   its workers are all closed. A workspace used only by closed sessions can
   go as soon as it is idle. Its local branch is archived and deleted if merged
   and its reflog shows it advanced from its starting commit.
2. ``git worktree prune`` forgets worktrees whose folder is gone.
3. A worktree an agent made by hand (``git worktree add``) in its Claude
   Code session's scratchpad goes once that session has ended. So does a
   Claude Code subagent's one under ``.claude/worktrees`` once its branch
   is merged and it has been quiet for a day.

Uncommitted changes are saved first, as a patch under
``brindle_home()/worktree-patches/<date>/`` (``git apply`` takes it), and
the folder itself goes to brindle's trash (``git.remove_worktree``).
Unmerged branches stay. A worktree anywhere else (the person's own
checkouts) is never touched. Everything that made a worktree removable is
read again right before it goes, and nothing goes on a doubt."""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from brindle import claude_scratch, config, disk, git, paths, private_file

log = logging.getLogger(__name__)

PATCHES_DIR = "worktree-patches"
CLAUDE_WORKTREES = os.path.join(".claude", "worktrees")
SUBAGENT_QUIET = disk.DAY      # a .claude/worktrees one, merged, untouched this long, goes


# -- what holds a worktree ----------------------------------------------------------


def _alive(db, agents_list) -> bool:
    from brindle import agents

    return any(agents.is_alive(a) for a in agents_list)


def _all_finished(db, agents_list) -> bool:
    from brindle import handover, sessions, view

    return all(view._finished(a) and not sessions.subject_to_retention(a)
               and (a.dismissed_at is not None or not handover.waits_for_limit(db, a)) for a in agents_list)


def _tip(root: str, ref: str) -> str:
    return git.run(["rev-parse", "--verify", "--quiet", ref], root, check=False).stdout.strip()


def _in_use(db, path: str, own=None) -> bool:
    """A process whose folder is in it, a pane there, or a live worker of a
    workspace inside it; unknown counts as in use (``disk.live_in``)."""
    try:
        return disk.live_in(db, path, own=own, stopping=())
    except Exception:  # noqa: BLE001 - whatever couldn't be told keeps it
        log.debug("brindle: couldn't tell whether %s is in use", path, exc_info=True)
        return True


# -- saving uncommitted changes -----------------------------------------------------


def _label(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "worktree"


def _in_scratch_index(path: str, then):
    """``then(env)`` with ``path``'s files as they are now (tracked and
    untracked, not ignored) staged in a scratch index seeded from HEAD, so
    the worktree's own index is left alone."""
    git_dir = git.out(["rev-parse", "--path-format=absolute", "--git-dir"], path)
    index = os.path.join(git_dir, "brindle-patch-index")
    env = {**os.environ, "GIT_INDEX_FILE": index}
    try:
        git.run_env(["read-tree", "HEAD"], path, env)
        git.run_env(["add", "-A", "--", "."], path, env)
        return then(env)
    finally:
        try:
            os.unlink(index)
        except FileNotFoundError:
            pass


def snapshot(path: str) -> str:
    """HEAD and the tree of ``path``'s files as they are now: what a saved
    patch holds. Any edit, new file or commit since changes it."""
    head = git.out(["rev-parse", "HEAD"], path)
    tree = _in_scratch_index(path, lambda env: git.run_env(["write-tree"], path, env).stdout.strip())
    return f"{head} {tree}"


def save_patch(path: str, label: str, now: float | None = None) -> tuple[Path | None, str]:
    """Every uncommitted change of the worktree at ``path`` (tracked and
    untracked files, not ignored ones) as a binary patch against its HEAD,
    under ``brindle_home()/worktree-patches/<date>/`` (None when there is
    nothing to save), and the ``snapshot`` it was made from. Raises
    (``git.GitError``, ``OSError``) when it couldn't be saved: the worktree
    must then stay."""
    now = time.time() if now is None else now
    day = config.brindle_home() / PATCHES_DIR / time.strftime("%Y-%m-%d", time.localtime(now))
    private_file.make_dir(day)     # the patch carries untracked files too
    stem = f"{_label(label)}-{time.strftime('%H%M%S', time.localtime(now))}"
    dest = day / f"{stem}.patch"
    n = 1
    while dest.exists():
        n += 1
        dest = day / f"{stem}-{n}.patch"
    raw = Path(f"{dest}.part")
    head = git.out(["rev-parse", "HEAD"], path)

    def write(env) -> str:
        git.run_env(["diff", "--cached", "--binary", f"--output={raw}", "HEAD"], path, env)
        return git.run_env(["write-tree"], path, env).stdout.strip()

    try:
        tree = _in_scratch_index(path, write)
        body = raw.read_bytes()
        if not body:
            return None, f"{head} {tree}"
        header = (f"# brindle saved the uncommitted changes of {path} (at {head}) before removing it.\n"
                  f"# Apply them in a checkout of that commit with: git apply --binary {dest}\n\n")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(header.encode() + body)
    finally:
        try:
            raw.unlink()
        except FileNotFoundError:
            pass
    return dest, f"{head} {tree}"


def _discard(patch: Path | None, path: str, saved: str | None) -> None:
    """A patch saved for a worktree that stayed after all goes only when the
    worktree provably still holds exactly what it saved (its ``snapshot``):
    a teardown or a removal that failed part way may have deleted some of
    it, and the patch is then the only copy left."""
    if patch is None or saved is None:
        return
    try:
        if os.path.isdir(path) and snapshot(path) == saved:
            patch.unlink()
    except (git.GitError, OSError):
        pass   # can't be shown to be safe: the patch stays


# -- 1. brindle's own workspaces ----------------------------------------------------


@dataclass
class _Judged:
    ws_id: str
    path: str
    branch: str
    tip: str
    closed_chats: tuple[tuple[str, float], ...]
    delete_branch: bool


def _workspace_done(db, ws, now: float) -> _Judged | None:
    """``ws`` if it can go now: one of brindle's worktrees (its row, under
    brindle's worktree roots) that nothing of anyone's is running in or may
    resume in. Worktrees used only by closed sessions qualify immediately.
    Other finished worktrees must be quiet for ``disk.FRESH``."""
    from brindle import repos, sessions, view, workspaces

    if ws.kind != "worktree" or not os.path.isdir(ws.path) or not disk._owned(ws.repo_root, ws.path):
        return None
    if repos.is_session_branch(db, ws.repo_root, ws.branch):
        return None
    everyone = db.list_agents(ws.id)
    closed_owners = sessions._closed_owners(db, everyone)
    others = [a for a in everyone if a.id not in closed_owners]
    only_closed = bool(closed_owners) and not others
    if not _all_finished(db, others) or _alive(db, everyone):
        return None
    tip = _tip(ws.repo_root, f"refs/heads/{ws.branch}")
    if not tip:
        return None
    merged = db.merged_sha(ws.id) == tip or workspaces._merged_into_base(ws, db)
    if not merged and (not everyone or any(a.dismissed_at is None for a in others)):
        return None
    if not everyone and now - ws.created_at <= view.UNUSED_WORKTREE_GRACE:
        return None
    if not only_closed and now - disk._last_activity(ws.repo_root, ws.path, ws.branch, [ws]) < disk.FRESH:
        return None
    closed = {(a.id, a.dismissed_at) for a in closed_owners.values()}
    return _Judged(ws.id, ws.path, ws.branch, tip, tuple(sorted(closed)), only_closed and merged)


def _sharing_live(db, ws) -> bool:
    from brindle import workspaces

    return any(workspaces.live_workers(db, o)
               for o in db.workspaces_sharing(ws.repo_root, path=ws.path, exclude_id=ws.id))


def _workspace_changed(db, judged: _Judged, now: float, saved: str | None = None) -> str | None:
    """Why the workspace ``judged`` can't go after all, read afresh: its row,
    branch tip, workers or quiet changed, something is in it (a process, a
    pane, a live worker sharing its folder), or its files no longer match
    the ``saved`` snapshot. None when it still can."""
    from brindle import agents, sessions

    ws = db.get_workspace(judged.ws_id)
    try:
        if ws is None or _workspace_done(db, ws, now) != judged:
            return "it changed since it was judged finished"
        if judged.closed_chats:
            holds = sessions._recovery_holds()
            if holds is None:
                return "session recovery state is unreadable"
            members = [a for root_id, _ in judged.closed_chats for a in agents.tree(db, root_id)]
            if not holds.isdisjoint(a.id for a in members) or sessions._session_running(db, members):
                return "a closed session is still running or held for recovery"
            descendants = {child.workspace_id for a in members if a.workspace_id == ws.id
                           for child in agents.tree(db, a.id) if child.workspace_id != ws.id}
            if next(sessions._exclusive_worktrees(db, members, workspace_ids=descendants), None):
                return "a closed session still has a worker's worktree to clear"
        if _sharing_live(db, ws) or _in_use(db, ws.path, own=ws):
            return "something is in it"
        if saved is not None and snapshot(ws.path) != saved:
            return "it changed since its changes were saved"
    except git.GitError as e:
        return str(e)
    return None


def _branch_advanced(ws, tip: str) -> bool:
    """Whether the reflog shows the branch moved from where the workspace started."""
    reflog = git.run(["log", "-g", "--format=%H%x09%gs", f"refs/heads/{ws.branch}"],
                     ws.repo_root, check=False)
    if reflog.returncode:
        return False
    for entry in reflog.stdout.splitlines():
        start, _, action = entry.partition("\t")
        # A pool claim resets the placeholder to the base before renaming it.
        if action.startswith(("branch: Created from ", "Branch: renamed ")):
            return start != tip
    return False


def sweep_workspaces(db, now: float) -> list[str]:
    from brindle import agents, repos, workspaces

    done = []
    # Workers usually get their worktrees after their caller. Visit the newer
    # ones first so an exclusive session can be cleared in this pass.
    for ws in reversed(db.find_workspaces()):
        try:
            judged = _workspace_done(db, ws, now)
        except git.GitError:
            continue
        if judged is None:
            continue
        patch, saved = None, None
        try:
            with ExitStack() as locks:
                try:
                    for root_id, _ in judged.closed_chats:
                        locks.enter_context(agents.resume_lock(root_id, wait=False))
                except BlockingIOError:
                    continue
                if _workspace_changed(db, judged, now):
                    continue
                ws = db.get_workspace(judged.ws_id)
                patch, saved = save_patch(ws.path, ws.branch, now)
                # Forced past the changes just saved: read them and every
                # other condition again before teardown and removal.
                workspaces.remove(db, ws, force=True, delete_branch=False, stop=(),
                                  guard=lambda: _workspace_changed(db, judged, now, saved))
                if os.path.lexists(ws.path):
                    continue   # a stale workspace sharing the folder can leave it in place
                branch_note = f"branch {ws.branch} kept"
                if (judged.delete_branch and db.get_workspace(ws.id) is None
                        and not repos.is_session_branch(db, ws.repo_root, ws.branch)):
                    try:
                        if _branch_advanced(ws, judged.tip):
                            disk.drop_branch(ws.repo_root, ws.branch, judged.tip)
                            branch_note = f"merged branch {ws.branch} archived and deleted"
                    except git.GitError as e:
                        log.info("brindle: kept branch %s: %s", ws.branch, e)
        except (workspaces.WorkspaceError, git.GitError, OSError) as e:
            _discard(patch, judged.path, saved)
            log.info("brindle: kept worktree %s: %s", judged.path, e)
            continue
        done.append(f"removed finished worktree {ws.path} ({branch_note}"
                    + (f"; uncommitted changes saved to {patch})" if patch else ")"))
    return done


# -- 3. worktrees agents made by hand --------------------------------------------------


def _tmp_base() -> str | None:
    """The folder where Claude Code keeps its sessions' scratchpads
    (claude_scratch.base), resolved, when it is this person's; None otherwise."""
    base = claude_scratch.base()
    return None if base is None else os.path.realpath(base)


def scratchpad_of(path: str, base: str | None) -> tuple[str, str] | None:
    """``(project, session)`` when ``path`` is inside a Claude Code session's
    scratchpad, ``<base>/<project>/<session>/scratchpad/...``."""
    if base is None:
        return None
    real = os.path.realpath(path)
    if not disk._inside(real, base) or real == base:
        return None
    parts = os.path.relpath(real, base).split(os.sep)
    if len(parts) < 4 or parts[2] != "scratchpad":
        return None
    return parts[0], parts[1]


def _archived_session(session: str, short: bool = False) -> bool:
    """Whether brindle archived an agent of Claude Code session ``session``
    (``history.archive``): its workspace was removed, and its agents
    stopped, with it. ``short``: ``session`` is the session's folder in the
    short scratchpad layout, which every archived line is then asked for."""
    import json

    from brindle import history

    try:
        files = sorted(history.archive_dir().glob("*.jsonl"))
    except OSError:
        return False
    needle = None if short else json.dumps(session)
    for f in files:
        try:
            with open(f, encoding="utf-8") as lines:
                for line in lines:
                    if needle is not None and needle not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if any(isinstance(a, dict) and _is_session(a.get("session_ref"), session, short)
                           for a in entry.get("agents") or []):
                        return True
        except (OSError, UnicodeDecodeError):
            continue
    return False


def _is_session(ref, session: str, short: bool) -> bool:
    """Whether an agent's ``session_ref`` is ``session``: its id, or (``short``)
    its folder in the short scratchpad layout."""
    if not isinstance(ref, str) or not ref:
        return False
    return claude_scratch.session_folder(ref) == session if short else ref == session


def session_ended(db, session: str, short: bool = False) -> bool:
    """Whether the Claude Code session ``session`` is known to be brindle's
    and over: its agents' rows are all finished, none running; or, its rows
    gone, brindle archived them with their removed workspace. A session
    brindle has no record of is never over. ``short``: ``session`` is the
    session's folder in the short scratchpad layout, not its id."""
    mine = [a for a in db.list_agents() if _is_session(a.session_ref, session, short)]
    if mine:
        return _all_finished(db, mine) and not _alive(db, mine)
    return _archived_session(session, short)


def _subagent_tree(db, root: str, path: str) -> bool:
    """A Claude Code subagent's worktree: under ``.claude/worktrees`` of the
    repo or of one of brindle's worktrees."""
    real = os.path.realpath(path)
    homes = [root, *(ws.path for ws in db.find_workspaces(root) if disk._owned(root, ws.path))]
    return any(disk._inside(real, os.path.join(os.path.realpath(h), CLAUDE_WORKTREES)) and
               real != os.path.join(os.path.realpath(h), CLAUDE_WORKTREES) for h in homes)


@dataclass
class _Loose:
    root: str
    path: str
    head: str
    branch: str | None
    why: str


def _loose_done(db, root: str, wt: dict, base: str | None, now: float) -> _Loose | None:
    """A worktree outside brindle's rows that can go: one in a session's
    scratchpad whose session ended, or a subagent's that is merged and quiet."""
    path = wt.get("worktree", "")
    if not path or not os.path.isdir(path) or "locked" in wt or db.workspace_by_path(path) \
            or db.workspace_by_path(os.path.realpath(path)):
        return None
    head = wt.get("HEAD", "")
    ref = wt.get("branch", "")
    branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None
    if branch and branch.startswith(disk.POOL_PREFIX):
        return None
    pad = scratchpad_of(path, base)
    if pad is not None:
        over = session_ended(db, pad[1], short=pad[0] == claude_scratch.SHORT)
        return _Loose(root, path, head, branch, "its session ended") if over else None
    if not _subagent_tree(db, root, path) or not head:
        return None
    default = git.default_branch(root)
    if not default or branch == default:
        return None
    merged = (git.ok(["merge-base", "--is-ancestor", head, f"refs/heads/{default}"], root)
              or (branch is not None and disk.merged(root, branch, default)))
    if not merged or now - disk._last_activity(root, path, branch or "", []) < SUBAGENT_QUIET:
        return None
    return _Loose(root, path, head, branch, "merged and untouched for a day")


def _worktree_at(root: str, path: str) -> dict | None:
    real = paths.key(os.path.realpath(path))
    return next((wt for wt in git.list_worktrees(root)[1:]
                 if paths.key(os.path.realpath(wt.get("worktree", ""))) == real), None)


def _loose_changed(db, judged: _Loose, base: str | None, now: float, saved: str | None = None) -> str | None:
    """Why the loose worktree ``judged`` can't go after all, read afresh: no
    longer that worktree at that commit, its session or merge no longer
    ending it, something in it, or files changed since the ``saved``
    snapshot. None when it still can."""
    try:
        wt = _worktree_at(judged.root, judged.path)
        if wt is None or _loose_done(db, judged.root, wt, base, now) != judged:
            return "it changed since it was judged done"
        if _in_use(db, judged.path):
            return "something is in it"
        if saved is not None and snapshot(judged.path) != saved:
            return "it changed since its changes were saved"
    except git.GitError as e:
        return str(e)
    return None


def sweep_loose(db, root: str, now: float) -> list[str]:
    base = _tmp_base()
    done = []
    try:
        listed = git.list_worktrees(root)
    except git.GitError as e:   # a repo that is gone (or no longer a repo): nothing to sweep
        log.debug("brindle: skipping %s for leftover worktrees: %s", root, e)
        return done
    for wt in listed[1:]:   # the first is the main checkout
        try:
            judged = _loose_done(db, root, wt, base, now)
        except git.GitError:
            continue
        if judged is None:
            continue
        if _loose_changed(db, judged, base, now):
            continue
        patch, saved = None, None
        try:
            patch, saved = save_patch(judged.path, judged.branch or os.path.basename(judged.path), now)
            # Forced past the changes just saved: everything read again first.
            why = _loose_changed(db, judged, base, now, saved)
            if why:
                raise git.GitError(why)
            git.remove_worktree(root, judged.path, force=True)
        except (git.GitError, OSError) as e:
            _discard(patch, judged.path, saved)
            log.info("brindle: kept worktree %s: %s", judged.path, e)
            continue
        kept = f"branch {judged.branch} kept" if judged.branch else "detached"
        done.append(f"removed worktree {judged.path} ({judged.why}; {kept}"
                    + (f"; uncommitted changes saved to {patch})" if patch else ")"))
    return done


# -- the sweep ------------------------------------------------------------------------


def sweep(db, now: float | None = None) -> list[str]:
    """Worktree cleanup and paused-session retention for every known repo.

    Never raises: a step that fails is logged and the others still run.
    """
    from brindle import pr_review, sessions

    now = time.time() if now is None else now
    done: list[str] = []
    try:
        done += pr_review.sweep_leftovers(db)
    except Exception:  # noqa: BLE001
        log.exception("brindle: the finished PR review checkout sweep failed")
    try:
        roots = disk._repos(db, None)
        session_roots = {paths.key(ws.repo_root): ws.repo_root for ws in db.find_workspaces()}
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't list the repos to sweep for leftover worktrees")
        return done
    for root in roots:   # 2. folders that are gone
        try:
            git.run(["worktree", "prune"], root, check=False)
        except git.GitError as e:   # a root gone since it was listed: quiet, nothing to prune
            log.debug("brindle: couldn't prune %s's worktrees: %s", root, e)
    try:
        done += sweep_workspaces(db, now)
    except Exception:  # noqa: BLE001
        log.exception("brindle: the finished-worktree sweep failed")
    for root in session_roots.values():
        try:
            sessions._drop_expired_in_repo(db, root, now)
        except Exception:  # noqa: BLE001
            log.exception("brindle: the session cleanup of %s failed", root)
    for root in roots:
        try:
            done += sweep_loose(db, root, now)
        except Exception:  # noqa: BLE001
            log.exception("brindle: the leftover-worktree sweep of %s failed", root)
    for line in done:
        log.info("brindle: %s", line)
    return done
