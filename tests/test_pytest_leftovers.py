import errno
import getpass
import os
import stat
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import disk, git, pidctl, private_file, procs, worktree_cleanup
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

    now = time.time() + 25 * 3600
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
    monkeypatch.setattr(disk, "trim_caches", lambda db: None)
    monkeypatch.setattr(worktree_cleanup, "sweep", lambda *args: None)
    first = _run(pytest_root)
    now = time.time() + 25 * 3600

    disk.now_and_then(db, now)
    disk._cache_sweep.join()
    assert not first.exists()

    second = _run(pytest_root, "pytest-2")
    disk.now_and_then(db, now + 3601)
    disk._cache_sweep.join()
    assert second.is_dir()
    disk.now_and_then(db, now + 86401)
    disk._cache_sweep.join()
    assert not second.exists()


def test_automatic_cleanup_runs_off_the_caller_once_and_after_the_cache_trim(db, monkeypatch):
    started, release, steps = threading.Event(), threading.Event(), []

    def trim(own):
        steps.append(("trim", threading.current_thread()))
        raise RuntimeError("trim failed")

    def blocked(now):
        steps.append(("clean", threading.current_thread()))
        started.set()
        release.wait(30)
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(disk, "clean_pytest_leftovers", blocked)
    monkeypatch.setattr(disk, "trim_caches", trim)
    monkeypatch.setattr(worktree_cleanup, "sweep", lambda *args: None)
    now = time.time()

    disk.now_and_then(db, now)
    sweep = disk._cache_sweep
    assert started.wait(30)
    disk.now_and_then(db, now + 86401)   # due again while the first still runs
    release.set()
    sweep.join()

    assert steps == [("trim", sweep), ("clean", sweep)]


def test_cleanup_does_nothing_when_the_user_name_cannot_be_read(pytest_root, monkeypatch):
    folder = _run(pytest_root)

    def getuser():
        raise ImportError("No module named 'pwd'")   # Windows, Python 3.11 and 3.12

    monkeypatch.setattr(getpass, "getuser", getuser)
    assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == []
    assert folder.is_dir()


@pytest.mark.variant("the processes are listed after the last scan, and an unknown listing keeps the run")
def test_cleanup_keeps_a_run_a_process_may_be_in_or_enters_during_its_last_scan(pytest_root, monkeypatch, process_scan):
    first, second = _run(pytest_root), _run(pytest_root, "pytest-2")
    runs = {folder.stat().st_ino: str(folder / "child") for folder in (first, second)}
    listed = []
    cwds, quiet = procs.cwds, disk._pytest_quiet

    def listing(ignore=()):
        listed.append(True)
        return cwds(ignore)

    def scan(directory, before, *args):
        if listed and not process_scan:   # it enters the first run scanned after a listing was taken
            process_scan[4242] = runs[before.st_ino]
        return quiet(directory, before, *args)

    def unknown(ignore=()):
        raise OSError("cannot list processes")

    now = time.time() + 25 * 3600
    monkeypatch.setattr(procs, "cwds", unknown)
    assert disk.clean_pytest_leftovers(now=now) == []

    monkeypatch.setattr(procs, "cwds", listing)
    monkeypatch.setattr(disk, "_pytest_quiet", scan)
    assert disk.clean_pytest_leftovers(now=now) == [first]
    assert second.is_dir()


@pytest.mark.skipif(pidctl.WINDOWS, reason="Linux mount table")
def test_cleanup_keeps_a_run_with_a_mount_in_it_or_an_unreadable_mount_table(pytest_root, tmp_path, monkeypatch):
    mounted, itself, free = (_run(pytest_root, f"pytest-{n}") for n in (1, 2, 3))
    (mounted / "a dir").mkdir()
    monkeypatch.setattr(disk, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(procs, "PROC", tmp_path / "proc")
    now = time.time() + 25 * 3600

    assert disk.clean_pytest_leftovers(now=now) == []   # no mount table to read

    table = tmp_path / "proc" / "self" / "mountinfo"
    table.parent.mkdir(parents=True)
    points = ["/", os.path.realpath(mounted / "a dir").replace(" ", "\\040"), os.path.realpath(itself)]
    table.write_text("".join(f"{n} 1 8:1 /real {point} rw shared:1 - ext4 /dev/sda1 rw\n"
                             for n, point in enumerate(points, 20)))

    assert disk.clean_pytest_leftovers(now=now) == [free]
    assert (mounted / "a dir").is_dir() and itself.is_dir()


@pytest.mark.variant("the device differs, not the age, owner or lock")
def test_cleanup_keeps_a_run_mounted_from_another_device(pytest_root, monkeypatch):
    folder = _run(pytest_root)
    inode = pytest_root.stat().st_ino

    def elsewhere(real):
        def read(*args, **kwargs):
            st = real(*args, **kwargs)
            if st.st_ino != inode:
                return st
            fields = {name: getattr(st, name) for name in dir(st) if name.startswith("st_")}
            return SimpleNamespace(**{**fields, "st_dev": st.st_dev + 1})
        return read

    monkeypatch.setattr(os, "lstat", elsewhere(os.lstat))
    monkeypatch.setattr(os, "fstat", elsewhere(os.fstat))

    assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == []
    assert folder.is_dir()


@pytest.mark.skipif(pidctl.WINDOWS, reason="POSIX permission bits")
def test_cleanup_removes_locked_folders_and_goes_on_past_what_it_cannot_remove(pytest_root, monkeypatch, caplog):
    folder = _run(pytest_root)
    for name, mode in (("a-unreadable", 0), ("b-readonly", 0o500)):
        (folder / name / "nested").mkdir(parents=True)
        (folder / name / "nested" / "output").touch()
        (folder / name / "nested").chmod(mode)
        (folder / name).chmod(mode)
    for name in ("0-held", "1-held", "z-output"):
        (folder / name).touch()
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if str(path).endswith("-held"):
            raise PermissionError(errno.EPERM, "immutable")
        real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == []

    assert sorted(os.listdir(folder)) == [".lock", "0-held", "1-held"]
    assert len([r for r in caplog.records if str(folder) in r.getMessage()]) == 1
    assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == [folder]


@pytest.mark.skipif(pidctl.WINDOWS, reason="POSIX permission bits")
@pytest.mark.variant("recent output shows only once the folder is opened; its mode and siblings must survive")
def test_cleanup_keeps_a_run_whole_for_recent_output_in_an_unreadable_folder(pytest_root):
    folder = _run(pytest_root)
    stale = folder / "stale"
    stale.touch()
    sealed = folder / "sealed"
    sealed.mkdir()
    output = sealed / "output"
    output.touch()
    now = time.time() + 25 * 3600
    os.utime(output, (now, now))
    sealed.chmod(0)

    try:
        assert disk.clean_pytest_leftovers(now=now) == []
        assert stat.S_IMODE(sealed.stat().st_mode) == 0
    finally:
        sealed.chmod(0o700)
    assert output.exists() and stale.exists() and (folder / ".lock").exists()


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

    now = time.time() + 25 * 3600
    os.utime(payload, (now, now))
    assert disk.clean_pytest_leftovers(now=now) == [nested]
    assert payload.read_text() == "keep"
    assert linked_lock.is_dir() and (pytest_root / "pytest-3").is_symlink()

    original = pytest_root.with_name("original-root")
    pytest_root.rename(original)
    pytest_root.symlink_to(original, target_is_directory=True)
    kept = _run(original, "pytest-4")

    assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == []
    assert kept.is_dir()


@pytest.mark.variant("the activity is two folders down, and idle for less than a day is kept too")
def test_cleanup_keeps_a_run_with_recent_nested_output(pytest_root):
    folder = _run(pytest_root)
    nested = folder / "child" / "grandchild"
    nested.mkdir(parents=True)
    output = nested / "output"
    output.write_text("before\n")
    now = time.time() + 25 * 3600

    assert disk.clean_pytest_leftovers(now=now - 2 * 3600) == []   # idle for less than a day
    assert disk.clean_pytest_leftovers(dry_run=True, now=now) == [folder]
    with output.open("a") as stream:
        stream.write("still running\n")
    os.utime(output, (now, now))

    assert disk.clean_pytest_leftovers(now=now) == []
    assert output.read_text().splitlines() == ["before", "still running"]


def test_cleanup_finishes_on_a_later_sweep_when_the_run_folder_itself_could_not_go(pytest_root, monkeypatch):
    folder = _run(pytest_root)
    (folder / "output").touch()
    real_rmdir = os.rmdir

    def rmdir(path, *args, **kwargs):
        if os.path.basename(path) == folder.name:
            raise PermissionError(errno.EACCES, "directory in use")
        real_rmdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", rmdir)
        assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == []

    assert os.listdir(folder) == [".lock"]
    assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == [folder]
    assert not folder.exists()


def test_windows_cleanup_keeps_readonly_files_and_continues_past_open_files(pytest_root, monkeypatch):
    held = _run(pytest_root)
    disposable = _run(pytest_root, "pytest-2")
    foreign = _run(pytest_root, "pytest-3")
    junction = _run(pytest_root, "pytest-4")
    (disposable / "output").touch()
    readonly = _run(pytest_root, "pytest-5") / "output"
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
    if not private_file.WINDOWS:
        monkeypatch.setattr(private_file, "windows_pin_directory", nullcontext)
    monkeypatch.setattr(os, "unlink", windows_unlink)
    try:
        assert disk.clean_pytest_leftovers(now=time.time() + 25 * 3600) == [disposable]
        assert all(folder.is_dir() for folder in (held, foreign, junction))
        assert not disposable.exists()
        assert not real_lstat(readonly).st_mode & stat.S_IWRITE
    finally:
        readonly.chmod(stat.S_IREAD | stat.S_IWRITE)
