"""Cross-process startup and cleanup serialization for the daemon lifecycle."""

import multiprocessing
import os
import stat
import tempfile
from pathlib import Path

import pytest

from brindle import pidctl, private_file, spawn
from brindle.daemon import lifecycle

ICACLS_LIMIT = 30.0
RESULT_WAIT = 5
# AF_UNIX paths are short; Windows has no Unix socket here (the daemon listens on TCP), so any folder will do.
SOCKET_FOLDER = None if pidctl.WINDOWS else "/tmp"


def _identity(path):
    """What a daemon's listening socket is: the socket file's inode; on Windows, with TCP alone,
    the daemon.json that names its port (None until one is written)."""
    return lifecycle.read_info() if pidctl.WINDOWS else path.stat().st_ino


def _finish(processes, events):
    for event in events:
        event.set()
    for process in processes:
        if process.pid is None:
            continue
        process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(10)
        if process.is_alive():
            process.kill()
            process.join(10)
        assert not process.is_alive(), f"child process {process.pid} did not exit"


@pytest.mark.variant("Verifies existing lock-file permissions are restricted to 0600; line coverage cannot establish the filesystem permission invariant.")
def test_existing_daemon_lock_permissions_are_restricted(brindle_home):
    lock_path = brindle_home / "daemon.lock"
    brindle_home.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("")
    if pidctl.WINDOWS:     # no modes there: Everyone may read it, until the lock tightens its ACL
        done = spawn.action(["icacls", str(lock_path), "/grant", "*S-1-1-0:R"], timeout=ICACLS_LIMIT)
        assert done.returncode == 0, done.stdout + done.stderr
    else:
        lock_path.chmod(0o644)

    with lifecycle._lifecycle_lock():
        if pidctl.WINDOWS:
            fd = os.open(lock_path, os.O_RDONLY)
            try:
                private_file.check_file(fd)
            finally:
                os.close(fd)
        else:
            assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600


@pytest.mark.variant("Exercises the concurrent startup race and verifies the first daemon's socket inode is preserved while startup is serialized.")
@pytest.mark.slow("spawns two daemon starters and holds the first inside its socket bind")
def test_second_daemon_cannot_replace_socket_during_startup(brindle_home):
    import daemon_lock_procs

    ctx = multiprocessing.get_context("spawn")
    socket_dir = tempfile.TemporaryDirectory(prefix="br-", dir=SOCKET_FOLDER)
    path = Path(socket_dir.name) / "d.sock"
    bound, release, first_done = ctx.Event(), ctx.Event(), ctx.Event()
    attempted, bind_attempted, second_done = ctx.Event(), ctx.Event(), ctx.Event()
    first_result, second_result = ctx.Queue(), ctx.Queue()
    first = ctx.Process(target=daemon_lock_procs.prepare_paused_bind,
                        args=(path, bound, release, first_done, first_result))
    second = ctx.Process(target=daemon_lock_procs.prepare_contender,
                         args=(path, attempted, bind_attempted, second_done, second_result))
    try:
        first.start()
        if not bound.wait(15):
            detail = first_result.get(timeout=5) if first_done.is_set() else f"exitcode={first.exitcode}"
            pytest.fail(f"first daemon did not reach the paused socket bind: {detail}")
        original = _identity(path)

        second.start()
        assert attempted.wait(15), "second daemon did not attempt startup"
        assert not bind_attempted.wait(0.5), "second daemon reached socket binding during startup"
        assert not second_done.wait(0.5), "second daemon proceeded while startup was incomplete"
        assert _identity(path) == original, "second daemon replaced the first socket"

        release.set()
        assert first_done.wait(15)
        assert second_done.wait(15)
        started = first_result.get(timeout=RESULT_WAIT)
        assert started[0] == "started"
        status, message = second_result.get(timeout=5)
        assert status == "refused" and "already running" in message
        assert not bind_attempted.is_set()
        first.join(10)
        second.join(10)
        assert first.exitcode == second.exitcode == 0
        assert lifecycle.read_info()["pid"] == first.pid
        if pidctl.WINDOWS:     # the first daemon's port is the one daemon.json names
            assert lifecycle.read_info() == started[1]
        else:
            assert path.stat().st_ino == original
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert (brindle_home / "daemon.lock").exists()
    finally:
        try:
            _finish((first, second), (release,))
        finally:
            socket_dir.cleanup()


@pytest.mark.slow("spawns cleanup and replacement processes around a held ownership check")
def test_cleanup_does_not_delete_replacement_daemon_files(brindle_home):
    import daemon_lock_procs

    ctx = multiprocessing.get_context("spawn")
    socket_dir = tempfile.TemporaryDirectory(prefix="br-", dir=SOCKET_FOLDER)
    path = Path(socket_dir.name) / "d.sock"
    try:
        owner_sockets, owner = lifecycle.prepare("owner-token", sock_path=path)
    except BaseException:
        socket_dir.cleanup()
        raise
    original = _identity(path)
    checked, release, cleanup_done = ctx.Event(), ctx.Event(), ctx.Event()
    attempted, bind_attempted, replacement_done = ctx.Event(), ctx.Event(), ctx.Event()
    cleanup_result, replacement_result = ctx.Queue(), ctx.Queue()
    cleanup = ctx.Process(target=daemon_lock_procs.cleanup_paused_after_check,
                          args=(owner, checked, release, cleanup_done, cleanup_result))
    replacement = ctx.Process(target=daemon_lock_procs.prepare_replacement,
                              args=(path, attempted, bind_attempted, replacement_done, replacement_result))
    replacement_info = None
    try:
        cleanup.start()
        assert checked.wait(15), "cleanup did not reach its ownership check"
        replacement.start()
        assert attempted.wait(15), "replacement daemon did not attempt startup"
        assert not bind_attempted.wait(0.5), "replacement reached socket binding during cleanup"
        assert not replacement_done.wait(0.5), "replacement started during cleanup"
        assert _identity(path) == original

        release.set()
        assert cleanup_done.wait(15)
        assert replacement_done.wait(15)
        assert cleanup_result.get(timeout=5)[0] == "cleaned"
        status, replacement_info = replacement_result.get(timeout=5)
        assert status == "started"
        cleanup.join(10)
        replacement.join(10)
        assert cleanup.exitcode == replacement.exitcode == 0
        assert lifecycle.read_info() == replacement_info
        assert replacement_info["pid"] == replacement.pid
        if not pidctl.WINDOWS:     # no socket file there: daemon.json, read above, is all it leaves
            assert path.exists() and stat.S_ISSOCK(path.stat().st_mode)
        assert (brindle_home / "daemon.lock").exists()
    finally:
        try:
            _finish((cleanup, replacement), (release,))
        finally:
            try:
                for sock in owner_sockets:
                    sock.close()
                if replacement_info is not None:
                    lifecycle.cleanup(replacement_info)
            finally:
                socket_dir.cleanup()
