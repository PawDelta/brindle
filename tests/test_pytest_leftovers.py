import errno
import getpass
import os
import shutil
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import disk, git, pidctl, private_file, trash, worktree_cleanup
from brindle.cli import app


@pytest.fixture
def pytest_root(tmp_path, monkeypatch):
    root = tmp_path / f"pytest-of-{getpass.getuser()}"
    # Elevated Windows mkdir can assign ownership to the Administrators group.
    private_file.make_dir(root)

    def probe(pid):
        if pid == 1001:
            raise ProcessLookupError(errno.ESRCH, "gone")
        if pid == 1003:
            raise OSError(errno.EIO, "cannot check")

    monkeypatch.setattr(pidctl, "probe", probe)
    return root


def _run(root, name="pytest-1", pid="1001"):
    folder = root / name
    private_file.make_dir(folder)
    if pid is not None:
        (folder / ".lock").write_text(pid)
    return folder


def test_clean_lists_and_removes_only_stale_dead_pytest_runs(db, pytest_root, monkeypatch):
    monkeypatch.setattr(git, "main_repo_root", lambda cwd: str(pytest_root.parent))
    dead = _run(pytest_root)
    kept = [
        _run(pytest_root, "pytest-2", "1002"),
        _run(pytest_root, "pytest-3", "1003"),
        _run(pytest_root, "pytest-4", None),
        _run(pytest_root, "pytest-5", ""),
        _run(pytest_root, "pytest-6", "-1"),
        _run(pytest_root, "pytest-7-backup"),
        _run(pytest_root, "pytest-current"),
        _run(pytest_root, "pytest-9"),
        _run(pytest_root, "pytest-10"),
        _run(pytest_root, "pytest-11"),
    ]
    other = pytest_root.with_name("pytest-of-someone-else")
    other.mkdir()
    kept.append(_run(other, "pytest-8"))

    now = time.time() + 3 * 3600
    child = pytest_root / "pytest-9" / "output"
    child.touch()
    os.utime(child, (now, now))
    os.utime(pytest_root / "pytest-10", (now, now))
    open_no_link = private_file.open_no_link

    def refuse_lock(path, *args):
        if Path(path).parent.name == "pytest-11":
            raise PermissionError(errno.EACCES, "unreadable")
        return open_no_link(path, *args)

    monkeypatch.setattr(private_file, "open_no_link", refuse_lock)
    monkeypatch.setattr(disk.time, "time", lambda: now)
    runner = CliRunner()

    dry = runner.invoke(app, ["clean", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert str(dead) in dry.output and dead.is_dir()
    assert all(str(folder) not in dry.output for folder in kept)

    cleaned = runner.invoke(app, ["clean"])
    assert cleaned.exit_code == 0, cleaned.output
    assert not dead.exists() and all(folder.is_dir() for folder in kept)


@pytest.mark.variant("the daily sweep, not brindle clean, triggers the removal")
def test_automatic_cleanup_removes_pytest_leftovers_daily(db, pytest_root, monkeypatch):
    monkeypatch.setattr(disk, "trim_caches_in_background", lambda db: None)
    monkeypatch.setattr(worktree_cleanup, "sweep", lambda *args: None)
    first = _run(pytest_root)
    now = time.time() + 3 * 3600

    disk.now_and_then(db, now)
    assert not first.exists()

    second = _run(pytest_root, "pytest-2")
    disk.now_and_then(db, now + 3601)
    assert second.is_dir()
    disk.now_and_then(db, now + 86401)
    assert not second.exists()


def test_cleanup_leaves_links_outside_the_run_untouched(pytest_root):
    outside = _run(pytest_root.parent)
    payload = outside / "output"
    payload.write_text("keep")
    nested = _run(pytest_root)
    linked_lock = _run(pytest_root, "pytest-2", None)
    try:
        (nested / "linked").symlink_to(outside, target_is_directory=True)
        (linked_lock / ".lock").symlink_to(outside / ".lock")
        (pytest_root / "pytest-3").symlink_to(outside, target_is_directory=True)
    except OSError as e:
        if pidctl.WINDOWS and getattr(e, "winerror", None) == 1314:
            pytest.skip("Windows runner lacks permission to create symlinks")
        raise

    assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == [nested]
    assert payload.read_text() == "keep"
    assert linked_lock.is_dir() and (pytest_root / "pytest-3").is_symlink()

    original = pytest_root.with_name("original-root")
    pytest_root.rename(original)
    pytest_root.symlink_to(original, target_is_directory=True)
    kept = _run(original, "pytest-4")

    assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == []
    assert kept.is_dir()


@pytest.mark.variant("a direct child becomes active between discovery and deletion")
def test_cleanup_rechecks_a_run_after_it_is_selected(pytest_root, monkeypatch):
    folder = _run(pytest_root)
    output = folder / "output"
    output.touch()
    now = time.time() + 3 * 3600
    real_check = disk._pytest_run

    def check(root, path, cutoff):
        found = real_check(root, path, cutoff)
        if found is not None:
            os.utime(output, (now, now))
        return found

    monkeypatch.setattr(disk, "_pytest_run", check)

    assert disk.clean_pytest_leftovers(now=now) == []
    assert output.stat().st_mtime > now - 3600


def test_windows_cleanup_removes_readonly_files_and_continues_past_open_files(pytest_root, monkeypatch):
    held = _run(pytest_root)
    disposable = _run(pytest_root, "pytest-2")
    foreign = _run(pytest_root, "pytest-3")
    junction = _run(pytest_root, "pytest-4")
    readonly = disposable / "output"
    readonly.touch()
    readonly.chmod(stat.S_IREAD)
    real_rmtree = shutil.rmtree
    real_lstat = os.lstat
    real_fstat = os.fstat
    locks = [(folder / ".lock").lstat() for folder in (held, disposable)]
    lock_stamps = {st.st_ino: st for st in locks}

    def lstat(path, *args, **kwargs):
        if path == str(junction):
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return real_lstat(path, *args, **kwargs)

    def fstat(fd):
        st = real_fstat(fd)
        if st.st_ino not in lock_stamps:
            return st
        named = lock_stamps[st.st_ino]
        # Windows Python 3.12+ reports creation time via lstat's ctime, but
        # reports metadata change time via fstat's ctime.
        return SimpleNamespace(st_dev=st.st_dev, st_ino=st.st_ino, st_mtime_ns=st.st_mtime_ns,
                               st_ctime_ns=named.st_ctime_ns + 1,
                               st_birthtime_ns=getattr(named, "st_birthtime_ns", named.st_ctime_ns))

    def windows_rmtree(path, *, onexc=None, onerror=None):
        folder = Path(path)
        blocked = PermissionError(errno.EACCES, "file in use" if folder == held else "read-only")
        blocked.winerror = 32 if folder == held else 5
        failed = held / ".lock" if folder == held else readonly
        if onexc:
            onexc(os.unlink, str(failed), blocked)
        else:
            onerror(os.unlink, str(failed), (type(blocked), blocked, None))
        real_rmtree(path)

    monkeypatch.setattr(disk.paths, "windows", lambda: True)
    monkeypatch.setattr(disk.paths, "extended", os.fspath)
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(private_file, "windows_owned", lambda path: Path(path) != foreign)
    monkeypatch.setattr(trash, "_windows", lambda: True)
    monkeypatch.setattr(shutil, "rmtree", windows_rmtree)
    try:
        assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == [disposable]
        assert all(folder.is_dir() for folder in (held, foreign, junction))
        assert not disposable.exists()
    finally:
        if readonly.exists():
            readonly.chmod(stat.S_IREAD | stat.S_IWRITE)
