import errno
import getpass
import os
import stat
import time
from contextlib import contextmanager, nullcontext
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

    now = time.time() + 3 * 3600
    os.utime(payload, (now, now))
    assert disk.clean_pytest_leftovers(now=now) == [nested]
    assert payload.read_text() == "keep"
    assert linked_lock.is_dir() and (pytest_root / "pytest-3").is_symlink()

    original = pytest_root.with_name("original-root")
    pytest_root.rename(original)
    pytest_root.symlink_to(original, target_is_directory=True)
    kept = _run(original, "pytest-4")

    assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == []
    assert kept.is_dir()


def test_cleanup_keeps_a_run_with_recent_nested_output(pytest_root):
    folder = _run(pytest_root)
    nested = folder / "child" / "grandchild"
    nested.mkdir(parents=True)
    output = nested / "output"
    output.write_text("before\n")
    now = time.time() + 3 * 3600

    assert disk.clean_pytest_leftovers(dry_run=True, now=now) == [folder]
    with output.open("a") as stream:
        stream.write("still running\n")
    os.utime(output, (now, now))

    assert disk.clean_pytest_leftovers(now=now) == []
    assert output.read_text().splitlines() == ["before", "still running"]


@pytest.mark.parametrize("blocked_at", ["unlink", "rmdir"])
def test_cleanup_finishes_a_partial_removal_on_a_later_sweep(pytest_root, monkeypatch, blocked_at):
    folder = _run(pytest_root)
    (folder / "a-output").touch()
    (folder / "z-held").touch()
    real_scandir = os.scandir
    real_unlink = os.unlink
    real_rmdir = os.rmdir

    @contextmanager
    def ordered_scandir(path):
        # Make the old rmtree encounter .lock before either payload file.
        with real_scandir(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name))

    def unlink(path, *args, **kwargs):
        if blocked_at == "unlink" and os.path.basename(path) == "z-held":
            raise PermissionError(errno.EACCES, "file in use")
        real_unlink(path, *args, **kwargs)

    def rmdir(path, *args, **kwargs):
        if blocked_at == "rmdir" and os.path.basename(path) == folder.name:
            raise PermissionError(errno.EACCES, "directory in use")
        real_rmdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", ordered_scandir)
        patch.setattr(os, "unlink", unlink)
        patch.setattr(os, "rmdir", rmdir)
        assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == []

    assert not (folder / "a-output").exists()
    assert (folder / "z-held").is_file() == (blocked_at == "unlink")
    assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == [folder]
    assert not folder.exists()


@pytest.mark.variant("nested output becomes active between discovery and deletion")
def test_cleanup_rechecks_a_run_after_it_is_selected(pytest_root, monkeypatch):
    folder = _run(pytest_root)
    child = folder / "child"
    child.mkdir()
    output = child / "output"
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
    real_unlink = os.unlink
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

    def windows_unlink(path, *args, **kwargs):
        if Path(path) == held / ".lock" or (Path(path) == readonly and not real_lstat(path).st_mode & stat.S_IWRITE):
            blocked = PermissionError(errno.EACCES, "cannot unlink")
            blocked.winerror = 32 if Path(path) == held / ".lock" else 5
            raise blocked
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(disk.paths, "windows", lambda: True)
    monkeypatch.setattr(disk.paths, "extended", os.fspath)
    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(private_file, "windows_owned", lambda path: Path(path) != foreign)
    monkeypatch.setattr(trash, "_windows", lambda: True)
    if not private_file.WINDOWS:
        monkeypatch.setattr(private_file, "windows_pin_directory", nullcontext)
    monkeypatch.setattr(os, "unlink", windows_unlink)
    try:
        assert disk.clean_pytest_leftovers(now=time.time() + 3 * 3600) == [disposable]
        assert all(folder.is_dir() for folder in (held, foreign, junction))
        assert not disposable.exists()
    finally:
        if readonly.exists():
            readonly.chmod(stat.S_IREAD | stat.S_IWRITE)
