import os
import signal
import subprocess
import sys
import threading

import pytest

from brindle import pidctl, spawn

# The child says it started, then holds the leader's stdin and stdout until it ends.
_CHILD = "import os, sys; os.write(1, b'started'); sys.stdin.buffer.read()"
_LEADER = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {_CHILD!r}]).wait()"


def test_ending_a_tree_ends_the_leader_and_its_child():
    leader = spawn.start([sys.executable, "-c", _LEADER],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    rest: list[bytes] = []
    # Ends when the leader and the child have both closed stdout (select can't wait on a pipe on Windows).
    reader = threading.Thread(target=lambda: rest.append(leader.stdout.read()), daemon=True)
    try:
        assert leader.stdout.read(7) == b"started"
        assert pidctl.exists(leader.pid)
        pidctl.terminate_tree(leader.pid)
        code = leader.wait(30)
        # Windows has no signals: an ended process just reports the code it was ended with.
        assert code == (1 if pidctl.WINDOWS else -signal.SIGTERM)
        assert not pidctl.exists(leader.pid)     # reaped (on Windows: exited, though its Popen holds it)
        assert pidctl.exists(os.getpid())
        reader.start()
        reader.join(10)
        assert not reader.is_alive(), "the child outlived its leader"
        assert rest == [b""]
    finally:
        leader.kill()
        leader.stdin.close()     # ends a child that is left
        if reader.is_alive():
            reader.join(10)
        leader.stdout.close()


class _Kernel32:
    """Windows' processes, each ``[parent, began, exit code]``; a process's handle is its pid."""

    def __init__(self, **started):
        self.rows = {int(pid[1:]): [*row, 259] for pid, row in started.items()}
        self.spawns, self.ended = {}, []

    def OpenProcess(self, access, inherit, pid):
        return pid if pid in self.rows else None

    def GetExitCodeProcess(self, pid, code):
        code._obj.value = self.rows[pid][2]
        return 1

    def GetProcessTimes(self, pid, created, *rest):
        created._obj.dwLowDateTime = self.rows[pid][1]
        return 1

    def TerminateProcess(self, pid, code):
        self.ended.append(pid)
        self.rows[pid][2] = code
        self.rows.update(self.spawns.pop(pid, {}))     # started as it was being ended
        return 1

    def WaitForSingleObject(self, pid, ms):
        return 0

    def CloseHandle(self, handle):
        return 1


def _on_windows(monkeypatch, kernel):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(pidctl, "_kernel32", lambda: kernel)
    monkeypatch.setattr(pidctl, "_windows_error", lambda pid: PermissionError(pid))


def test_a_windows_tree_is_its_descendants_and_no_process_of_a_reused_pid(monkeypatch):
    kernel = _Kernel32(p10=(1, 50), p11=(10, 60), p12=(11, 70), p13=(10, 40), p14=(13, 80), p15=(1, 90))
    kernel.rows[10][2] = 0      # the leader has exited; its Popen holds it open
    kernel.spawns[12] = {16: [12, 95, 259]}
    _on_windows(monkeypatch, kernel)
    monkeypatch.setattr(pidctl, "_windows_parents", lambda k: {pid: row[0] for pid, row in k.rows.items()})
    pidctl.kill_tree(10)
    assert kernel.ended == [11, 12, 16]     # 13 is older than 10: its parent was another process 10
    with pytest.raises(ProcessLookupError):
        pidctl.kill_tree(10)


@pytest.mark.variant("a child gone from the process list with its parent must not hide its own children")
def test_a_windows_tree_outlives_no_one_whose_parent_went_with_the_leader(monkeypatch):
    kernel = _Kernel32(p10=(1, 50), p11=(10, 60), p12=(11, 70))
    terminate = kernel.TerminateProcess

    def takes_its_child(pid, code):     # as a launcher's job object does (a venv's python.exe)
        if pid == 10:
            kernel.rows[11][2] = 1
        return terminate(pid, code)

    kernel.TerminateProcess = takes_its_child
    _on_windows(monkeypatch, kernel)
    monkeypatch.setattr(pidctl, "_windows_parents",     # an exited process is no longer listed
                        lambda k: {pid: row[0] for pid, row in k.rows.items() if row[2] == 259})
    pidctl.kill_tree(10)
    assert kernel.ended == [10, 12]


def test_a_windows_process_that_ends_as_it_is_killed_is_gone_not_refused(monkeypatch):
    kernel = _Kernel32(p10=(1, 50))

    def ended_first(pid, code):
        kernel.rows[pid][2] = 0
        return 0

    kernel.TerminateProcess = ended_first
    _on_windows(monkeypatch, kernel)
    with pytest.raises(ProcessLookupError):
        pidctl.kill(10)
