import os
import select
import signal
import subprocess

import pytest

from brindle import pidctl, spawn


def test_ending_a_tree_ends_the_leader_and_its_child():
    # The child reads the leader's stdin and holds its stdout open until it ends.
    leader = spawn.start(["sh", "-c", "exec 3<&0; cat <&3 & echo started; wait"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert leader.stdout.readline() == b"started\n"
        assert pidctl.exists(leader.pid)
        pidctl.terminate_tree(leader.pid)
        assert leader.wait(30) == -signal.SIGTERM
        assert not pidctl.exists(leader.pid)     # reaped: nothing has the pid
        assert pidctl.exists(os.getpid())
        assert select.select([leader.stdout], [], [], 10)[0], "the child outlived its leader"
        assert leader.stdout.read() == b""
    finally:
        leader.kill()
        leader.stdin.close()     # ends a child that is left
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


def test_a_windows_process_that_ends_as_it_is_killed_is_gone_not_refused(monkeypatch):
    kernel = _Kernel32(p10=(1, 50))

    def ended_first(pid, code):
        kernel.rows[pid][2] = 0
        return 0

    kernel.TerminateProcess = ended_first
    _on_windows(monkeypatch, kernel)
    with pytest.raises(ProcessLookupError):
        pidctl.kill(10)
