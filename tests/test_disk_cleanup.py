"""Giving disk space back (brindle.disk): merged worktrees removed whole,
abandoned ones reported, retention of brindle's own files, the free-disk
guard, and dead branches."""

import contextlib
import dataclasses
import errno
import json
import logging
import os
import shlex
import shutil
import subprocess
import stat
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

from brindle import (agents, build_caches, config, cull, disk, doctor, filelock, gates, git, history, paths, pidctl, pipeline, pool,
                     private_file,
                     procs, sessions, spawn, tasks, tmux,
                     workspaces)
from brindle.cli import app
from brindle.daemon import process_probe, routes_actions
from brindle.db import Agent, Workspace

from git_lines import sh
from git_snapshots import fast_host_tools, repo, restore_or_build, workspaces_once  # noqa: F401  (fixtures)

DAY = 86400
OK = "exit 0"   # a setup or teardown command that succeeds, in sh and in cmd.exe (where `true` isn't a program)


@pytest.mark.parametrize("metadata", [None, {"repo_root": None}, {"branch": []},
    pytest.param({"removed_at": "yesterday"}, marks=pytest.mark.variant("corrupt trash: a timestamp written as text")),
    pytest.param({"size": -1}, marks=pytest.mark.variant("corrupt trash: a negative size")),
    pytest.param({"removed_at": float("inf")}, marks=pytest.mark.variant("corrupt trash: an infinite timestamp")),
    pytest.param({"removed_at": 10 ** 400}, marks=pytest.mark.variant(
        "corrupt JSON timestamp exceeds float range; retention must not overflow"))])
def test_corrupt_trash_does_not_block_retention(brindle_home, monkeypatch, metadata):
    from brindle import trash

    entry = {"repo_root": "/gone", "path": "/gone/tree", "branch": None,
             "sha": None, "removed_at": 0, "size": 10}
    for ident, data in (("broken", None if metadata is None else {**entry, **metadata}), ("old", entry)):
        folder = trash.directory() / ident
        (folder / "tree").mkdir(parents=True)
        (folder / "entry.json").write_text(json.dumps(None if data is None else {**data, "id": ident}))
    monkeypatch.setattr(trash, "_unpin", lambda *a: None)
    assert trash.retain(now=1, cap=9) == ["old"]
    assert (trash.directory() / "broken" / "tree").is_dir()


@pytest.mark.variant("Windows: ctypes.CDLL(None) raises TypeError, so _move must not load libc there "
                     "and removal must still succeed")
def test_a_worktree_is_removed_where_the_trash_has_no_exclusive_rename(db, repo, monkeypatch):
    """Windows, where ctypes.CDLL(None) raises TypeError: removal still works
    (scripts/windows/action-sweep.json: POST /v1/workspaces/{id}/remove answered 500)."""
    import sys
    import types

    from brindle import trash

    ws = workspaces.create(db, str(repo), "no-trash-here").workspace
    def no_default_library(name, *a, **k):
        if name is None:
            raise TypeError("argument of type 'NoneType' is not iterable")
        return cdll(name, *a, **k)
    cdll = trash.ctypes.CDLL
    monkeypatch.setattr(trash.ctypes, "CDLL", no_default_library)
    monkeypatch.setattr(trash, "sys", types.SimpleNamespace(platform="win32", float_info=sys.float_info))
    workspaces.remove(db, ws, force=True)
    assert not Path(ws.path).exists()
    assert git.worktree_for_branch(repo, ws.branch) is None


def _as_on_windows(monkeypatch, held: Path | None = None):
    """The trash as on Windows (trash.sys says win32), with Windows' file
    system faked where this one differs: a read-only file can't be deleted,
    and a file a process holds open can't be deleted, nor any folder above it
    moved."""
    import stat
    import sys

    from brindle import trash

    monkeypatch.setattr(trash, "sys", types.SimpleNamespace(platform="win32", float_info=sys.float_info))
    unlink, rename = os.unlink, os.rename
    held_id = (held.stat().st_dev, held.stat().st_ino) if held is not None else None
    held_path = Path(paths.unprefixed(str(held.resolve()))) if held is not None else None

    def windows_unlink(name, *, dir_fd=None):
        info = os.lstat(name, dir_fd=dir_fd)
        if (info.st_dev, info.st_ino) == held_id or not (stat.S_ISLNK(info.st_mode) or info.st_mode & stat.S_IWRITE):
            raise PermissionError(errno.EACCES, "Access is denied", name)
        unlink(name, dir_fd=dir_fd)

    def windows_rename(source, dest, **kwargs):
        source_path = Path(paths.unprefixed(str(Path(source).resolve())))
        if held_path is not None and held_path.is_relative_to(source_path):
            raise PermissionError(errno.EACCES, "The process cannot access the file because it is being used "
                                  "by another process", str(source))
        rename(source, dest, **kwargs)

    monkeypatch.setattr(os, "unlink", windows_unlink)
    monkeypatch.setattr(os, "rename", windows_rename)


def test_a_worktree_with_read_only_files_goes_to_the_trash_and_back_on_windows(db, repo, monkeypatch):
    """scripts/windows/suite-triage.json, worktree-removal-trash: the move to the
    trash raised TypeError on Windows; and git keeps files read-only there,
    which a plain rmtree can't delete once the entry is restored."""
    from brindle import trash

    ws = workspaces.create(db, str(repo), "read-only").workspace
    path = Path(ws.path)
    (path / "pinned.txt").write_text("kept as is")
    git.run(["add", "pinned.txt"], path)
    git.run(["commit", "-m", "a read-only file"], path)
    (path / "pinned.txt").chmod(0o444)
    _as_on_windows(monkeypatch)
    git.remove_worktree(repo, path)
    assert not path.exists()
    [entry] = trash.entries()
    assert trash.restore(entry["id"]) == str(path.absolute())
    assert (path / "pinned.txt").read_text() == "kept as is"
    assert git.worktree_for_branch(repo, ws.branch) == str(path)
    assert not trash.entries() and not list(trash.directory().glob("*/tree"))


def test_an_unforced_removal_on_windows_keeps_a_folder_git_does_not_know(repo, monkeypatch):
    """The trash on another volume, unforced: a folder that is no worktree of git's
    (it lost its .git) is kept, as git worktree remove refuses it, never deleted."""
    from brindle import trash

    folder = repo / ".brindle" / "worktrees" / "stray"
    folder.mkdir(parents=True)
    (folder / "work.txt").write_text("not committed anywhere")
    with open(repo / ".git" / "info" / "exclude", "a") as exclude:
        exclude.write("/.brindle/\n")      # ignored, as brindle's worktrees folder is: the checkout reads clean
    _as_on_windows(monkeypatch)

    def on_another_volume(*a, **k):
        raise trash.TrashUnavailable("trash is on another volume")

    monkeypatch.setattr(trash, "put", on_another_volume)
    with pytest.raises(git.GitError):
        git.remove_worktree(repo, folder)
    assert (folder / "work.txt").read_text() == "not committed anywhere"


def test_a_pinned_checks_checkout_held_open_on_windows_is_kept_whole_and_the_check_stands(db, repo, monkeypatch):
    """scripts/windows/suite-triage.json, rewind-and-pinned-checks-with-a-file-open: a
    process the check started still holds a file of the temporary checkout. Its
    removal raised out of the with block (failing a check that ran) and left the
    folder half deleted."""
    import shutil

    from brindle.config import RepoConfig

    ws = workspaces.create(db, str(repo), "pinned").workspace
    sha = git.out(["rev-parse", "HEAD"], ws.path)
    git.run(["commit", "--allow-empty", "-m", "later"], ws.path)
    with monkeypatch.context() as windows:
        _as_on_windows(windows)
        with workspaces.checkout_for_check(ws, sha, RepoConfig()) as pinned:
            checkout = Path(pinned.path)
            before = sorted(p.name for p in checkout.iterdir())
            _as_on_windows(windows, held=checkout / ".git")
        assert sorted(p.name for p in checkout.iterdir()) == before
        assert any(Path(w["worktree"]).resolve() == checkout.resolve() for w in git.list_worktrees(repo))
    shutil.rmtree(checkout.parent)
    git.run(["worktree", "prune"], repo)


@pytest.mark.parametrize("volume", ["same", "other"])
def test_a_worktree_held_open_on_windows_is_kept_whole_with_its_row(db, repo, monkeypatch, volume):
    """A process holding a file of the worktree open: Windows refuses to move
    the folder (same volume: the trash) or to delete that file (another
    volume, where it was deleted in place file by file). Either way the
    folder stays whole, the reason says it is in use, and the workspace row
    and git's registration stay for a later removal."""
    from brindle import trash

    ws = workspaces.create(db, str(repo), "held-open").workspace
    path = Path(ws.path)
    (path / "server.log").write_text("open in another process")
    (path / "notes.txt").write_text("work")
    before = sorted(p.name for p in path.iterdir())
    _as_on_windows(monkeypatch, held=path / "server.log")
    if volume == "other":
        def on_another_volume(*a, **k):
            raise trash.TrashUnavailable("trash is on another volume")
        monkeypatch.setattr(trash, "put", on_another_volume)
    with pytest.raises(workspaces.WorkspaceError) as kept:
        workspaces.remove(db, ws, force=True)
    assert sorted(p.name for p in path.iterdir()) == before
    assert db.get_workspace(ws.id) is not None
    assert git.worktree_for_branch(repo, ws.branch) == str(path)
    assert not trash.entries()
    assert isinstance(kept.value.__cause__.__cause__, trash.TrashInUse)


def test_on_windows_an_unseen_holder_in_the_panes_shared_cwd_is_kept_by_the_refused_rename(
        db, repo, as_windows, monkeypatch):
    """PR 655's follow-up review: a process the listing leaves out, in the
    very folder of the workspace's own pane, isn't found by ``wincwd.held``
    before work stops (that pane, which the removal ends, holds the folder
    too, so it isn't asked). Windows' refused rename then keeps the folder
    whole, its row, and nothing goes to the trash: the removal says it is in
    use."""
    from brindle import trash

    ws = workspaces.create(db, str(repo), "shared-cwd").workspace
    path = Path(ws.path)
    deep = path / "src" / "deep"
    deep.mkdir(parents=True)
    monkeypatch.setattr(tmux, "session_panes", lambda name: [(4243, str(deep))] if name == ws.tmux_session else [])
    monkeypatch.setattr(procs, "table", lambda: {4243: procs.Proc(4243, 1, "pwsh.exe")})
    monkeypatch.setattr(tmux, "kill_session", lambda name: None)
    as_windows.folders[4243] = str(deep)                                         # the pane, read
    as_windows.folders[4242] = PermissionError(errno.EACCES, "Access is denied")  # an elevated one, in deep too
    as_windows.images[4242] = "conhost.exe"
    as_windows.held.add(str(deep))
    _as_on_windows(monkeypatch, held=deep)
    with pytest.raises(workspaces.WorkspaceError) as kept:
        workspaces.remove(db, ws, delete_branch=False)
    assert deep.is_dir() and db.get_workspace(ws.id) is not None and not trash.entries()
    assert isinstance(kept.value.__cause__.__cause__, trash.TrashInUse)


@pytest.mark.parametrize("action", ["restore",
    pytest.param("expiry", marks=pytest.mark.variant("Expired trash must be removed without affecting recoverable entries")),
    "refused", "path",
    pytest.param("cap", marks=pytest.mark.variant("Trash exceeding its disk cap must evict entries through the retention path")),
    "empty", "registration-failure", "moved", "deleted", "restore-race", "path-race", "locked",
    pytest.param("prune", marks=pytest.mark.variant("Restore survives pruning of the saved worktree registration")),
])
def test_removed_worktree_goes_to_trash(db, repo, monkeypatch, action):
    from brindle import trash

    ws = workspaces.create(db, str(repo), "recover-me").workspace
    path = Path(ws.path)
    git.run(["commit", "--allow-empty", "-m", "unmerged work"], path)
    if action == "locked":
        for timing in ("before", "during"):
            with monkeypatch.context() as patch:
                if timing == "before":
                    git.run(["worktree", "lock", "--reason", "retained checkout", str(path)], repo)
                else:
                    replace = disk._replace
                    def lock_after_preparation(dest, write):
                        replace(dest, write)
                        if dest.name == "entry.json":
                            git.run(["worktree", "lock", "--reason", "retained checkout", str(path)], repo)
                    patch.setattr(disk, "_replace", lock_after_preparation)
                with pytest.raises(git.GitError):
                    git.remove_worktree(repo, path)
                assert path.is_dir() and git.worktree_for_branch(repo, ws.branch) == str(path)
                assert not trash.entries()
            if timing == "before":
                git.run(["worktree", "unlock", str(path)], repo)
    if action in {"restore", "deleted"}:
        module = repo.parent / "module-source"
        git.run(["clone", str(repo), str(module)], repo)
        git.run(["-c", "protocol.file.allow=always", "submodule", "add", str(repo), "nested"], module)
        git.run(["commit", "-am", "nested module"], module)
        git.run(["-c", "protocol.file.allow=always", "submodule", "add", str(module), "module"], path)
        git.run(["-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive"], path)
        git.run(["commit", "-am", "initialized modules"], path)
        for sub in (path / "module", path / "module" / "nested"):
            (sub / "app.py").write_text("staged module work")
            git.run(["add", "app.py"], sub)
            (sub / "app.py").write_text("unstaged module work")
        if action == "deleted":
            git.run(["rm", "--cached", "module"], path)
    if action == "restore":
        git.run(["worktree", "add", "--detach", str(path / "unrelated"), "HEAD"], repo)
        unrelated_pointer = (path / "unrelated" / ".git").read_bytes()
        (path / "fixtures").mkdir()
        (path / "fixtures" / ".git").write_text("fixture data")
        external = repo.parent / "external"
        external.mkdir()
        git.run(["clone", str(repo), str(external / "module")], repo)
        external_config = (external / "module" / ".git" / "config").read_bytes()
        sha = git.out(["rev-parse", "HEAD"], external / "module")
        git.run(["update-index", "--add", "--cacheinfo", "160000", sha, "escaped/module"], path)
        (path / "escaped").symlink_to(external, target_is_directory=True)
    (path / "staged.txt").write_text("staged version")
    git.run(["add", "staged.txt"], path)
    (path / "staged.txt").write_text("working version")
    (path / "uncommitted.txt").write_text("precious work")
    if action == "registration-failure":
        move = trash._move
        def fail(source, dest):
            if dest.name != "admin":
                return move(source, dest)
            raise OSError("move failed")
        monkeypatch.setattr(trash, "_move", fail)
        with pytest.raises(workspaces.WorkspaceError):
            workspaces.remove(db, ws, force=True)
        assert (path / "uncommitted.txt").read_text() == "precious work"
        assert git.worktree_for_branch(repo, ws.branch) == str(path)
        assert not trash.entries()
        return
    workspaces.remove(db, ws, force=True, delete_branch=False)
    entry = trash.entries()[0]
    assert not path.exists()
    assert git.worktree_for_branch(repo, ws.branch) is None
    assert (trash.directory() / entry["id"] / "tree" / "uncommitted.txt").read_text() == "precious work"
    assert next(c["size"] for c in disk.storage_report(db, str(repo))["categories"]
                if c["name"] == "trash") >= entry["size"]
    assert CliRunner().invoke(app, ["trash", "list"]).exit_code == 0
    saved_pointer = (trash.directory() / entry["id"] / "tree" / ".git").read_bytes()
    if action in {"refused", "path", "moved", "restore-race", "path-race"}:
        if action == "path":
            path.mkdir()
        elif action == "moved":
            # A different commit, without a process or checkout on the branch.
            git.run(["commit", "--allow-empty", "-m", "moved"], repo)
            git.run(["branch", "-f", ws.branch, "HEAD"], repo)
        elif action == "path-race":
            move = trash._move
            occupied = []
            def occupy_before_publish(source, dest):
                if dest == path:
                    if path.exists():
                        path.rename(path.with_name("reservation"))
                    path.mkdir()
                    occupied.append(path.stat().st_ino)
                return move(source, dest)
            monkeypatch.setattr(trash, "_move", occupy_before_publish)
        elif action == "restore-race":
            copy = trash.shutil.copytree
            def checkout_during_restore(source, dest, *args, **kwargs):
                result = copy(source, dest, *args, **kwargs)
                if Path(source) == trash.directory() / entry["id"] / "admin":
                    git.run(["worktree", "add", "--force", str(path.with_name("raced")), ws.branch], repo)
                return result
            monkeypatch.setattr(trash.shutil, "copytree", checkout_during_restore)
        else:
            git.add_worktree(repo, path.with_name("other"), ws.branch, "main")
        with pytest.raises(trash.TrashError):
            trash.restore(entry["id"])
        assert trash.entries()
        assert (trash.directory() / entry["id"] / "tree" / ".git").read_bytes() == saved_pointer
        assert (trash.directory() / entry["id"] / "tree" / "uncommitted.txt").read_text() == "precious work"
        if action == "path-race":
            assert path.stat().st_ino == occupied[0]
    elif action in {"expiry", "cap", "empty"}:
        if action == "empty":
            assert CliRunner().invoke(app, ["trash", "empty", "--yes"]).exit_code == 0
        else:
            walked = []
            size_of = disk.size_of
            monkeypatch.setattr(disk, "size_of", lambda p: walked.append(p) or size_of(p))
            if action == "cap":
                assert trash.retain(now=entry["removed_at"], cap=entry["size"]) == []
            trash.retain(now=entry["removed_at"] + (trash.RETENTION + 1 if action == "expiry" else 0),
                         cap=0 if action == "cap" else trash.SIZE_CAP)
            assert walked == []   # sized once, when it was trashed
        assert not trash.entries()
    else:
        if action == "deleted":
            git.delete_branch(repo, ws.branch, force=True)
            git.run(["prune", "--expire", "now"], repo)
        saved_lock = trash.directory() / entry["id"] / "admin" / "locked"
        original_lock = saved_lock.read_bytes() if saved_lock.exists() else None
        if action == "prune":
            read = git.list_worktrees
            def prune_during_restore(root):
                git.run(["worktree", "prune"], root)
                return read(root)
            monkeypatch.setattr(git, "list_worktrees", prune_during_restore)
        result = CliRunner().invoke(app, ["trash", "restore", entry["id"]])
        assert result.exit_code == 0, result.output
        assert (path / "uncommitted.txt").read_text() == "precious work"
        assert git.out(["show", ":staged.txt"], path) == "staged version"
        assert (path / "staged.txt").read_text() == "working version"
        assert "uncommitted.txt" in git.dirty_files(path)
        assert git.worktree_for_branch(repo, ws.branch) == str(path)
        assert git.out(["rev-parse", "HEAD"], path) == entry["sha"]
        restored_lock = Path(git.out(["rev-parse", "--absolute-git-dir"], path)) / "locked"
        assert (restored_lock.read_bytes() if restored_lock.exists() else None) == original_lock
        if action == "restore":
            assert (external / "module" / ".git" / "config").read_bytes() == external_config
            assert (path / "unrelated" / ".git").read_bytes() == unrelated_pointer
            assert git.out(["status", "--porcelain"], path / "unrelated") == ""
            assert (path / "fixtures" / ".git").read_text() == "fixture data"
        if action in {"restore", "deleted"}:
            for sub in (path / "module", path / "module" / "nested"):
                assert git.out(["status", "--porcelain"], sub)
                assert git.out(["show", ":app.py"], sub) == "staged module work"
                assert (sub / "app.py").read_text() == "unstaged module work"
            assert not trash.entries()
        if action == "deleted":
            assert "D\tmodule" in git.out(["diff", "--cached", "--name-status"], path).splitlines()


@pytest.mark.parametrize("why, force, dirty", [
    pytest.param("volume", True, True,    # forced: deleted in place, changes and all
                 marks=pytest.mark.variant("reported failure: a forced removal of a repo on another volume (review 0.6.3, finding 2)")),
    ("volume", False, False),    # unforced and clean: git removes it
    pytest.param("volume", False, True,   # unforced with changes: still refused
                 marks=pytest.mark.variant("fail closed: the fallback never deletes uncommitted work unforced")),
    ("no-rename", True, False),  # no exclusive rename on this platform
    pytest.param("mount", True, False,    # same device, but rename crosses a mount (EXDEV)
                 marks=pytest.mark.variant("bind mounts and dev containers: same device, rename still answers EXDEV")),
    pytest.param("no-syscall", True, False,   # libc has renameat2, the kernel or sandbox doesn't (ENOSYS)
                 marks=pytest.mark.variant("older kernels and sandboxes answer ENOSYS, not EXDEV")),
])
def test_removal_across_volumes(db, repo, monkeypatch, why, force, dirty):
    """A checkout the trash can't take is removed as 0.6.2 did, not kept forever."""
    from brindle import trash

    ws = workspaces.create(db, str(repo), "elsewhere").workspace
    path = Path(ws.path)
    if dirty:
        (path / "uncommitted.txt").write_text("work")
    if why == "volume":   # the device check, faked: no real second volume
        stat = Path.stat
        def other_volume(p, *args, **kwargs):
            values = list(stat(p, *args, **kwargs))
            if p == trash.directory():
                values[2] += 1
            return os.stat_result(values)
        monkeypatch.setattr(Path, "stat", other_volume)
    elif why == "no-rename":
        monkeypatch.setattr(trash, "sys", types.SimpleNamespace(platform="other"))
    else:
        def refuse(*args):
            return -1
        libc = types.SimpleNamespace(renamex_np=refuse, renameat2=refuse)
        error = errno.EXDEV if why == "mount" else errno.ENOSYS
        monkeypatch.setattr(trash, "ctypes", types.SimpleNamespace(
            CDLL=lambda *a, **k: libc, c_char_p=None, c_int=None, c_uint=None, get_errno=lambda: error))
        if why == "no-syscall" or sys.platform == "win32":     # Windows has no libc rename to refuse: Linux's, faked
            monkeypatch.setattr(trash, "sys", types.SimpleNamespace(platform="linux"))
    if dirty and not force:
        with pytest.raises(git.GitError):
            git.remove_worktree(repo, path)
        assert (path / "uncommitted.txt").read_text() == "work"
        assert git.worktree_for_branch(repo, ws.branch) == str(path)
        return
    workspaces.remove(db, ws, force=force, delete_branch=False)
    assert not path.exists()
    assert git.worktree_for_branch(repo, ws.branch) is None
    assert not trash.entries()


def _settings(values: dict) -> None:
    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values))


def _worktree(repo: Path, branch: str, merge: str | None = None, days_old: float = 1) -> Path:
    """A worktree of ``repo`` where brindle puts them, one commit on ``branch``
    made ``days_old`` days ago, merged into main (``merge``: "merge" or
    "squash") or not, with a Rust target dir."""
    wt = workspaces.new_worktree_root(str(repo)) / branch
    sh(f"git worktree add -q -b {branch} {wt}", repo)
    (wt / ".gitignore").write_text(".env\ntarget/\n")
    (wt / f"{branch}.txt").write_text("work\n")
    when = f"{int(time.time() - days_old * DAY)} +0000"
    sh(f"git add -A && GIT_AUTHOR_DATE='{when}' GIT_COMMITTER_DATE='{when}' git commit -qm {branch}", wt)
    if merge == "merge":
        sh(f"git merge -q --no-ff -m m {branch}", repo)
    elif merge == "squash":
        sh(f"git merge -q --squash {branch} && git commit -qm 'Squash merge {branch}'", repo)
    (wt / "target" / "debug").mkdir(parents=True)
    (wt / "target" / "debug" / "app").write_bytes(b"x" * 4096)
    reflog = disk._gitdir(str(wt)) / "logs" / "HEAD"
    os.utime(reflog, (time.time() - days_old * DAY,) * 2)
    return wt


@pytest.fixture
def old_worktree(repo, tmp_path, tmp_path_factory):
    """``_worktree(repo, branch, days_old=30)``, built once per branch and copied."""
    return lambda branch: restore_or_build(f"disk:{branch}", tmp_path, tmp_path_factory, ("origin.git", "proj"),
                                           lambda: _worktree(repo, branch, days_old=30))


@pytest.fixture
def shipped(db, repo, tmp_path, tmp_path_factory):
    """A workspace "shipped" with one commit, merged into main; built once and copied."""
    def build():
        ws = workspaces.create(db, str(repo), "shipped").workspace
        Path(ws.path, "a.txt").write_text("a\n")
        sh(f"git add a.txt && git commit -qm a && cd {repo} && git merge -q --no-ff -m m {ws.branch}", ws.path)
        return (ws,)

    return workspaces_once("disk:shipped", db, tmp_path, tmp_path_factory, build)[0]


def _archived(repo: Path, branch: str) -> str:
    return sh(f"git rev-parse {disk.ARCHIVE_REF}{branch}", repo).strip()


def test_upgrade_sweep_removes_merged_worktrees_whole_once_and_never_a_dirty_one(db, repo):
    from brindle import trash

    done = _worktree(repo, "old-done", merge="squash")
    tip = sh("git rev-parse old-done", repo).strip()
    dirty = _worktree(repo, "old-wip", merge="merge")
    (dirty / "wip.txt").write_text("not committed\n")
    history.record(db, str(repo), "merge", branch="old-done")   # known only from its history

    assert [r["path"] for r in disk.upgrade_sweep(db)] == [str(done)]

    assert not done.exists() and _archived(repo, "old-done") == tip
    [entry] = trash.entries()
    assert (trash.directory() / entry["id"] / "tree" / "target" / "debug" / "app").is_file()
    assert sh("git branch --list old-done", repo).strip() == ""
    assert (dirty / "wip.txt").is_file() and (dirty / "target" / "debug" / "app").is_file()
    assert disk.clean(db, path=str(dirty))["kept"][0]["reason"].endswith("uncommitted changes")
    assert dirty.is_dir()
    assert disk.upgrade_sweep(db) is None   # recorded: it runs once


@pytest.mark.parametrize("state", [
    pytest.param("dirty", marks=pytest.mark.variant("Abandoned cleanup must preserve uncommitted work")),
    "live",
    pytest.param("process", marks=pytest.mark.variant("A detached process in a nested directory must protect its abandoned worktree")),
    pytest.param("unknown", marks=pytest.mark.variant("An unreadable process scan must fail closed before deleting abandoned work")),
])
def test_dirty_or_live_abandoned_worktree_is_never_removed(db, repo, old_worktree, monkeypatch, state):
    wt = old_worktree("idea")
    if state == "dirty":
        (wt / "notes.txt").write_text("unsaved thought\n")
    elif state == "process":   # a detached dev server, or a shell on another tmux server
        monkeypatch.setattr(procs, "cwds", lambda *_: {4242: str(wt / "web")})
    elif state == "unknown":   # processes can't be inspected: fail closed
        def blind(*_):
            raise OSError("lsof: not found")
        monkeypatch.setattr(procs, "cwds", blind)
    else:
        ws = workspaces.adopt_root(db, str(wt))
        db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "processing",
                           "%1", None, time.time()))
        monkeypatch.setattr(agents, "is_alive", lambda a, *rest, **kw: True)

    out = disk.clean(db, abandoned=True)

    assert out["removed"] == [] and wt.is_dir() and (wt / "target" / "debug" / "app").is_file()
    [listed] = disk.storage_report(db, str(repo))["worktrees"]
    assert listed["removable"] is False and listed["reason"]


@pytest.mark.parametrize("cleanup", ["post-merge", "retired"])
@pytest.mark.parametrize("other", ["pane", "process", None])
@pytest.mark.variant("Post-merge and retired cleanup must distinguish foreign panes and detached processes from the workspace's own session")
def test_automatic_cleanup_keeps_a_worktree_something_else_is_live_in(db, shipped, process_scan, cleanup, other,
                                                                  monkeypatch):
    """The pipeline's post-merge removal and the sweep of retired workspaces
    go through workspaces.remove: a pane of another session or a detached
    process in the worktree (the scan, faked, shows it there) keeps it,
    while the workspace's own session (which the removal ends) doesn't."""
    ws = shipped
    db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "done",
                       "@999", None, time.time() - 7200))
    monkeypatch.setattr(tmux, "list_sessions", lambda: [(ws.tmux_session, False), ("someone-else", False)])
    monkeypatch.setattr(tmux, "session_panes", lambda name: [(999999, ws.path)]
                        if name == "someone-else" and other == "pane" else [])
    held = None
    if other == "process":   # a dev server started by hand, outside any pane
        waiting = [sys.executable, "-c", "input()"] if sys.platform == "win32" else ["/bin/sh", "-c", "read line"]
        held = subprocess.Popen(waiting, cwd=ws.path, stdin=subprocess.PIPE, start_new_session=True)
        process_scan[held.pid] = os.path.realpath(ws.path)
    try:
        if cleanup == "post-merge":
            pipeline._remove(db, ws)
        else:
            cull.prune_retired(db)
    finally:
        if held:
            held.kill()
            held.wait()

    assert Path(ws.path).is_dir() == (other is not None)
    assert (db.get_workspace(ws.id) is not None) == (other is not None)


@pytest.mark.skipif(sys.platform == "win32", reason="psmux runs a server per session, with no pid to ask")
@pytest.mark.variant("regression: brindle's own tmux server, started in a worktree, kept it in use; failed on base")
def test_brindles_own_tmux_server_never_holds_a_worktree_but_another_process_does(db, process_scan, tmp_path):
    """A server started from a worktree (before brindle started its server from the home
    folder) stays there; it is this installation's own, told by its socket, so it doesn't keep
    the worktree in use. Anything else in it still does."""
    worktree, elsewhere = tmp_path / "worktree", tmp_path / "elsewhere"
    worktree.mkdir()
    elsewhere.mkdir()
    tmux.kill_server()
    # The pane's process starts in the server's folder and moves to -c only before it runs its
    # command: wait for the command, or a read in between sees the pane in the worktree.
    started = tmp_path / "started"
    os.mkfifo(started)
    subprocess.run([*tmux._base(), "-f", os.devnull, "new-session", "-d", "-s", "older", "-c", str(elsewhere),
                    f"echo > {shlex.quote(str(started))}; exec /bin/sh"], cwd=worktree, check=True)
    started.read_text()
    process_scan[tmux.server_pid()] = os.path.realpath(worktree)
    assert not disk.live_in(db, worktree)
    held = subprocess.Popen(["/bin/sh", "-c", "read line"], cwd=worktree, stdin=subprocess.PIPE,
                            start_new_session=True)
    process_scan[held.pid] = os.path.realpath(worktree)
    try:
        assert disk.live_in(db, worktree)
    finally:
        held.kill()
        held.wait()


def test_a_process_that_enters_the_worktree_during_teardown_keeps_it(db, shipped, process_scan, monkeypatch):
    """workspaces.remove (rm, remove_workspace, the removal after a merge)
    asks what is in the worktree before its teardown, which can run long,
    and again right before the worktree goes: a dev server started meanwhile
    keeps it, with its record."""
    ws = shipped
    configured = workspaces.config_for
    monkeypatch.setattr(workspaces, "config_for", lambda *a: dataclasses.replace(configured(*a), teardown=[OK]))
    teardown = workspaces.run_commands

    def started_meanwhile(*args, **kwargs):
        process_scan[4242] = os.path.realpath(ws.path)
        return teardown(*args, **kwargs)
    monkeypatch.setattr(workspaces, "run_commands", started_meanwhile)

    with pytest.raises(workspaces.WorkspaceError):
        workspaces.remove(db, ws)
    assert Path(ws.path).is_dir() and db.get_workspace(ws.id) is not None


@pytest.mark.parametrize("sweep", ["scratch", "pool"])
def test_scratch_prune_and_pool_sweep_keep_a_folder_a_process_is_in(db, repo, monkeypatch, sweep):
    """An old scratch session and an orphan pool folder (its row forgotten)
    are deleted by folder alone, unless a process (fake table) is in them."""
    ws = None
    if sweep == "scratch":
        ws = dataclasses.replace(workspaces.create(db, str(repo), "scratchy").workspace, created_at=0.0)
        path = ws.path
        monkeypatch.setattr(sessions.scratch, "sessions", lambda db: [ws])
        monkeypatch.setattr(sessions.scratch, "commit_count", lambda ws: 0)
        monkeypatch.setattr(tmux, "kill_session", lambda name: None)
    else:
        (repo / ".brindle").mkdir(exist_ok=True)
        (repo / ".brindle" / "config.json").write_text(json.dumps({"setup": [OK]}))
        pool.fill(db, str(repo))
        [entry] = db.pool_entries(str(repo), ready_only=False)
        db.delete_pool_entry(entry.path)
        path = entry.path
    monkeypatch.setattr(procs, "table", lambda: {})
    monkeypatch.setattr(procs, "cwds", lambda *_: {4242: os.path.realpath(path)})
    monkeypatch.setattr(tmux, "session_panes", lambda name: [])
    monkeypatch.setattr(tmux, "list_sessions", lambda: [])

    if ws is not None:
        assert sessions.prune_scratch(db) == 0
        assert db.get_workspace(ws.id) is not None
    else:
        pool.sweep(db, str(repo))
    assert Path(path).is_dir()


@pytest.mark.parametrize("meanwhile", ["entered", "held-on-windows"])
def test_scratch_prune_keeps_a_session_something_came_into_while_it_was_archived(db, repo, process_scan, monkeypatch,
                                                                                meanwhile):
    """prune_scratch looks at what is in an old scratch session, archives its
    records, then looks again right before it goes: a shell that came in
    meanwhile keeps it. On Windows the folder is first renamed aside, which
    Windows refuses while anything holds it or a file in it; then it stays
    whole, with its record, instead of half deleted."""
    ws = dataclasses.replace(workspaces.create(db, str(repo), "scratchy").workspace, created_at=0.0)
    monkeypatch.setattr(sessions.scratch, "sessions", lambda db: [ws])
    monkeypatch.setattr(sessions.scratch, "commit_count", lambda ws: 0)
    monkeypatch.setattr(tmux, "kill_session", lambda name: None)
    monkeypatch.setattr(tmux, "list_sessions", lambda: [])
    archive = history.archive

    def archived(*args, **kwargs):
        if meanwhile == "entered":
            process_scan[4242] = os.path.realpath(ws.path)
        return archive(*args, **kwargs)
    monkeypatch.setattr(history, "archive", archived)
    if meanwhile == "held-on-windows":
        monkeypatch.setattr(paths, "windows", lambda: True)

        def refused(src, dst):
            raise PermissionError(errno.EACCES, "Access is denied", src)
        monkeypatch.setattr(sessions.os, "rename", refused)

    assert sessions.prune_scratch(db) == 0
    assert db.get_workspace(ws.id) is not None and (Path(ws.path) / ".git").exists()


class _Windows:
    """``wincwd.API`` faked: Windows as ``procs.cwds`` and ``disk.live_in``
    see it, with what a real one lists that can't be read (a Windows 11 VM,
    not as an administrator, showed them): the kernel's protected System
    process and a csrss.exe this user may not open, both with no user named,
    a system service, and Defender's protected helper running as this user.
    Then this process
    (in its folder, with the trailing separator Windows keeps) and this
    user's processes in ``folders`` (pid -> folder, or the OSError reading
    it raises). ``then``: listing number -> folders from that listing on.
    ``held``: folders something holds open; ``probe_fails``: what asking raises."""

    ME = "S-1-5-21-1-2-3-1001"

    def __init__(self):
        self.folders: dict[int, str | Exception] = {}
        self.images: dict[int, str] = {}      # pid -> its image, where not node.exe
        self.then: dict[int, dict[int, str | Exception]] = {}
        self.held: set[str] = set()
        self.listings = 0
        self.unlisted: OSError | None = None
        self.probe_fails: OSError | None = None

    def me(self) -> str:
        return self.ME

    def processes(self):
        self.listings += 1
        self.folders.update(self.then.get(self.listings, {}))
        if self.unlisted is not None:
            raise self.unlisted
        return [(4, "System", None), (616, "csrss.exe", None), (812, "svchost.exe", "S-1-5-18"),
                (5640, "DefenderSessionHelper.exe", self.ME), (os.getpid(), "python.exe", self.ME),
                *((pid, self.images.get(pid, "node.exe"), self.ME) for pid in self.folders)]

    def folder(self, pid: int) -> str:
        from brindle import wincwd

        if pid == os.getpid():
            return os.getcwd() + os.sep
        unreadable = {4: wincwd.Protected(4), 616: wincwd.Closed(616), 5640: wincwd.Protected(5640)}
        found = self.folders.get(pid, unreadable.get(pid, PermissionError(errno.EACCES, "Access is denied")))
        if isinstance(found, Exception):
            raise found
        return found

    def held_open(self, path: str) -> bool:
        if self.probe_fails is not None:
            raise self.probe_fails
        return os.path.realpath(path) in {os.path.realpath(p) for p in self.held}


@pytest.fixture
def as_windows(monkeypatch, real_process_scan):
    """Windows as the process folders go (``wincwd.API`` set, which only
    Windows sets), its process and file-system calls faked (``_Windows``)."""
    from brindle import wincwd

    fake = _Windows()
    monkeypatch.setattr(wincwd, "API", types.SimpleNamespace(
        me=fake.me, processes=fake.processes, folder=fake.folder, held=fake.held_open))
    monkeypatch.setattr(procs, "table", lambda: {})
    monkeypatch.setattr(tmux, "list_sessions", lambda: [])
    return fake


@pytest.mark.parametrize("blocker", [
    "agent",
    "unreadable",
    pytest.param("closed", marks=pytest.mark.variant(
        "a process Windows names as this user's that won't even open keeps the folder it holds, no other")),
    pytest.param("unlisted", marks=pytest.mark.variant(
        "the process list itself failing must keep worktrees too, not read as nobody there")),
    "held",
    "probe-fails",
])
def test_on_windows_the_merged_sweep_removes_a_free_worktree_and_keeps_one_in_use_or_while_processes_cant_be_read(
        db, repo, as_windows, monkeypatch, blocker):
    """scripts/windows/suite-triage.json, worktree-always-in-use: Windows said
    nothing about which folder a process is in, so every worktree was in use
    and no sweep removed any. Read from the processes themselves, one nothing
    is in (a shell in the main checkout, the system's own processes
    unreadable as always) is free and goes while a live agent, or something
    holding the folder open (the last check), keeps its own. A process of
    this user whose folder can't be read (an elevated terminal's
    conhost.exe, on a real machine) keeps only the folder it holds, as that
    check sees it, not every worktree for good; the process list or that
    check failing keeps them all, until it can be told."""
    held, free = (_worktree(repo, b, merge="merge", days_old=30) for b in ("held", "free"))
    history.record(db, str(repo), "merge", branch="free")   # a repo brindle knows
    if blocker == "agent":
        as_windows.folders[4243] = str(repo)      # a shell in the main checkout, in neither worktree
        ws = workspaces.adopt_root(db, str(held))
        db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, time.time()))
        monkeypatch.setattr(agents, "is_alive", lambda a, *rest, **kw: True)
    elif blocker in ("unreadable", "closed"):
        from brindle import wincwd

        as_windows.folders[4242] = (PermissionError(errno.EACCES, "Access is denied") if blocker == "unreadable"
                                    else wincwd.Closed(4242))
        as_windows.images[4242] = "conhost.exe"
        as_windows.held.add(str(held))   # the folder it is in, as Windows' own check sees it
    elif blocker == "held":
        as_windows.held.add(str(held))
    elif blocker == "probe-fails":
        as_windows.probe_fails = OSError("CreateFileW failed")
    else:
        as_windows.unlisted = OSError("WTSEnumerateProcessesExW failed")

    first = disk.sweep_merged(db)
    if blocker in ("unlisted", "probe-fails"):
        assert first == [] and held.is_dir() and free.is_dir()
        as_windows.unlisted = as_windows.probe_fails = None
        first = disk.sweep_merged(db)
        assert sorted(r["path"] for r in first) == sorted([str(held), str(free)])
    else:
        assert [r["path"] for r in first] == [str(free)] and held.is_dir() and not free.exists()


def test_on_windows_the_pool_sweep_keeps_a_folder_a_process_entered_after_it_looked(db, repo, as_windows):
    """The pool sweep plans from one look at the processes; one that moves
    into an orphan folder before its turn comes keeps it (read afresh right
    before it goes), while the other orphan goes."""
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({"setup": [OK], "pool_size": 2}))
    pool.fill(db, str(repo))
    orphans = [Path(e.path) for e in db.pool_entries(str(repo), ready_only=False)]
    assert len(orphans) == 2
    for path in orphans:
        db.delete_pool_entry(str(path))
    entered = orphans[1]
    as_windows.then[2] = {4242: str(entered / "src")}   # after the sweep's first look

    pool.sweep(db, str(repo))

    assert not orphans[0].exists() and entered.is_dir()


@pytest.mark.parametrize("holder", [
    "process",
    pytest.param("rename-refused", marks=pytest.mark.variant(
        "no listed process is in the entry: only Windows refusing the rename keeps it")),
])
def test_trash_empties_past_an_unreadable_process_and_keeps_an_entry_in_use(brindle_home, as_windows, monkeypatch,
                                                                             holder):
    """A real Windows machine: 28 trash entries, 9.9 GB, never emptied, every
    sweep logging that a conhost.exe of this user's folder can't be read.
    Such a process is always there, so it must not keep every entry; an
    entry a process is in (one this user can read is listed there, and
    Windows refuses to rename one anything holds) is kept whole, and the
    entries after it still go."""
    from brindle import trash

    monkeypatch.setattr(trash, "_unpin", lambda *a: None)
    for ident, removed_at in (("inuse", 0), ("free", 1)):   # the one in use first, oldest
        folder = trash.directory() / ident
        (folder / "tree" / "src").mkdir(parents=True)
        (folder / "entry.json").write_text(json.dumps({"id": ident, "repo_root": "/gone", "path": f"/gone/{ident}",
                                                       "branch": None, "sha": None, "removed_at": removed_at,
                                                       "size": 10}))
    in_use = trash.directory() / "inuse"
    as_windows.folders[4242] = PermissionError(errno.EACCES, "Access is denied")
    as_windows.images[4242] = "conhost.exe"
    if holder == "process":
        as_windows.folders[4243] = str(in_use / "tree" / "src")
    else:   # what Windows answers for a folder a process holds that the listing can't show
        rename = os.rename

        def refused(src, dst):
            if Path(src) == in_use:
                raise PermissionError(errno.EACCES, "Access is denied", str(src))
            return rename(src, dst)

        monkeypatch.setattr(trash.os, "rename", refused)

    assert trash.empty() == ["free"]
    assert (in_use / "tree" / "src").is_dir() and (in_use / "entry.json").is_file()
    assert not (trash.directory() / "free").exists() and [e["id"] for e in trash.entries()] == ["inuse"]


@pytest.mark.parametrize("cleanup,child,onlooker", [
    pytest.param("retired", None, False, marks=pytest.mark.variant("Its own idle shell must not prevent cleanup")),
    pytest.param("retired", "vite", False, marks=pytest.mark.variant("Inherited worker identity must not excuse a dev server")),
    pytest.param("retired", "pytest", False, marks=pytest.mark.variant("A project venv test runner is not a Brindle helper")),
    ("retired", None, True),     # someone sits in its shell pane
    pytest.param("post-merge", None, False, marks=pytest.mark.variant("Reviewer cleanup must recognize the worker's own CLI")),
    ("post-merge", "vite", False),
    pytest.param("tool", None, False, marks=pytest.mark.variant(
        "real incident (release.153): remove_workspace refused a reported, idle worker for its own CLI and MCP")),
    ("tool", None, "viewer"),    # the app's terminal view shows the worker's pane
    pytest.param("tool", None, "other", marks=pytest.mark.variant(
        "the same pane linked into another session still keeps it, now its agents are stopped")),
    pytest.param("merged", None, False, marks=pytest.mark.variant(
        "real incident (release.153): the pipeline's cleanup with no reviewer logged 'worktree kept: in use'")),
    pytest.param("resumed", None, False, marks=pytest.mark.variant(
        "a race from review: the retired sweep's worker resumes between selection and removal")),
])
def test_a_command_in_the_workspaces_own_pane_keeps_its_worktree(db, repo, shipped, monkeypatch, real_process_table,
                                                                 cleanup, child, onlooker):
    """What the removal ends (the pane's own process when its session is
    killed, the agents it stops: by default every live one, with its CLI and
    MCP server) is excused, and so is the app's view of that pane; a dev
    server or test run started in the workspace's own pane is not, though
    its environment (TMUX=, a PWD in the worktree) and its paths there look
    like brindle's, and nor is another session the pane is linked into.
    ``onlooker``: True, someone attached to its own session; "viewer" or
    "other", its pane shown in an app view or in another session.
    "resumed": the sweep chose it while its worker was done, and the worker
    resumes (status and CLI) during the sweep's dirty-files check: kept,
    never stopped."""
    ws = shipped
    wt = os.path.realpath(ws.path)
    keep = None
    mcp = json.dumps({"mcpServers": {"brindle": {"env": {
        "BRINDLE_AGENT_ID": "w1", "BRINDLE_HOME": os.environ.get("BRINDLE_HOME")}}}})
    cli = []   # the worker's CLI and its brindle MCP server, under the pane's shell
    if cleanup == "post-merge":   # the worker's CLI in the pane; the approving reviewer runs this
        pane = f"claude --mcp-config {mcp}"
        db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "waiting",
                           "@998", None, time.time()))
        keep = Agent("r1", ws.id, "reviewer", "claude", None, "review", "done", "@999", None, time.time())
        db.add_agent(keep)
    elif cleanup in ("tool", "merged"):
        pane = "-bash"
        cli = [(510, 500, f"claude --mcp-config {mcp}"), (511, 510, "/u/.local/bin/brindle mcp")]
        db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "waiting",
                           "@998", None, time.time()))
    else:
        pane = "-bash" if cleanup == "resumed" else "-zsh"
        db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "done",
                           "@999", None, time.time() - 7200))
    command = {"vite": f"node {wt}/node_modules/.bin/vite",
               "pytest": f"{wt}/.venv/bin/python3 {wt}/.venv/bin/pytest -q"}.get(child)
    rows = [(500, 1, pane)] + cli + ([(501, 500, command)] if command else [])
    env = f"TMUX=/private/tmp/tmux-501/default,1,0 PWD={wt} HOME=/u"

    def ps(argv, **kw):   # the faked process table, read as procs.table reads it
        if argv[0] != "ps":
            return read(argv, **kw)
        shown = "".join(f"{pid} {ppid} {cmd}" + (f" {env}" if "e" in argv[1] else "") + "\n"
                        for pid, ppid, cmd in rows)
        return subprocess.CompletedProcess(argv, 0, shown, "")

    def process(pid, **kwargs):
        _, ppid, cmd = next(row for row in rows if row[0] == pid)
        argv = ("claude", "--mcp-config", mcp) if cmd == f"claude --mcp-config {mcp}" else tuple(cmd.split())
        return procs.Proc(pid, ppid, cmd, cmd, argv=argv)

    read = spawn.read
    monkeypatch.setattr(procs, "PROC", Path(repo, "no-proc"))
    monkeypatch.setattr(spawn, "read", ps)
    monkeypatch.setattr(process_probe, "process", process)
    if pidctl.WINDOWS:   # processes are listed by PowerShell there, with no environment: the same rows, as that list
        monkeypatch.setattr(procs, "windows_table", lambda: {
            pid: process(pid) for pid, ppid, cmd in rows})
    monkeypatch.setattr(procs, "cwds", lambda *_: {pid: wt for pid, _ppid, _cmd in rows}
                        | {os.getpid(): os.getcwd()})
    real_panes, real_sessions = tmux.session_panes, tmux.list_sessions
    shown = {"viewer": "brindle-view-4321-1", "other": "someone-else"}.get(onlooker)   # the app's view names
    monkeypatch.setattr(tmux, "session_panes", lambda s: [(500, wt)] if s in (ws.tmux_session, shown)
                        else real_panes(s))
    monkeypatch.setattr(tmux, "list_sessions", lambda: real_sessions() + [(ws.tmux_session, onlooker is True)]
                        + ([(shown, True)] if shown else []))
    stopped = []
    monkeypatch.setattr(agents, "is_alive", lambda a, *rest, **kw: a.id == "w1" and a.status == "waiting"
                        and "w1" not in stopped)
    monkeypatch.setattr(agents, "_stop", lambda db, a: stopped.append(a.id))
    if cleanup == "resumed":   # after the sweep chose it, at its dirty-files check
        dirty_files = git.dirty_files

        def resume(path):
            if (510, 500, f"claude --mcp-config {mcp}") not in rows:
                db.set_status("w1", "waiting")
                rows.extend([(510, 500, f"claude --mcp-config {mcp}"), (511, 510, "/u/.local/bin/brindle mcp")])
            return dirty_files(path)
        monkeypatch.setattr(git, "dirty_files", resume)

    if cleanup == "post-merge":
        pipeline._remove(db, ws, keep=keep)
    elif cleanup == "merged":
        pipeline._remove(db, ws)
    elif cleanup == "tool":
        with contextlib.suppress(workspaces.WorkspaceError):
            workspaces.remove(db, ws, delete_branch=True)
    else:
        cull.prune_retired(db)

    removed = child is None and onlooker in (False, "viewer") and cleanup != "resumed"
    assert Path(ws.path).is_dir() == (not removed)
    assert (db.get_workspace(ws.id) is None) == removed
    assert stopped == (["w1"] if removed and cleanup != "retired" else [])


def test_pipeline_cleanup_keeps_worker_messaged_after_initial_check(db, shipped, monkeypatch):
    ws = shipped
    worker = Agent("w1", ws.id, "developer", "claude", None, "assign", "waiting",
                   "@998", "Ready", 1)
    db.add_agent(worker)
    stopped = []
    monkeypatch.setattr(agents, "is_alive", lambda a, *args, **kw: a.id not in stopped)
    monkeypatch.setattr(agents, "reconcile", lambda db, a, **kw: a)
    monkeypatch.setattr(agents, "_stop", lambda db, a: stopped.append(a.id))
    monkeypatch.setattr(disk, "live_in", lambda *args, **kw: False)
    monkeypatch.setattr(pipeline, "_try_merge", lambda *args: "Merged shipped")
    notices = []

    def tell(db, parent_id, text, sender_id, reported_at=None):
        notices.append(text)
        if len(notices) == 1:
            assert db.pending_count(worker.id) == 0
            db.enqueue(worker.id, "Please handle the follow-up", None)

    monkeypatch.setattr(pipeline, "_tell", tell)

    pipeline._finish_locked(db, worker, ws, None)

    assert Path(ws.path).is_dir()
    assert db.get_workspace(ws.id) is not None
    assert db.get_agent(worker.id) is not None
    assert stopped == []
    assert db.pending_count(worker.id) == 1
    assert len(notices) == 2


def test_abandoned_worktree_is_only_listed_until_cleaned(db, repo, old_worktree, monkeypatch):
    wt = old_worktree("stalled")
    tip = sh("git rev-parse stalled", repo).strip()
    monkeypatch.chdir(repo)

    assert CliRunner().invoke(app, ["clean"]).exit_code == 0
    [listed] = disk.storage_report(db, str(repo))["worktrees"]
    assert listed["path"] == str(wt) and listed["state"] == "abandoned" and listed["removable"]
    assert listed["size"] >= listed["build_size"] >= 4096
    assert wt.is_dir() and "stalled" in sh("git branch --list stalled", repo)

    out = routes_actions.clean_storage(db, {}, {"path": str(wt)})

    assert [r["archived"] for r in out["removed"]] == [f"{disk.ARCHIVE_REF}stalled"]
    assert not wt.exists() and _archived(repo, "stalled") == tip
    assert sh("git branch --list stalled", repo).strip() == ""


def _status(uids: tuple[int, ...] | None = None, gids: tuple[int, ...] | None = None,
            cap_prm: int = 0, name: str = "runsvc", ppid: int = 1) -> str:
    """A /proc/<pid>/status: its Name and parent, real, effective, saved and
    filesystem ids (this user's unless given) and capabilities."""
    uids = uids or (UID,) * 4
    gids = gids or (GID,) * 4
    return (f"Name:\t{name}\nState:\tR (running)\nPPid:\t{ppid}\nUid:\t{chr(9).join(map(str, uids))}\n"
            f"Gid:\t{chr(9).join(map(str, gids))}\nCapPrm:\t{cap_prm:016x}\nCapEff:\t{cap_prm:016x}\n"
            "NoNewPrivs:\t0\nSeccomp:\t0\n")


RUNNER = (2100, 2101, 2102, 2103, 2104)   # pytest and its xdist workers, in the checkout
# What a /proc scan compares with: Linux's. Windows has no ids, and no /proc to scan; the values
# there only let the file be collected (the /proc scan test is Linux's, the Windows ones below it are not).
UID = os.getuid() if hasattr(os, "getuid") else 1000
GID = os.getgid() if hasattr(os, "getgid") else 1000
TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
IDS = f"Uid {UID} {UID} {UID} {UID}, Gid {GID} {GID} {GID} {GID}"
STARTED = f"started {123456 / TICKS:.2f}s after boot, argv[0] Runner.Listener"


# The row whose process Windows has too: one this user's that can't be read, by its image. The rest
# scan /proc and lsof's answers (Linux's and macOS's): Windows lists its processes from the system,
# with no ids to compare, and leaves out one it can't read rather than keeping every worktree (the
# test_on_windows_ tests cover that scan).
ON_WINDOWS = ("ignored",)


@pytest.mark.parametrize("scan, refused, kept, logged", [
    ("proc-unreadable", None, True, "nor can its ids (PermissionError), so it counts as in use: pid 200, "
     "Name ?, State ?, PPid ? (?)"),
    ("lsof-partial", None, True, None),
    # GitHub's ubuntu runner: a service whose /proc entry shows this user as
    # its owner (its effective uid), but whose folder the kernel won't show
    # this user because it runs with another's ids. Not this user's, any
    # more than a root process is.
    ("runner", _status(uids=(0, UID, 0, UID)), False,
     "runs with another's ids (uid real 0, uid saved 0), so it isn't this user's: pid 1354, Name runsvc"),
    pytest.param("runner", _status(gids=(GID + 1,) * 4), False,
     f"runs with another's ids (gid real {GID + 1}, gid effective {GID + 1}",
     marks=pytest.mark.variant("Issue 344: a foreign group must distinguish a protected host runner from a project process")),
    # Refused with this user's own ids (capabilities, non-dumpable, a
    # security module): can't be told, so in use; logged to tell what it is.
    pytest.param("runner", _status(cap_prm=1 << 10), True, "CapEff 0000000000000400", marks=pytest.mark.variant("Issue 344: capabilities do not excuse an unreadable cwd")),
    pytest.param("runner", _status(), True, "a process with this user's ids has a folder that can't be read, so it "
     "counts as in use: pid 1354, Name runsvc, State R (running), PPid 1 (systemd), "
     f"{IDS}, CapEff 0000000000000000, NoNewPrivs 0, Seccomp 0, {STARTED}",
     marks=pytest.mark.variant("Issue 344: an unreadable cwd with this user's IDs must fail closed")),
    pytest.param("runner", None, True, f"nor can its ids (FileNotFoundError), so it counts as in use: pid 1354, "
     f"Name ?, State ?, PPid 1 (systemd), Uid ?, Gid ?, CapEff ?, NoNewPrivs ?, Seccomp ?, {STARTED}",
     marks=pytest.mark.variant("Issue 344: missing process identity must not authorize worktree deletion")),
    # Whatever the service, this user's own process in the worktree keeps it.
    pytest.param("runner+shell", _status(uids=(0, UID, 0, UID)), True, "uid real 0, uid saved 0", marks=pytest.mark.variant("Issue 344: exempt runner must not hide a live shell")),
    # Linux's per-user service manager (``systemd --user``), refused for its
    # CAP_WAKE_ALARM with this user's ids: it never runs in a project.
    ("systemd", _status(name="systemd", cap_prm=1 << 35), False, None),
    # Something else calling itself systemd, not started by PID 1: unknown.
    ("systemd", _status(name="systemd", ppid=2000, cap_prm=1 << 35), True, "Name systemd, State R (running), "
     "PPid 2000"),
    pytest.param("ssh-agent", _status(name="ssh-agent"), False, None, marks=pytest.mark.variant("Issue 344: SSH agent must not block all cleanup")),
    ("ignored", _status(name="syncd"), False, None),   # the repo's live_check_ignore names it
    # Anything else refused keeps every worktree, and a removal says what it was.
    pytest.param("unknown", _status(name="syncd"), True, "Name syncd", marks=pytest.mark.variant("Unknown daemon with unreadable cwd fails closed")),
    # A worktree's own config can't excuse what holds it: only the repo's base config does.
    ("own-config", _status(name="syncd"), True, "Name syncd"),
], ids=["proc-unreadable", "lsof-partial", "runner-root-ids", "runner-other-group", "runner-capabilities",
        "runner-own-ids", "runner-no-status", "runner-and-a-shell-in-the-worktree", "systemd-user-manager",
        "systemd-not-from-pid-1", "ssh-agent", "live-check-ignore", "unknown-is-named",
        "worktree-config-ignored"])
def test_a_partial_process_scan_keeps_every_worktree(db, repo, old_worktree, tmp_path, monkeypatch, caplog,
                                                     real_process_scan, request, scan, refused, kept, logged):
    """One live process whose folder can't be read (or an lsof that failed
    part way) must not read as no process at all, unless the process isn't
    this user's (it runs with another's uid or gid), or it is one that never
    runs in a project: a known service manager or agent, or one the repo's
    ``live_check_ignore`` names. On Windows (the ``ON_WINDOWS`` rows) the
    process is one the system lists, imaged ``syncd``, whose folder is refused."""
    if pidctl.WINDOWS and scan not in ON_WINDOWS:
        pytest.skip("scans /proc and lsof's answers (Linux's and macOS's): a Windows process has no ids to compare")
    wt = old_worktree("idea")
    if scan == "ignored":
        (repo / ".brindle").mkdir(exist_ok=True)
        (repo / ".brindle" / "config.json").write_text(json.dumps({"live_check_ignore": ["syncd"]}))
    ignore = disk.live_check_ignore(repo)
    argv = {"systemd": "/usr/lib/systemd/systemd\0--user\0", "ssh-agent": "/usr/bin/ssh-agent\0-D\0"}
    fake = tmp_path / "proc"
    (fake / "self").mkdir(parents=True)
    monkeypatch.setattr(procs, "PROC", fake)
    if pidctl.WINDOWS:
        windows = request.getfixturevalue("as_windows")
        windows.folders[1354] = PermissionError(errno.EACCES, "Access is denied")
        windows.images[1354] = "syncd"
        logged = logged and "the folder of process syncd (pid 1354) of this user can't be read"
    elif scan == "lsof-partial":
        listing = subprocess.CompletedProcess([], 1, stdout=f"p{os.getpid()}\nfcwd\nn/\np200\n",
                                              stderr="lsof: can't stat a process")
        monkeypatch.setattr(spawn, "read", lambda *a, **kw: listing)
    else:
        os.symlink(str(repo), fake / "self" / "cwd")
        (fake / "self" / "status").write_text(_status())
        rows = {100: "/", 200: str(wt)} if scan == "proc-unreadable" else (
            {100: "/", **{pid: str(repo) for pid in RUNNER}, 1354: str(wt)}
            | ({2200: str(wt / "src")} if scan == "runner+shell" else {}))
        for pid, cwd in rows.items():
            (fake / str(pid)).mkdir()
            os.symlink(cwd, fake / str(pid) / "cwd")
            (fake / str(pid) / "cmdline").write_text(
                argv.get(scan, "") if pid == 1354 and scan in argv
                else "/opt/runner/bin/Runner.Listener\0--never-logged\0")
            (fake / str(pid) / "environ").write_text("MARKER=never-logged\0")
            if scan != "proc-unreadable" and (pid != 1354 or refused):
                (fake / str(pid) / "status").write_text(refused if pid == 1354 else _status())
        if scan != "proc-unreadable":
            # its stat: parent pid 1, started 123456 clock ticks after boot (field 22)
            (fake / "1354" / "stat").write_text(f"1354 (run svc) R 1 {'0 ' * 17}123456 0 0\n")
            (fake / "1").mkdir()                 # its parent, with no folder of its own to read
            (fake / "1" / "status").write_text("Name:\tsystemd\n")
        (fake / "300").mkdir()               # exited while the scan ran: no cwd left
        if scan == "proc-unreadable":
            (fake / "200").chmod(0)          # live, but its folder can't be read
        real_readlink = os.readlink

        def readlink(path, *a, **kw):   # the kernel refusing /proc/1354/cwd, its status still readable
            if Path(path) == fake / "1354" / "cwd":
                raise PermissionError(13, "Permission denied", str(path))
            return real_readlink(path, *a, **kw)

        monkeypatch.setattr(os, "readlink", readlink)
    try:
        if not kept:
            assert set(procs.cwds(ignore)) == ({os.getpid()} if pidctl.WINDOWS else {100, *RUNNER})
        elif scan != "runner+shell":
            with pytest.raises(OSError):
                procs.cwds(ignore)
        out = disk.clean(db, path=str(wt))
        if scan in ("unknown", "own-config"):   # it keeps any worktree, and the refusal names the process
            other = workspaces.create(db, str(repo), "other").workspace
            if scan == "own-config":   # the worker's branch lists it, committed and in its checkout
                Path(other.path, ".brindle").mkdir(exist_ok=True)
                Path(other.path, ".brindle", "config.json").write_text(json.dumps({"live_check_ignore": ["syncd"]}))
                sh("git add -f .brindle/config.json && git commit -qm ignore", other.path)
            with pytest.raises(workspaces.WorkspaceError) as refusal:
                workspaces.remove(db, other)
            assert "process syncd (pid 1354)" in str(refusal.value), refusal.value
            assert "add it to live_check_ignore if it never runs in your projects" in str(refusal.value)
    finally:
        if (fake / "200").exists():
            (fake / "200").chmod(0o755)

    assert (out["removed"] == []) == kept and wt.is_dir() == kept
    said = [r.getMessage() for r in caplog.records if r.name == "brindle.procs"]
    assert (logged is None and said == []) or any(logged in m for m in said), said
    assert "never-logged" not in caplog.text


def test_retention_caps_backups_archive_and_logs(brindle_home):
    home = config.brindle_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "brindle.db").write_text("live")
    for i in range(4):
        b = home / f"brindle.db.before-fix-{i}"
        b.write_text("old")
        os.utime(b, (1000 + i, 1000 + i))
    (home / "ollama.log").write_bytes(b"y" * (2 * disk.MB))
    (home / "hooks.log").write_text("small\n")
    old = home / "archive" / "transcripts" / "a1"
    new = home / "archive" / "transcripts" / "a2"
    for d, age in ((old, 40), (new, 1)):
        d.mkdir(parents=True)
        (d / "t.jsonl.gz").write_text("t")
        os.utime(d, (time.time() - age * DAY,) * 2)
    (home / "archive" / "brindle.jsonl").write_text("{}\n")
    _settings({"retention": {"log_mb": 1}})

    disk.retain()

    assert sorted(p.name for p in home.glob("brindle.db.before-*")) == [
        "brindle.db.before-fix-2", "brindle.db.before-fix-3"]
    assert (home / "brindle.db").read_text() == "live"
    assert (home / "ollama.log").stat().st_size == 0
    assert (home / "ollama.log.1").stat().st_size == 2 * disk.MB
    assert (home / "hooks.log").read_text() == "small\n"
    assert not old.exists() and new.is_dir() and (home / "archive" / "brindle.jsonl").is_file()


@pytest.mark.variant("security boundary (review blocker): log rotation never writes through a symlink or hard link into the database or a file outside brindle's home")
def test_log_rotation_never_follows_a_symlink_or_alias(brindle_home, tmp_path):
    home = config.brindle_home()
    home.mkdir(parents=True, exist_ok=True)
    database = home / "brindle.db"
    database.write_bytes(b"d" * (2 * disk.MB))
    (home / "hooks.log").symlink_to(database)
    os.link(database, home / "agent.log")
    outside = tmp_path / "theirs.txt"
    outside.write_text("theirs\n")
    (home / "ollama.log").write_bytes(b"y" * (2 * disk.MB))
    (home / "ollama.log.1").symlink_to(outside)
    _settings({"retention": {"log_mb": 1}})

    disk.retain()

    assert database.read_bytes() == b"d" * (2 * disk.MB)
    assert outside.read_text() == "theirs\n"
    rotated = home / "ollama.log.1"
    assert not rotated.is_symlink() and rotated.read_bytes() == b"y" * (2 * disk.MB)
    assert (home / "ollama.log").stat().st_size == 0


def test_archive_cap_trims_oldest_records_with_their_transcripts(brindle_home):
    archive = history.archive_dir()
    (archive / "transcripts").mkdir(parents=True)
    lines = []
    for i in range(4):
        tdir = archive / "transcripts" / f"a{i}"
        tdir.mkdir()
        (tdir / "t.jsonl.gz").write_bytes(b"t" * 300)
        lines.append(json.dumps({"ts": time.time() - (4 - i) * 60, "pad": "r" * 2000,
                                 "agents": [{"id": f"a{i}", "transcripts": [f"transcripts/a{i}/t.jsonl.gz"]}]}))
    (archive / "proj.jsonl").write_text("\n".join(lines) + "\n")
    os.chmod(archive / "proj.jsonl", 0o600)
    cap = 5000
    _settings({"retention": {"archive_gb": cap / disk.GB, "archive_days": 0}})

    disk.retain()

    kept = (archive / "proj.jsonl").read_text().splitlines()
    assert kept == lines[2:] and disk.size_of(archive) <= cap
    assert [d.name for d in sorted((archive / "transcripts").iterdir())] == ["a2", "a3"]
    if pidctl.WINDOWS:      # no mode bits to read there: the ACL names this user alone
        fd = os.open(archive / "proj.jsonl", os.O_RDONLY)
        try:
            private_file.check_file(fd)
        finally:
            os.close(fd)
    else:
        assert (archive / "proj.jsonl").stat().st_mode & 0o777 == 0o600


pytestmark_shared_cache = pytest.mark.skipif(
    sys.platform == "win32", reason="the cache mark launcher fixture uses a POSIX shell")


@pytest.fixture
def cache_mark_launcher(tmp_path, monkeypatch):
    # Exercise the real policy builder and process launch in runners that cannot nest Seatbelt.
    launcher = tmp_path / "seatbelt"
    launcher.write_text("#!/bin/sh\nshift 2\nexport CACHE_MARK_TEST_SANDBOXED=1\nexec \"$@\"\n")
    launcher.chmod(0o700)
    monkeypatch.setattr(spawn, "trusted_sandbox_launcher", lambda platform: (str(launcher), None))


def _shared_cache_command(root):
    script = root / "mark.py"
    script.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "target = os.environ['CARGO_TARGET_DIR']\n"
        "(Path(target) / (Path.cwd().name + '-mark-ran')).touch()\n"
        "assert os.environ.get('CACHE_MARK_TEST_SANDBOXED') == '1'\n"
        "assert 'CACHE_MARK_TEST_CREDENTIAL' not in os.environ\n"
        "messages = Path('artifacts.jsonl').read_text()\n"
        "print(messages.replace('@target@', target))\n"
        "sys.exit(int(Path('mark-status').read_text()) if Path('mark-status').exists() else 0)\n"
    )
    cfg = root / ".brindle" / "config.json"
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"cache_mark": [shlex.join([sys.executable, str(script)])]}))


def _shared_cache_messages(checkout, *messages):
    (checkout / "artifacts.jsonl").write_text("\n".join(json.dumps(m) for m in messages))


def _shared_cache_copy(profile, digest, binary="x"):
    fp = profile / ".fingerprint" / f"pkg-{digest}"
    files = [fp / "lib-x", fp / f"bin-{binary}", profile / "deps" / f"libpkg-{digest}.rlib",
             profile / "build" / f"pkg-{digest}" / "out" / "generated",
             profile / "incremental" / f"pkg-{digest}" / "query-cache.bin",
             profile / "examples" / f"example-{digest}.d"]
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("cached")
    return fp, files


@pytest.fixture
def shared_cache(db, tmp_path, cache_mark_launcher):
    from brindle import build_caches

    root, worktree = tmp_path / "repo", tmp_path / "worktree"
    root.mkdir()
    sh("git init -q && git commit -q --allow-empty -m base", root)
    sh(f"git worktree add -q --detach {worktree}", root)   # the sweep reads each checkout's commit
    _shared_cache_command(root)
    db.add_workspace(Workspace("ws1", str(root), "w", "worktree", "b", "main", str(worktree), None, "s", 50.0))
    db.add_workspace(Workspace("ws2", str(root), "missing", "worktree", "c", "main", str(tmp_path / "missing"),
                               None, "missing", 60.0))
    target = build_caches.cargo_target_dir(root)
    return root, worktree, target


@pytest.fixture
def windows_shared_cache(shared_cache, monkeypatch):
    from brindle import filelock

    _, _, target = shared_cache
    profile = target / "debug"
    monkeypatch.setattr(disk, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(disk, "_mark_cache", lambda *args: {profile: {"1111111111111111"}})
    if sys.platform != "win32":
        monkeypatch.setattr(filelock, "fcntl", None)
        monkeypatch.setattr(filelock, "_windows_call", lambda *args, **kwargs: 0)
    return target, profile


def test_shared_cache_windows_keeps_repo_while_cargo_holds_lock(db, windows_shared_cache, monkeypatch):
    from brindle import filelock

    target, profile = windows_shared_cache
    _, stale = _shared_cache_copy(profile, "0000000000000000")
    lock = profile / ".cargo-lock"
    lock.touch()
    with monkeypatch.context() as cargo, lock.open("r+b") as build:
        if sys.platform == "win32":
            filelock.acquire_cargo(build)
        else:
            # ERROR_LOCK_VIOLATION for Cargo's whole-file lock only: the sweep's own lock must be taken.
            cargo.setattr(filelock, "_windows_call", lambda *args, whole_file=False, **kwargs: 33 if whole_file else 0)
        disk.prune_caches(db, 0)
        assert all(p.exists() for p in stale)

    disk.prune_caches(db, disk.GB)
    assert target.is_dir() and not any(p.exists() for p in stale)


def test_shared_cache_windows_restores_a_copy_with_a_file_in_use(db, windows_shared_cache, monkeypatch):
    target, profile = windows_shared_cache
    _, held = _shared_cache_copy(profile, "0000000000000000")
    _, stale = _shared_cache_copy(profile, "2222222222222222")
    deep = Path(paths.extended(stale[4].parent)) / ("a" * 120) / ("b" * 120) / "output"
    deep.parent.mkdir(parents=True)
    deep.write_text("cached")
    with monkeypatch.context() as windows:
        _as_on_windows(windows, held=held[2])  # the build output has already been moved when deps is refused
        disk.prune_caches(db, 0)

    assert target.is_dir() and all(p.read_text() == "cached" for p in held)
    assert not any(p.exists() for p in [*stale, deep])
    assert not list(profile.glob(".brindle-sweep-*"))


@pytestmark_shared_cache
def test_shared_cache_sweeps_only_unmarked_copies_in_built_profiles(db, shared_cache, monkeypatch):
    monkeypatch.setenv("CACHE_MARK_TEST_CREDENTIAL", "daemon-only")
    root, worktree, target = shared_cache
    debug = target / "debug"
    triple = target / "x86_64-pc-windows-msvc" / "debug"
    old = "0000000000000000"
    fresh = "1111111111111111"
    generated = "2222222222222222"
    build_script = "3333333333333333"
    unhashed = "4444444444444444"
    simulated_executable = debug / "y"
    stale_fp, stale = _shared_cache_copy(debug, old)
    triple_fp, stale_triple = _shared_cache_copy(triple, old)
    orphan_hash = "5555555555555555"
    orphan_fp = debug / ".fingerprint" / f"pkg-{orphan_hash}"
    orphan = [debug / "deps" / f"libpkg-{orphan_hash}.rlib", debug / "build" / f"pkg-{orphan_hash}" / "out"]
    orphan[0].write_text("cached")
    orphan[1].parent.mkdir()
    orphan[1].write_text("generated")
    deps_only_hash = "6666666666666666"
    deps_only_fp = debug / ".fingerprint" / f"pkg-{deps_only_hash}"
    deps_only = debug / "deps" / f"libpkg-{deps_only_hash}.rlib"
    deps_only.write_text("cached")
    live = (_shared_cache_copy(debug, fresh)[1] + _shared_cache_copy(triple, generated)[1]
            + _shared_cache_copy(triple, build_script)[1] + _shared_cache_copy(debug, unhashed, binary="y")[1]
            + _shared_cache_copy(target / "aarch64-apple-darwin" / "debug", old)[1]
            + _shared_cache_copy(target / "release", old)[1])
    scratch = target / "tmp" / "staged"
    scratch.parent.mkdir()
    scratch.write_text("temporary")
    simulated_executable.touch()
    _shared_cache_messages(
        root,
        {"reason": "compiler-artifact", "fresh": True, "filenames": [f"@target@/debug/deps/libpkg-{fresh}.rlib"]},
        {"reason": "compiler-artifact", "filenames": ["@target@/debug/y"], "target": {"name": "y", "kind": ["bin"]}},
    )
    _shared_cache_messages(
        worktree,
        {"reason": "build-script-executed", "out_dir": f"@target@/x86_64-pc-windows-msvc/debug/build/pkg-{generated}/out"},
        {"reason": "compiler-artifact", "fresh": True,
         "filenames": [f"@target@/x86_64-pc-windows-msvc/debug/build/pkg-{build_script}/build-script-build"]},
    )
    expected = [{"path": str(fp), "size": sum(p.stat().st_size for p in files), "removed": True, "why": None}
                for fp, files in ((stale_fp, stale), (orphan_fp, orphan), (deps_only_fp, [deps_only]),
                                  (triple_fp, stale_triple))]
    expected = sorted([*expected, {"path": str(scratch.parent), "size": scratch.stat().st_size, "removed": True,
                                   "why": None}], key=lambda r: r["path"])

    assert sorted(disk.prune_caches(db, disk.GB, dry_run=True), key=lambda r: r["path"]) == expected
    assert all(p.exists() for p in stale + stale_triple + orphan + [deps_only, scratch])
    assert sorted(disk.prune_caches(db, disk.GB), key=lambda r: r["path"]) == expected
    assert not any(p.exists() for p in stale + stale_triple + orphan + [deps_only, scratch])
    assert target.joinpath("tmp").is_dir()
    assert all(p.exists() for p in live + [simulated_executable])


@pytestmark_shared_cache
def test_shared_cache_sweeps_cargo_1_100_copies_by_their_folder(db, shared_cache):
    # Cargo 1.100 keeps each copy in <profile>/build/<package>/<hash>/, with no .fingerprint/ or deps/.
    root, worktree, target = shared_cache
    build = target / "debug" / "build"

    def copy(package, digest, built):
        unit = build / package / (digest * 16)
        (unit / "fingerprint").mkdir(parents=True)
        (unit / "fingerprint" / "lib").write_text("fingerprint")
        (unit / "out").mkdir()
        (unit / "out" / built).write_text(f"built as {digest}")
        return unit

    lib, old_lib, script_run = copy("ring", "1", "libring.rlib"), copy("ring", "0", "libring.rlib"), copy("ring", "2", "x.o")
    script = copy("ring", "a", "build_script_build")   # named after its target, inside its copy's folder
    # A package whose name ends in what looks like the older layout's hash.
    app_name = "app-0123456789abcdef"
    # The mark builds app; another build (other features) then replaces the uplifted file.
    other_build, app, old_app = copy(app_name, "9", app_name), copy(app_name, "3", app_name), copy(app_name, "4", app_name)
    for built in (other_build, app):
        (built / "fingerprint" / f"bin-{app_name}").write_text("fingerprint")
    shutil.copy2(other_build / "out" / app_name, target / "debug" / app_name)   # cargo uplifts by copying
    (target / "debug" / "examples").mkdir()
    examples = {}   # examples, uplifted to examples/; one named like a library
    for name, digest, old in (("demo-0123456789abcdef", "5", "6"), ("libdemo-fedcba9876543210", "7", "8")):
        examples[name] = copy(app_name, digest, name), copy(app_name, old, name)
        shutil.copy2(examples[name][0] / "out" / name, target / "debug" / "examples" / name)
    messages = [
        *({"reason": "compiler-artifact", "filenames": [f"@target@/debug/examples/{name}"],
           "target": {"name": name, "kind": ["example"]}} for name in examples),
        {"reason": "compiler-artifact", "filenames": [f"@target@/debug/build/ring/{'1' * 16}/out/libring.rlib"]},
        {"reason": "build-script-executed", "out_dir": f"@target@/debug/build/ring/{'2' * 16}/out"},
        *[{"reason": "compiler-artifact", "filenames": [f"@target@/debug/build/ring/{'a' * 16}/out/build_script_build"],
           "target": {"name": "build-script-build", "kind": ["custom-build"]}}] * 2,
        # The binary is reported by its uplifted path alone.
        {"reason": "compiler-artifact", "filenames": [f"@target@/debug/{app_name}"],
         "target": {"name": app_name, "kind": ["bin"]}},
    ]
    for checkout in (root, worktree):
        _shared_cache_messages(checkout, *messages)

    disk.prune_caches(db, disk.GB)

    assert all(p.is_dir() for p in (lib, script_run, script, other_build, app)) and (target / "debug" / app_name).is_file()
    assert not old_lib.exists() and not old_app.exists()
    for name, (live, old) in examples.items():
        assert live.is_dir() and (target / "debug" / "examples" / name).is_file() and not old.exists(), name


@pytest.mark.parametrize("how", [pytest.param("a relative override, read from the build's own folder", marks=pytest.mark.variant(
                                     "a relative target read from the sweep's folder names no cache, so nothing is leased")),
                                 pytest.param("the cache is removed and rebuilt while leased", marks=pytest.mark.variant(
                                     "a lease inside the cache would go with it, and a new one could be taken")),
                                 pytest.param("the cache folder spelled in another case", marks=pytest.mark.variant(
                                     "a case alias on a case-insensitive volume names the same cache")),
                                 pytest.param("a link beside the cache leads to it", marks=[pytest.mark.skipif(
                                     sys.platform == "win32", reason="symlinks need privileges on Windows"),
                                     pytest.mark.variant("a link that sorts first must not name the cache")]),
                                 pytest.param("a junction beside the cache, on a Python with no junction test",
                                              marks=[pytest.mark.variant("3.11 Path has no junction test; lstat does"),
                                                     pytest.mark.skipif(sys.platform == "win32",
                                                                        reason="stands a symlink in for the junction")])])
def test_a_leased_cache_stays_out_of_the_sweeps_reach(db, tmp_path, monkeypatch, how):
    cache = disk.cache_top() / "repo-0123456789ab"
    (cache / "cargo-target").mkdir(parents=True)
    if how.startswith(("a link beside", "a junction")):
        link = cache.parent / "current"
        link.symlink_to(cache)
        listed = Path.iterdir
        # Listed first, as a directory listing may.
        monkeypatch.setattr(Path, "iterdir", lambda p: iter(sorted(listed(p), key=lambda e: e != link)))
    if how.startswith("a junction"):
        # As Windows shows a junction to Python 3.11: a directory with the reparse-point
        # attribute, no symlink mode, and no Path test that knows it.
        monkeypatch.setattr(Path, "is_symlink", lambda p: False)
        monkeypatch.delattr(Path, "is_junction", raising=False)
        lstat = os.lstat
        junction = types.SimpleNamespace(st_mode=stat.S_IFDIR | 0o755,
                                         st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        monkeypatch.setattr(os, "lstat", lambda p, *a, **k: junction if Path(p) == link else lstat(p, *a, **k))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    target = (os.path.relpath(cache / "cargo-target", checkout) if how.startswith("a relative")
              else str(cache / "cargo-target"))
    if how.endswith("another case"):
        target = str(cache.parent.with_name(cache.parent.name.upper()) / cache.name / "cargo-target")
        if not os.path.isdir(target):
            pytest.skip("the volume tells case apart")
    with build_caches.in_use({"CARGO_TARGET_DIR": target}, checkout):
        if how.startswith("the cache is removed"):
            shutil.rmtree(cache)
            (cache / "cargo-target").mkdir(parents=True)
        with disk._cargo_locks(cache) as locked:
            assert locked is None


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs a file its owner can't read")
def test_uplifted_binary_keeps_every_copy_it_could_not_compare(tmp_path):
    profile = tmp_path / "debug"
    for digest, marker in (("a", True), ("b", False)):
        unit = profile / "build" / "app" / (digest * 16)
        (unit / "fingerprint").mkdir(parents=True)
        if marker:
            (unit / "fingerprint" / "bin-app").write_text("fingerprint")
        (unit / "out").mkdir()
        (unit / "out" / "app").write_text("built")
    uplifted = profile / "app"
    uplifted.write_text("built")
    uplifted.chmod(0)
    try:
        assert disk._uplifted_units(profile, str(uplifted), "bin-app") == {"a" * 16, "b" * 16}
    finally:
        uplifted.chmod(0o644)


@pytestmark_shared_cache
@pytest.mark.parametrize("state", [pytest.param("ready in the pool", marks=pytest.mark.variant(
    "a ready pooled checkout is in pool_entries, apart from the claims")), pytest.param(
    "claimed, its workspace not yet registered",
    marks=pytest.mark.variant("a claimed checkout is in neither the pool nor the workspaces"))])
def test_shared_cache_keeps_the_copy_a_pooled_checkout_uses(db, shared_cache, tmp_path, state):
    from brindle.db import PoolEntry

    root, worktree, target = shared_cache
    pooled = tmp_path / "pooled"
    sh(f"git worktree add -q --detach {pooled}", root)
    db.add_pool_entry(PoolEntry(str(pooled), str(root), "main", "sha", "pool/1", "fp", None, 1, 50.0))
    if state.startswith("claimed"):
        assert db.take_pool_entry(str(root), "main") is not None
    _, live = _shared_cache_copy(target / "debug", "1111111111111111")
    _, pooled_only = _shared_cache_copy(target / "debug", "2222222222222222")   # another dependency version
    message = {"reason": "compiler-artifact", "filenames": ["@target@/debug/deps/libpkg-1111111111111111.rlib"]}
    for checkout in (root, worktree):
        _shared_cache_messages(checkout, message)
    _shared_cache_messages(pooled, {"reason": "compiler-artifact",
                                    "filenames": ["@target@/debug/deps/libpkg-2222222222222222.rlib"]})

    disk.prune_caches(db, disk.GB)

    assert all(p.exists() for p in live + pooled_only)


@pytestmark_shared_cache
@pytest.mark.parametrize("failure", ["exit 1", "time limit"])
def test_shared_cache_failed_mark_keeps_the_repo_even_over_cap(db, shared_cache, monkeypatch, caplog, failure):
    root, worktree, target = shared_cache
    _, live = _shared_cache_copy(target / "debug", "1111111111111111")
    _, stale = _shared_cache_copy(target / "debug", "0000000000000000")
    message = {"reason": "compiler-artifact", "filenames": ["@target@/debug/deps/libpkg-1111111111111111.rlib"]}
    _shared_cache_messages(root, message)
    _shared_cache_messages(worktree, message)
    (worktree / "mark-status").write_text("1")
    if failure == "time limit":
        def expired(argv, **kwargs):
            # Its message holds the whole sandboxed command, credential paths included.
            raise subprocess.TimeoutExpired([*argv, "/secret/credentials-never-logged"], 1)

        monkeypatch.setattr(spawn, "action", expired)

    with caplog.at_level(logging.INFO, logger="brindle"):
        disk.prune_caches(db, 0)

    assert all(p.exists() for p in live + stale)
    assert "never-logged" not in caplog.text


@pytestmark_shared_cache
@pytest.mark.parametrize("profile, manifest, opted_out", [
    pytest.param("release", True, False, id="no test profile built"),
    pytest.param("debug", False, False, id="no root Cargo.toml",
                 marks=pytest.mark.variant("a nested crate's failed mark must not exempt the cache from the cap")),
    pytest.param("debug", True, True, id="the repo stopped sharing its target"),
    pytest.param("debug", True, "override", id="an override sends every repo's builds here",
                 marks=pytest.mark.variant("one repo's mark can't vouch for copies other repos build in a shared target")),
])
def test_shared_cache_default_mark_builds_nothing_when_it_has_nothing_to_mark(db, shared_cache, monkeypatch,
                                                                             profile, manifest, opted_out):
    root, worktree, target = shared_cache
    (root / ".brindle" / "config.json").unlink()
    if opted_out == "override":   # one repo's mark can't vouch for the copies other repos build here
        monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    elif opted_out:
        (root / ".brindle" / "config.json").write_text('{"shared_cargo_target": false}')
    if manifest:
        (root / "Cargo.toml").write_text("[workspace]\n")
    _shared_cache_copy(target / profile, "0000000000000000")

    def build(*args, **kwargs):
        raise AssertionError("the mark would build the test profile")

    monkeypatch.setattr(spawn, "action", build)

    disk.prune_caches(db, 0)

    assert not target.exists()


@pytestmark_shared_cache
@pytest.mark.parametrize("args, accepted", [
    pytest.param(["--caches"], True, id="retention disables the cap"),
    pytest.param(["--caches", "--to", "-1"], False, id="a negative --to",
                 marks=pytest.mark.variant("a negative cap is never met, so it would wipe every target")),
    pytest.param(["--to", "5"], False, id="--to without --caches",
                 marks=pytest.mark.variant("--to alone must not fall through to the whole cleanup")),
])
def test_clean_caches_keeps_targets_without_a_usable_cap(db, shared_cache, args, accepted):
    root, worktree, target = shared_cache
    (root / ".brindle" / "config.json").unlink()
    _shared_cache_copy(target / "release", "0000000000000000")
    _settings({"retention": {"cache_gb": 0}})

    result = CliRunner().invoke(app, ["clean", *args])

    assert (result.exit_code == 0) == accepted, result.output
    assert target.is_dir()


def test_shared_cache_windows_uses_only_the_cap_when_confinement_is_unavailable(db, shared_cache, monkeypatch):
    from brindle import build_caches, filelock, trash

    root, _, target = shared_cache
    profile = target / "debug"
    _, stale = _shared_cache_copy(profile, "0000000000000000")
    lock = profile / ".cargo-lock"
    lock.touch()
    deep = Path(paths.extended(stale[4].parent)) / ("a" * 120) / ("b" * 120) / "output"
    deep.parent.mkdir(parents=True)
    deep.write_text("cached")
    monkeypatch.setattr(disk, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(spawn, "trusted_sandbox_launcher", lambda platform: (None, "unavailable"))

    def unconfined(*args, **kwargs):
        raise AssertionError("the mark would run without confinement")

    monkeypatch.setattr(spawn, "action", unconfined)
    disk.prune_caches(db, disk.GB)
    assert all(p.exists() for p in stale)

    with monkeypatch.context() as windows:
        _as_on_windows(windows, held=stale[2])
        disk.prune_caches(db, 0)
        assert all(p.exists() for p in stale)

    newer_root = root.parent / "newer"
    (newer_root / ".git").mkdir(parents=True)
    db.conn.execute("INSERT INTO history (repo_root, ts, kind) VALUES (?, ?, 'merge')", (str(newer_root), 100.0))
    db.conn.commit()
    newer_target = build_caches.cargo_target_dir(newer_root)
    _, newer_files = _shared_cache_copy(newer_target / "debug", "2222222222222222")
    (newer_target / "debug" / ".cargo-lock").touch()

    if sys.platform != "win32":
        rename = os.rename

        def refuse_open_lock(source, dest):
            # Model NTFS refusing a directory rename while our own lock is open.
            with (Path(source) / "debug" / ".cargo-lock").open("rb") as probe:
                filelock.acquire_cargo(probe)
            rename(source, dest)

        monkeypatch.setattr(os, "rename", refuse_open_lock)

    removed_file = stale[0]
    cap = disk.size_of(paths.extended(disk.cache_top())) - removed_file.stat().st_size
    rmtree = trash.rmtree

    def partially_delete(path):
        if Path(path).parent == Path(paths.extended(target.parent)):
            (Path(path) / removed_file.relative_to(target)).unlink()
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        rmtree(path)

    with monkeypatch.context() as windows:
        windows.setattr(trash, "rmtree", partially_delete)
        evictions = disk.prune_caches(db, cap)
    assert all(p.exists() for p in newer_files)
    [eviction] = evictions
    assert not eviction["removed"]
    [old] = target.parent.glob("cargo-target.old-*")
    assert not target.exists()
    old_deep = Path(paths.extended(old)) / deep.relative_to(paths.extended(target))
    assert old_deep.read_text() == "cached"

    with (old / "debug" / ".cargo-lock").open("r+b") as build:
        filelock.acquire_cargo(build)
        # The preview takes the same checks as the run: a held set-aside target isn't listed.
        assert str(old) not in [r["path"] for r in disk.prune_caches(db, disk.GB, dry_run=True)]
        disk.prune_caches(db, disk.GB)
        assert old_deep.exists()

    disk.prune_caches(db, disk.GB)
    assert not list(target.parent.glob("cargo-target.old-*"))


@pytestmark_shared_cache
@pytest.mark.variant("a lock that appears after the locks were taken must stop the copy sweep, as it does a rename")
@pytest.mark.parametrize("change", [
    "a build starts in a new profile",
    pytest.param("its profile is replaced while manifests are read",
                 marks=pytest.mark.skipif(sys.platform == "win32", reason="holds the lock with flock")),
    pytest.param("a background job starts while manifests are read",
                 marks=pytest.mark.skipif(sys.platform == "win32", reason="holds the lock with flock")),
])
def test_shared_cache_keeps_copies_if_a_build_starts_in_a_new_profile_during_the_sweep(db, shared_cache,
                                                                                      monkeypatch, tmp_path, change):
    root, worktree, target = shared_cache
    _, stale = _shared_cache_copy(target / "debug", "0000000000000000")
    (target / "debug" / ".cargo-lock").touch()
    message = {"reason": "compiler-artifact", "filenames": ["@target@/debug/deps/libpkg-1111111111111111.rlib"]}
    for checkout in (root, worktree):
        _shared_cache_messages(checkout, message)
    rebuilt = []
    if change == "a build starts in a new profile":
        size_of = disk.size_of

        def sizing(path):
            (target / "release").mkdir(exist_ok=True)
            (target / "release" / ".cargo-lock").touch()
            return size_of(path)

        monkeypatch.setattr(disk, "size_of", sizing)
    else:
        if sys.platform != "win32":   # skipped there (pytestmark_shared_cache): no fcntl
            import fcntl

        manifests = disk._manifests

        def reading(checkouts):
            lock = target / "debug" / ".cargo-lock"
            with open(lock, "rb") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f, fcntl.LOCK_UN)
                except BlockingIOError:   # the sweep holds it: a build or a job starts now
                    if not rebuilt and change.startswith("a background job"):
                        from brindle import jobs

                        db.add_agent(Agent("w1", "ws1", "developer", "claude", None, "assign", "idle", "%1", None, 1))
                        rebuilt.append(db.add_job(jobs.Job(
                            id="job", owner_agent_id="w1", workspace_id="ws1", repo_root=str(root),
                            request_key="request", command_key="command", command_display="cargo test",
                            cwd=".", created_at=1, lifecycle="running")))
                    elif not rebuilt:
                        (target / "debug").rename(tmp_path / "replaced-profile")
                        _shared_cache_copy(target / "debug", "0000000000000000")
                        lock.touch()
                        rebuilt.append(open(lock, "rb"))
                        fcntl.flock(rebuilt[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
            return manifests(checkouts)

        monkeypatch.setattr(disk, "_manifests", reading)

    disk.prune_caches(db, disk.GB)
    for f in rebuilt:
        if hasattr(f, "close"):
            f.close()

    assert all(p.exists() for p in stale)
    assert rebuilt or change == "a build starts in a new profile"


@pytestmark_shared_cache
@pytest.mark.variant("the cap and its preview must each see a lock that appears in a new profile")
def test_cap_keeps_a_target_where_a_build_starts_in_a_new_profile_and_so_does_its_preview(db, shared_cache,
                                                                                        monkeypatch):
    root, worktree, target = shared_cache
    (root / ".brindle" / "config.json").unlink()
    _shared_cache_copy(target / "release", "0000000000000000")
    size_of = disk.size_of

    builds = []

    def sizing(path):
        if Path(path) == target:   # each run sees a build start in a profile new to it
            builds.append(target / f"profile-{len(builds)}")
            builds[-1].mkdir()
            (builds[-1] / ".cargo-lock").touch()
        return size_of(path)

    monkeypatch.setattr(disk, "size_of", sizing)

    preview = disk.prune_caches(db, 0, dry_run=True)
    disk.prune_caches(db, 0)

    assert str(target) not in [r["path"] for r in preview]
    assert target.is_dir()


@pytestmark_shared_cache
@pytest.mark.parametrize("meanwhile", [
    # Cargo lets its lock go while tests run, with every agent idle.
    pytest.param(lambda: gates.marker("checks-running", "ws1"), id="checks run in a workspace",
                 marks=pytest.mark.variant("checks running with every agent idle must keep the cache")),
    pytest.param(lambda: filelock.locked(disk.cache_top() / disk._SWEEP_LOCK), id="another sweep is running",
                 marks=pytest.mark.variant("two sweeps at once must not each wipe a target for one excess")),
])
def test_cap_keeps_a_target_while_checks_or_another_sweep_run(db, shared_cache, meanwhile):
    root, worktree, target = shared_cache
    (root / ".brindle" / "config.json").unlink()
    _shared_cache_copy(target / "release", "0000000000000000")
    db.add_agent(Agent("w1", "ws1", "developer", "claude", None, "assign", "idle", "%1", None, 50.0))

    with meanwhile():
        disk.prune_caches(db, 0)

    assert target.is_dir()


@pytestmark_shared_cache
def test_set_aside_target_stays_if_an_agent_starts_while_it_is_sized(db, shared_cache, monkeypatch):
    root, worktree, target = shared_cache
    (root / ".brindle" / "config.json").unlink()
    old = target.with_name(f"{target.name}{disk._OLD}5")
    _shared_cache_copy(old / "release", "0000000000000000")
    size_of = disk.size_of

    def sizing(path):
        if Path(path) == old:
            db.add_agent(Agent("w1", "ws1", "developer", "claude", None, "assign", "starting", "%1", None, 50.0))
        return size_of(path)

    monkeypatch.setattr(disk, "size_of", sizing)

    disk.prune_caches(db, disk.GB)

    assert old.is_dir()


@pytestmark_shared_cache
def test_cache_sweep_finishes_an_unknown_repos_interrupted_removal_unless_a_build_holds_it(db):
    staged = disk.cache_top() / "gone-0123456789ab.old-5"
    (staged / "cargo-target" / "debug").mkdir(parents=True)
    (staged / "cargo-target" / "app").write_text("set aside")
    from brindle import filelock

    lock = staged / "cargo-target" / "debug" / ".cargo-lock"
    lock.touch()

    with lock.open("rb") as build:
        filelock.acquire_cargo(build)
        disk.prune_caches(db, disk.GB)
        assert staged.exists()
    disk.prune_caches(db, disk.GB)

    assert not staged.exists()


@pytestmark_shared_cache
@pytest.mark.parametrize("meanwhile", [
    pytest.param("an agent starts", marks=pytest.mark.variant(
        "an agent that starts while the mark builds must stop the copy sweep")),
    pytest.param("the marked checkout switches branch", marks=pytest.mark.variant(
        "a checkout whose manifests change after its mark may use copies it didn't mark")),
    pytest.param("the marked checkout moves to a commit changing a member crate", marks=pytest.mark.variant(
        "a member crate's manifest can change a checkout's copies with the root manifests untouched")),
    pytest.param("a checkout switches branch for its own mark and back", marks=pytest.mark.variant(
        "a round trip between snapshots is caught only around the checkout's own mark")),
    pytest.param("GIT_DIR names the main checkout as a linked one moves to a commit changing a member crate",
                 marks=pytest.mark.variant("an override makes every checkout report the main checkout's commit")),
])
def test_shared_cache_keeps_copies_if_things_change_during_the_mark(db, shared_cache, monkeypatch, meanwhile):
    root, worktree, target = shared_cache
    _, stale = _shared_cache_copy(target / "debug", "0000000000000000")
    message = {"reason": "compiler-artifact", "filenames": ["@target@/debug/deps/libpkg-1111111111111111.rlib"]}
    _shared_cache_messages(root, message)
    _shared_cache_messages(worktree, message)
    (root / "Cargo.lock").write_text("version = 3\n")
    (worktree / "Cargo.lock").write_text("version = 3\n")
    before = (worktree / "Cargo.lock").stat()
    if meanwhile.startswith("GIT_DIR"):
        monkeypatch.setenv("GIT_DIR", str(root / ".git"))
    elif meanwhile.endswith("member crate"):
        sh("git add -A && git commit -qm base", root)
    action = spawn.action

    def mark(*args, **kwargs):
        result = action(*args, **kwargs)
        if meanwhile.startswith("GIT_DIR"):
            if kwargs["cwd"] == worktree:   # after its mark, the linked checkout turns a dependency feature on
                monkeypatch.delenv("GIT_DIR")
                (worktree / "crates" / "foo").mkdir(parents=True)
                (worktree / "crates" / "foo" / "Cargo.toml").write_text("[dependencies]\nlog = { features = ['std'] }\n")
                sh("git add -A && git commit -qm feature", worktree)
                monkeypatch.setenv("GIT_DIR", str(root / ".git"))
        elif meanwhile.endswith("and back"):
            if kwargs["cwd"] == root:   # while the main checkout builds, the worktree moves to another branch
                (worktree / "Cargo.lock").write_text("version = 4\n")
            else:   # and back once its own mark has run: as it was when the sweep began
                (worktree / "Cargo.lock").write_text("version = 3\n")
                os.utime(worktree / "Cargo.lock", ns=(before.st_atime_ns, before.st_mtime_ns))
        elif kwargs["cwd"] == worktree:   # the main checkout was marked first
            if meanwhile == "an agent starts":
                db.add_agent(Agent("w1", "ws1", "developer", "claude", None, "assign", "starting", "%1", None, 50.0))
            elif meanwhile.endswith("member crate"):   # a dependency feature on: an existing copy goes live
                (root / "crates" / "foo").mkdir(parents=True)
                (root / "crates" / "foo" / "Cargo.toml").write_text("[dependencies]\nlog = { features = ['std'] }\n")
                sh("git add -A && git commit -qm feature", root)
            else:   # to a branch on another dependency version, whose copy the sweep must not take
                (root / "Cargo.lock").write_text("version = 3\n# another dependency version\n")
        return result

    monkeypatch.setattr(spawn, "action", mark)

    disk.prune_caches(db, disk.GB)   # under the cap: only the copy sweep could take them

    assert all(p.exists() for p in stale)


@pytestmark_shared_cache
def test_shared_cache_is_swept_daily_from_hourly_cleanup(db, shared_cache, monkeypatch):
    from brindle import worktree_cleanup

    root, worktree, target = shared_cache
    message = {"reason": "compiler-artifact", "filenames": ["@target@/debug/deps/libpkg-1111111111111111.rlib"]}
    for checkout in (root, worktree):
        _shared_cache_messages(checkout, message)
    monkeypatch.setattr(disk, "retain", lambda: None)
    monkeypatch.setattr(disk, "sweep_merged", lambda *a: None)
    monkeypatch.setattr(worktree_cleanup, "sweep", lambda *a: None)

    def hourly(at):
        monkeypatch.setattr(disk, "_cache_sweep", None)
        disk.now_and_then(db, at)
        if disk._cache_sweep is not None:
            disk._cache_sweep.join()

    _, first = _shared_cache_copy(target / "debug", "0000000000000000")
    now = time.time()
    hourly(now)
    assert not any(p.exists() for p in first)

    _, next_copy = _shared_cache_copy(target / "debug", "0000000000000000")
    hourly(now + disk.RETAIN_EVERY + 1)
    assert all(p.exists() for p in next_copy)
    hourly(now + DAY + 1)
    assert not any(p.exists() for p in next_copy)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows'")
@pytest.mark.variant("is_symlink misses a Windows junction; the sweep must not follow one out of the cache")
def test_cache_sweep_never_follows_a_junction_out_of_the_cache(db, tmp_path):
    import _winapi

    outside = tmp_path / "elsewhere"
    (outside / "cargo-target").mkdir(parents=True)
    (outside / "cargo-target" / "keep").write_text("not brindle's")
    disk.cache_top().mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(outside), str(disk.cache_top() / "gone-0123456789ab"))

    disk.prune_caches(db, 0)

    assert (outside / "cargo-target" / "keep").is_file()


def test_cache_sweep_runs_off_the_caller_and_never_twice_at_once(db, monkeypatch):
    started, release = threading.Event(), threading.Event()
    runs = []

    def blocked_mark(own):
        runs.append(own)
        started.set()
        release.wait()

    monkeypatch.setattr(disk, "trim_caches", blocked_mark)

    first = disk.trim_caches_in_background(db)
    started.wait()
    second = disk.trim_caches_in_background(db)
    release.set()
    first.join()

    assert second is None and len(runs) == 1 and runs[0] is not db


@pytest.mark.skipif(sys.platform == "win32", reason="the cache mark launcher fixture uses a POSIX shell")
@pytest.mark.parametrize("guard, agent, kept", [
    pytest.param(None, None, False,
                 marks=pytest.mark.variant("the cap wipes the least recently used target first, not the recent one")),
    pytest.param("a build holds .cargo-lock", None, True,
                 marks=pytest.mark.variant("the cap path skips a target whose cargo lock is held")),
    pytest.param("a build holds .cargo-build-lock", None, True,
                 marks=pytest.mark.variant("cargo 1.100's build lock must keep the target too")),
    pytest.param("a build holds .cargo-artifact-lock", None, True,
                 marks=pytest.mark.variant("cargo 1.100's artifact lock must keep the target too")),
    pytest.param("a worker is at work in its repo", "processing", True,
                 marks=pytest.mark.variant("an agent at work keeps its repo's target from the cap wipe")),
    pytest.param("an idle supervisor doesn't keep it", "idle", False,
                 marks=pytest.mark.variant("an idle agent must not block the cap wipe forever")),
    pytest.param("CARGO_TARGET_DIR sends another repo's work to it", None, True),
    pytest.param("an override's build holds its lock deep in the cache", None, True,
                 marks=pytest.mark.variant("a lock below the usual scan depth must still keep the target")),
    # Set up in another process, perhaps under an override the sweep doesn't share.
    pytest.param("setup or a check holds its lease between commands", None, True,
                 marks=pytest.mark.variant("the cap wipe, not just the lock step, must respect a held lease")),
    pytest.param("a background job runs in its repo", "idle", True,
                 marks=pytest.mark.variant("the cap wipe, not just the copy sweep, must wait for a running job")),
    pytest.param("a profile is replaced and rebuilt while it is sized", None, True,
                 marks=pytest.mark.variant("a lock at the same path in a new profile isn't the one the sweep holds")),
    pytest.param("a cargo clean frees space once the cache is sized", None, True,
                 marks=pytest.mark.variant("space freed after the cache was sized must not make the cap wipe a second target")),
])
def test_shared_caches_are_pruned_to_the_cap_dead_repo_first_then_least_recently_used(
        db, tmp_path, monkeypatch, guard, agent, kept, cache_mark_launcher):
    """Three caches of 8 KB, a cap of 12 KB: the unknown repo's goes whole, then
    the least recently used repo's cargo target, unless a build holds it or an
    agent is at work in that repo, in which case the next one goes instead."""
    import fcntl

    from brindle import build_caches

    def cache(root: Path, last_used: float | None) -> Path:
        root.mkdir(parents=True)
        sh("git init -q && git commit -q --allow-empty -m base", root)
        if last_used is not None:
            db.conn.execute("INSERT INTO history (repo_root, ts, kind) VALUES (?, ?, 'merge')", (str(root), last_used))
        target = build_caches.repo_cache_dir(root) / "cargo-target"
        (target / "debug").mkdir(parents=True)
        if last_used is not None:
            _shared_cache_command(root)
            _shared_cache_messages(root, {"reason": "compiler-artifact",
                                         "filenames": ["@target@/debug/deps/libpkg-1111111111111111.rlib"]})
        (target / "debug" / "app").write_bytes(b"x" * 8192)
        cross = target / "x86_64-pc-windows-msvc" / "debug"
        cross.mkdir(parents=True)
        for lock in (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock"):
            (cross / lock).touch()
        (target.parent / "graphify-out").mkdir()
        return target

    gone, old, recent = cache(tmp_path / "gone", None), cache(tmp_path / "old", 100.0), cache(tmp_path / "new", 200.0)
    db.conn.commit()
    if agent:
        db.add_workspace(Workspace("ws1", str(tmp_path / "old"), "w", "worktree", "b", "main", str(tmp_path / "wt"),
                                   None, "s", 50.0))
        db.add_agent(Agent("w1", "ws1", "developer", "claude", None, "assign", agent, "%1", None, 50.0))
    if guard == "a background job runs in its repo":
        from brindle import jobs

        db.add_job(jobs.Job(id="job", owner_agent_id="w1", workspace_id="ws1", repo_root=str(tmp_path / "old"),
                            request_key="request", command_key="command", command_display="cargo test", cwd=".",
                            created_at=1, lifecycle="running"))
    deep = None
    if guard and guard.startswith("an override's build"):
        target = old / "team" / "build"   # the override's target, four folders below the cache
        monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
        (target / "debug").mkdir(parents=True)
        (target / "debug" / ".cargo-lock").touch()
        deep = open(target / "debug" / ".cargo-lock", "rb")
        fcntl.flock(deep, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if guard and guard.startswith("CARGO_TARGET_DIR"):
        monkeypatch.setenv("CARGO_TARGET_DIR", str(old))   # brindle started with an override: every build goes there
        db.add_workspace(Workspace("ws2", str(tmp_path / "new"), "w", "worktree", "b", "main", str(tmp_path / "wt2"),
                                   None, "s", 50.0))
        db.add_agent(Agent("w2", "ws2", "developer", "claude", None, "assign", "processing", "%2", None, 50.0))
    _settings({"retention": {"cache_gb": 12000 / disk.GB}})
    unrelated = disk.cache_top() / "notes"
    unrelated.mkdir()
    if guard and guard.startswith("a cargo clean"):
        size_of, top = disk.size_of, disk.cache_top().resolve()

        def sized(path):
            size = size_of(path)
            if Path(path).resolve() == top and (old / "debug" / "app").exists():
                (old / "debug" / "app").unlink()   # the clean finishes just after the cache was sized
            return size

        monkeypatch.setattr(disk, "size_of", sized)
    rebuilt = []
    if guard and guard.startswith("a profile is replaced"):
        size_of = disk.size_of

        def swept_holds_it(lock):
            with open(lock, "rb") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(f, fcntl.LOCK_UN)
                return False

        def sized(path):
            cross = old / "x86_64-pc-windows-msvc" / "debug"
            if Path(path).resolve() == old.resolve() and not rebuilt and swept_holds_it(cross / ".cargo-lock"):
                # Under the cap's locks, the profile is moved aside and rebuilt; the new build holds its lock.
                cross.rename(tmp_path / "replaced-profile")
                cross.mkdir()
                for lock in (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock"):
                    (cross / lock).touch()
                rebuilt.append(open(cross / ".cargo-lock", "rb"))
                fcntl.flock(rebuilt[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
            return size_of(path)

        monkeypatch.setattr(disk, "size_of", sized)
    held = guard.removeprefix("a build holds ") if guard and guard.startswith("a build holds ") else ".cargo-lock"
    lease = (build_caches.in_use({"CARGO_TARGET_DIR": str(old)}, tmp_path) if guard and guard.startswith("setup")
             else contextlib.nullcontext())
    with open(old / "x86_64-pc-windows-msvc" / "debug" / held, "rb") as build, lease:
        if guard and guard.startswith("a build holds "):
            fcntl.flock(build, fcntl.LOCK_EX | fcntl.LOCK_NB)
        disk.trim_caches(db)
    if deep:
        deep.close()
    assert rebuilt or not guard or not guard.startswith("a profile is replaced")
    for f in rebuilt:
        f.close()

    assert not gone.parent.exists() and unrelated.is_dir()
    assert (old.exists(), recent.exists()) == (kept, not kept or guard.startswith(("a cargo clean", "CARGO_TARGET_DIR")))
    assert not (old / "old-mark-ran").exists() or guard.startswith(("a cargo clean", "a profile is replaced",
                                                                     "CARGO_TARGET_DIR"))
    assert old.parent.joinpath("graphify-out").is_dir() and recent.parent.joinpath("graphify-out").is_dir()
    assert not list(disk.cache_top().glob(f"**/*{disk._OLD}*"))


def test_setup_waits_for_disk_unless_overridden(db, repo, monkeypatch):
    (repo / ".brindle").mkdir()
    # Setup runs in cmd.exe on Windows, which has no `touch`.
    make = "type nul > built" if pidctl.WINDOWS else "touch built"
    (repo / ".brindle" / "config.json").write_text(json.dumps({"setup": [make]}))
    sh("git add -A && git commit -qm setup", repo)
    monkeypatch.setattr(disk, "free_bytes", lambda path: 3 * disk.GB)

    created = workspaces.create(db, str(repo), "lowdisk")

    ws = created.workspace
    assert not created.setup.ok and created.setup.waiting.startswith("waiting for disk")
    assert not Path(ws.path, "built").exists()
    monkeypatch.chdir(ws.path)
    held = CliRunner().invoke(app, ["setup"])
    assert held.exit_code == 1 and "waiting for disk" in held.output and "--anyway" in held.output
    assert not Path(ws.path, "built").exists()
    forced = CliRunner().invoke(app, ["setup", "--anyway"])
    assert forced.exit_code == 0, forced.output
    assert Path(ws.path, "built").is_file()


@pytest.mark.parametrize("held", [
    pytest.param(lambda repo: agents.admission("developer", str(repo)), marks=pytest.mark.variant("Worker admission honors disk pressure")),
    lambda repo: spawn.check_no_room(str(repo)),
])
def test_low_free_disk_holds_a_launch(repo, monkeypatch, held):
    monkeypatch.setattr(disk, "free_bytes", lambda path: 3 * disk.GB)

    why = held(repo)

    assert why is not None and why.startswith("waiting for disk: 3.0 GB free")
    assert tasks.room_wait(str(repo)) == why


@pytest.mark.slow("end-to-end clean/doctor CLI workflow uses real Git worktrees and verifies archived branch tips")
def test_clean_lists_then_removes_merged_and_archives_stale_branches(db, repo, monkeypatch):
    wt = _worktree(repo, "feat", merge="merge")
    when = f"{int(time.time() - 30 * DAY)} +0000"
    (repo / "idea.txt").write_text("an idea main doesn't have\n")
    sh(f"git checkout -q -b old-idea && git add idea.txt && GIT_AUTHOR_DATE='{when}' "
       f"GIT_COMMITTER_DATE='{when}' git commit -qm idea && git checkout -q main", repo)
    tip = sh("git rev-parse old-idea", repo).strip()
    assert not disk.merged(str(repo), "old-idea", "main")
    monkeypatch.chdir(repo)
    runner = CliRunner()

    dry = runner.invoke(app, ["clean", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "old-idea" in dry.output and str(wt) in dry.output
    assert wt.is_dir() and sh("git branch --list old-idea", repo).strip() == "old-idea"
    report = {c.name: c.detail for c in doctor.disk_checks(str(repo))}
    assert "old-idea" in report["dead branches"] and str(wt) in report["merged worktrees"]
    sh("git worktree add -q ../noise -b noise", repo)   # not made by brindle: never removed

    plain = runner.invoke(app, ["clean"])
    declined = runner.invoke(app, ["clean", "--branches"], input="n\n")

    assert plain.exit_code == declined.exit_code == 0, plain.output + declined.output
    assert not wt.exists() and _archived(repo, "feat")
    assert sh("git rev-parse old-idea", repo).strip() == tip
    assert git.run(["rev-parse", "--verify", "--quiet", f"{disk.ARCHIVE_REF}old-idea"], repo,
                   check=False).returncode != 0

    done = runner.invoke(app, ["clean", "--branches", "--yes"])

    assert done.exit_code == 0, done.output
    assert sh("git branch --list old-idea", repo).strip() == ""
    assert _archived(repo, "old-idea") == tip
    assert "noise" in sh("git branch --list noise", repo)


def test_a_branch_that_moves_before_deletion_is_kept(db, repo, old_worktree, monkeypatch):
    wt = old_worktree("stalled")
    removing = git.remove_worktree

    def commit_during_teardown(root, path, force=False):
        (Path(path) / "late.txt").write_text("late\n")
        sh("git add late.txt && git commit -qm late", Path(path))
        removing(root, path, force)

    monkeypatch.setattr(git, "remove_worktree", commit_during_teardown)

    [out] = disk.clean(db, path=str(wt))["removed"]

    assert not wt.exists() and out["archived"] is None
    assert sh("git log -1 --format=%s stalled", repo) == "late"
    when = f"{int(time.time() - 30 * DAY)} +0000"
    sh(f"git checkout -q -b old && echo o > o.txt && git add o.txt && GIT_AUTHOR_DATE='{when}' "
       f"GIT_COMMITTER_DATE='{when}' git commit -qm old && git checkout -q main", repo)
    [listed] = [b for b in disk.dead_branches(db, str(repo)) if b.name == "old"]
    sh("git checkout -q old && echo n > n.txt && git add n.txt && git commit -qm newer"
       " && git checkout -q main", repo)

    with pytest.raises(git.GitError):
        disk.delete_branch(db, str(repo), listed)

    assert sh("git log -1 --format=%s old", repo) == "newer"
    assert git.run(["rev-parse", "--verify", "--quiet", f"{disk.ARCHIVE_REF}old"], repo,
                   check=False).returncode != 0


@pytest.mark.variant("regression guard (review blocker): a merge record counts only for the tip it recorded, so work committed after the merge is never swept")
def test_a_branch_that_moved_on_after_its_merge_is_not_swept(db, repo, shipped):
    ws = shipped
    db.set_merged(ws.id, sh("git rev-parse HEAD", ws.path))
    Path(ws.path, "b.txt").write_text("more work\n")
    sh("git add b.txt && git commit -qm b", ws.path)
    later = time.time() + 2 * disk.FRESH

    assert disk.sweep_merged(db, later) == []

    assert Path(ws.path, "b.txt").is_file()
    assert [t.state for t in disk.trees(db, str(repo), later, sizes=False)] == [disk.ACTIVE]


@pytest.mark.parametrize("history", [
    pytest.param("forge-update", marks=pytest.mark.variant("the forge head is outside the local branch")),
    pytest.param("outside-push", marks=pytest.mark.variant("the landed local tip is newer than the recorded push")),
])
def test_merged_pr_recognizes_local_branch_after_forge_update(db, shipped, monkeypatch, history):
    from brindle.daemon import session_review

    ws = shipped
    pushed = sh("git rev-parse HEAD", ws.path)
    db.add_agent(Agent("holder", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                    " VALUES ('holder', ?, 'https://github.com/o/r/pull/7', ?, 0)", (ws.branch, pushed))
    forge_head = "forge-head"
    if history == "outside-push":
        sh("git commit -q --allow-empty -m 'Outside push'", ws.path)
        forge_head = sh("git rev-parse HEAD", ws.path)
    monkeypatch.setattr(workspaces, "merged_pull_request", lambda *a: workspaces.MergedPullRequest(forge_head))
    monkeypatch.setattr(session_review, "_sync_after_merge", lambda *a: None)
    session_review.poll_merged(db)

    assert disk.merged_pr(db, ws)
    sh("git commit -q --allow-empty -m newer", ws.path)
    assert not disk.merged_pr(db, ws)


def test_pushed_branch_is_deleted_on_origin_once_its_pr_merged(repo, monkeypatch):
    sh("git checkout -q -b brindle/session-1 && git commit -q --allow-empty -m s"
       " && git push -q origin brindle/session-1 && git commit -q --allow-empty -m newer"
       " && git checkout -q main", repo)
    sha = sh("git rev-parse brindle/session-1~1", repo).strip()
    newer = sh("git rev-parse brindle/session-1", repo).strip()
    ws = workspaces.Workspace(id="r/s", repo_root=str(repo), name="s", kind="main",
                              branch="brindle/session-1", base_branch="main", path=str(repo),
                              port_base=None, tmux_session="x", created_at=0.0)
    pr_url = "https://example.invalid/owner/project/pull/1"
    git.run(["remote", "set-url", "--push", "origin", "git@example.invalid:owner/project.git"], repo)
    # Serve the verified SSH destination from the local bare repo.
    git.run(["config", "core.sshCommand", "sh -c 'exec git receive-pack ../origin.git'"], repo)
    git.run(["config", "ssh.variant", "ssh"], repo)

    assert disk.delete_pushed_remote(ws, sha, pr_url) is None   # off by default
    assert sh("git ls-remote --heads origin brindle/session-1", repo).split()[0] == sha
    _settings({"delete_pushed_branches": True})
    running, raced = git.run_env, []

    def someone_pushes_first(args, *rest, **kw):
        if "push" in args and not raced:
            raced.append(sh(f"git push -q origin {newer}:refs/heads/brindle/session-1", repo))
        return running(args, *rest, **kw)

    monkeypatch.setattr(git, "run_env", someone_pushes_first)

    assert disk.delete_pushed_remote(ws, sha, pr_url) is None
    assert sh("git ls-remote --heads origin brindle/session-1", repo).split()[0] == newer
    assert disk.delete_pushed_remote(ws, newer, pr_url)
    assert sh("git ls-remote --heads origin brindle/session-1", repo).strip() == ""


@pytest.mark.variant("macOS root creation excludes both worktree storage and Brindle home from Spotlight")
def test_spotlight_is_kept_out_of_brindle_dirs(db, repo, monkeypatch):
    monkeypatch.setattr(disk.sys, "platform", "darwin")
    monkeypatch.setattr(spawn, "_tools_checked", True)
    root = workspaces.new_worktree_root(str(repo))
    workspaces.new_worktree_root(str(repo))
    assert (root / disk.NEVER_INDEX).is_file()
    assert (config.brindle_home() / disk.NEVER_INDEX).is_file()


@pytest.mark.variant("regression: the reparse check runs for every entry the walk lists, but only a junction "
                     "that 3.11 calls a folder shows it skipped")
def test_the_held_walk_does_not_enter_a_junction_python_3_11_reports_as_a_folder(tmp_path, monkeypatch):
    """PR 655's review: Python 3.11's DirEntry has no is_junction, and its
    is_dir(follow_symlinks=False) is true for a junction, so the held walk
    went through one into a folder outside the worktree."""
    (tmp_path / "link").mkdir()
    real_scandir = os.scandir

    class Entry:                                # what 3.11 shows for a junction
        def __init__(self, entry):
            self.path, self.name = entry.path, entry.name

        def is_dir(self, follow_symlinks=True):
            return True

        def stat(self, follow_symlinks=True):
            return types.SimpleNamespace(st_file_attributes=1024)      # FILE_ATTRIBUTE_REPARSE_POINT

    @contextlib.contextmanager
    def scandir(folder):
        with real_scandir(folder) as found:
            yield [Entry(e) for e in found]

    monkeypatch.setattr(disk.os, "scandir", scandir)
    asked = []
    api = types.SimpleNamespace(held=lambda folder: asked.append(folder) and False)

    assert disk._held_below(api, str(tmp_path), []) is None
    assert asked == [str(tmp_path)]
