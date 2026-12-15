import base64
import ctypes
import os
import signal
import struct
import subprocess
import sys
import threading

import pytest

from brindle import agents, pidctl, procs, reap, sidebar_follow, spawn, tmux
from brindle.daemon import winproc
from brindle.db import Agent, Workspace
from brindle.service import errors

# The child says it started, then holds the leader's stdin and stdout until it ends.
_CHILD = "import os, sys; os.write(1, b'started'); sys.stdin.buffer.read()"
_LEADER = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {_CHILD!r}]).wait()"


@pytest.mark.variant("the one test that ends a real process tree; on Windows it runs the job-object path")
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

    now = 10**6

    def GetSystemTimeAsFileTime(self, filetime):
        filetime._obj.dwLowDateTime = self.now
        return None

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


class _Machine:
    """A Windows machine on which agent ``a1`` runs: what its process list says, and the
    processes themselves (``kernel``), which may have changed since."""

    def __init__(self, db, monkeypatch):
        home = os.path.abspath(os.environ["BRINDLE_HOME"])
        self.code, self.closed = 0, []

        def launcher(agent, home=home):
            spec = os.path.join(home, "launch", "launch-x.json")
            return f"python.exe -I -m brindle.tmux @brindle_agent {agent} l1 " \
                   + base64.urlsafe_b64encode(spec.encode()).decode()

        self.rows = {       # pid: its parent, when it began, its command line
            os.getpid(): (4, 100, "python.exe -m brindle daemon"),
            20: (4, 200, r'"C:\bin\psmux.exe" server -s brindle_a'),
            30: (20, 300, launcher("a1")), 31: (30, 310, "claude.exe"), 32: (31, 320, "python.exe -m brindle mcp"),
            33: (31, 250, "older than 31: its parent was another process 31"), 34: (33, 330, "its child"),
            35: (31, 350, "claude.exe daemon run"), 36: (35, 360, "claude.exe --resume another"),
            37: (31, 370, "psmux.exe server -s persons"), 38: (37, 380, "powershell.exe"),
            40: (20, 400, launcher("a2")), 41: (40, 410, "claude.exe"),
            50: (20, 500, launcher("a1", os.path.join(home, "other"))), 51: (50, 510, "claude.exe"),
            60: (4, 600, "notepad.exe, whose pid a closed pane had"),
        }
        self.kernel = _Kernel32(**{f"p{pid}": (parent, began) for pid, (parent, began, _) in self.rows.items()})
        self.kernel.rows[39] = [31, 390, 259]       # started since the list was read
        _on_windows(monkeypatch, self.kernel)
        monkeypatch.setattr(pidctl, "_windows_parents",
                            lambda k, without=(): {pid: row[0] for pid, row in k.rows.items()})
        monkeypatch.setattr(pidctl, "windows_processes", self.listed)
        monkeypatch.setattr(winproc, "split_command_line", str.split)  # these fixture arguments have no quoting
        monkeypatch.setattr(agents, "same_server", lambda *a: True)
        monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
        monkeypatch.setattr(agents, "is_alive", lambda *a: True)
        monkeypatch.setattr(sidebar_follow, "rescue_sidebar_from_window", lambda *a: None)
        monkeypatch.setattr(tmux, "window_pids", lambda *a: [30, 60])
        monkeypatch.setattr(tmux, "kill_window", self.closed.append)
        db.add_workspace(Workspace("w", "/repo", "w", "worktree", "main", "main", "/repo", None, "s", 1.0))
        db.add_agent(Agent("a1", "w", "developer", "claude", None, "interactive", "idle", "%7", None, 1.0))

    def listed(self):
        """What Windows' snapshot and each process's own read give (pidctl.windows_processes)."""
        if self.code:
            raise OSError("no process list")
        return 10**6, {pid: (parent, began, command) for pid, (parent, began, command) in self.rows.items()}


@pytest.fixture
def machine(db, monkeypatch, real_process_table):
    return _Machine(db, monkeypatch)


def test_windows_lists_its_processes_without_starting_one(monkeypatch, real_process_table):
    """CI runs 48348228828 and 48368799682: PowerShell's Get-CimInstance list of every
    process ran 30 s on a loaded runner without answering, and a chat's exit closed
    nothing. The list is Toolhelp32's snapshot, each process then read by a handle."""
    me = os.getpid()
    kernel = _Kernel32(**{f"p{me}": (4, 100), "p4": (0, 10), "p40": (me, 400), "p41": (40, 350),
                          "p42": (40, 900)})
    kernel.now = 800        # the snapshot was over before 42 began: its pid was another's then
    _on_windows(monkeypatch, kernel)
    lines = {me: "python -m pytest", 40: r'claude.exe --mcp-config {\"BRINDLE_AGENT_ID\": \"a1\"}',
             41: "older than 40: its parent was another 40", 42: "began after the snapshot"}

    def line(handle, pid):
        if pid not in lines:
            raise OSError("protected")
        return lines[pid]

    monkeypatch.setattr(pidctl, "_windows_parents",
                        lambda k, without=(): {0: 0, 5: me, **{pid: row[0] for pid, row in k.rows.items()}})
    monkeypatch.setattr(pidctl, "_windows_line", line, raising=False)     # absent where PowerShell listed

    def started(*a, **kw):
        raise AssertionError("a process was started to list processes")

    monkeypatch.setattr(subprocess, "Popen", started)
    monkeypatch.setattr(spawn, "read", started)
    argv = ("claude.exe", "--mcp-config", '{"BRINDLE_AGENT_ID": "a1"}')
    monkeypatch.setattr(winproc, "split_command_line", lambda cmd: list(argv))   # CommandLineToArgvW's answer
    assert procs.windows_table() == {
        me: procs.Proc(me, 4, "python -m pytest", "python -m pytest", "10"),
        4: procs.Proc(4, 0, "", "", "1"),                       # its command line can't be read
        5: procs.Proc(5, 0, "", "", None),                      # gone since the snapshot
        40: procs.Proc(40, me, 'claude.exe --mcp-config {"BRINDLE_AGENT_ID": "a1"}',
                       'claude.exe --mcp-config {"BRINDLE_AGENT_ID": "a1"}', "40", argv),
        41: procs.Proc(41, 0, lines[41], lines[41], "35"),
        42: procs.Proc(42, 0, lines[42], lines[42], "90"),
    }


@pytest.mark.variant("a pid reused between the snapshot and the cutoff: the cutoff must come first")
def test_a_reused_pid_parent_is_not_given_to_a_process_born_after_the_snapshot_began(monkeypatch,
                                                                                      real_process_table):
    """PR 655 review: the moment the list is good to was read after the snapshot,
    so a pid reused in between kept the parent of the process the snapshot saw."""
    me = os.getpid()
    kernel = _Kernel32(**{f"p{me}": (4, 100), "p4": (0, 10), "p25": (4, 200), "p41": (25, 300)})
    kernel.now = 500
    _on_windows(monkeypatch, kernel)

    def snapshot(k, without=()):
        parents = {pid: row[0] for pid, row in k.rows.items()}
        kernel.rows[41] = [4, kernel.now + 1, 259]     # 41 exits once listed; a process of 4's gets its pid
        kernel.now += 2
        return parents

    monkeypatch.setattr(pidctl, "_windows_parents", snapshot)
    monkeypatch.setattr(pidctl, "_windows_line", lambda handle, pid: f"process {pid}")
    assert procs.windows_table()[41].ppid == 0


class _Snapshot(_Kernel32):
    """Toolhelp32's walk of ``rows``, which stops with Windows error ``last`` after ``listed`` of them."""

    def __init__(self, listed, last, **started):
        super().__init__(**started)
        self.walk, self.listed, self.last, self.error = [], listed, last, 0

    def CreateToolhelp32Snapshot(self, flags, pid):
        self.walk = list(self.rows)[:self.listed]
        return 1

    def Process32FirstW(self, snapshot, entry):
        return self.Process32NextW(snapshot, entry)

    def Process32NextW(self, snapshot, entry):
        if not self.walk:
            self.error = self.last
            return 0
        pid = self.walk.pop(0)
        entry._obj.pid, entry._obj.parent, entry._obj.exe = pid, self.rows[pid][0], "x.exe"
        return 1


@pytest.mark.parametrize("listed, last", [
    pytest.param(3, 18, marks=pytest.mark.variant("the walk ends as it should: every process is listed")),
    (2, 5),     # access denied part way: a partial list, with this process in it
])
def test_a_partial_snapshot_is_unlisted_not_taken_for_every_process(monkeypatch, real_process_table, listed, last):
    me = os.getpid()
    kernel = _Snapshot(listed, last, **{f"p{me}": (4, 100), "p4": (0, 10), "p40": (me, 400)})
    _on_windows(monkeypatch, kernel)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: kernel.error, raising=False)
    monkeypatch.setattr(pidctl, "_windows_line", lambda handle, pid: f"process {pid}")
    if listed == len(kernel.rows):
        assert set(procs.windows_table()) == {me, 4, 40}
    else:
        with pytest.raises(procs.Unlisted):
            procs.windows_table()


@pytest.mark.variant("the one close that must reach all of the tree: the others each miss a part of it")
@pytest.mark.parametrize("result", [
    None,   # closed unreported, it is paused: continuing it reads the task from its file
    pytest.param("reported", marks=pytest.mark.variant("a done agent's conversation won't go on: its file goes")),
])
def test_closing_an_agent_on_windows_ends_its_panes_tree_and_nothing_else(db, machine, result):
    task = _task_file()
    db.update_agent("a1", result=result)
    agents.close(db, "a1")
    assert sorted(machine.kernel.ended) == [30, 31, 32, 39]
    assert machine.closed == ["%7"]
    assert task.exists() is (result is None)


def _task_file():
    """Agent a1's task, too long for Windows' command line (providers._task_file)."""
    from brindle.config import brindle_home

    (brindle_home() / "tasks").mkdir()
    task = brindle_home() / "tasks" / "a1-0123456789ab.md"
    task.write_text("the task", encoding="utf-8")
    return task


@pytest.mark.variant("a pause that removed the task file would leave a resume with no task")
def test_pausing_an_agent_on_windows_keeps_its_task_file(db, machine):
    """A resume tells the agent only to continue: its task is still the file its first
    message names, though its processes have ended with the pause."""
    task = _task_file()
    agents.pause_worker(db, db.get_agent("a1"))
    assert sorted(machine.kernel.ended) == [30, 31, 32, 39]
    assert task.read_text(encoding="utf-8") == "the task"


@pytest.mark.variant("a pid reused between the process list and the kill is another's process")
def test_a_windows_pid_that_came_round_again_since_the_list_is_not_ended(db, machine):
    machine.kernel.rows[31][1] = 385       # another process has 31 now, and started 39
    agents.close(db, "a1")
    assert sorted(machine.kernel.ended) == [30, 32]


def test_nothing_is_ended_on_windows_when_the_process_list_fails(db, machine):
    machine.code = 1
    with pytest.raises(spawn.Busy) as told:
        agents.close(db, "a1")
    assert errors.from_exception(told.value).code == "busy"
    assert machine.kernel.ended == machine.closed == []
    assert db.get_agent("a1").dismissed_at is None


@pytest.mark.parametrize("own_exit", [
    True,   # the chat's own exit: its windows close (psmux ends their trees), the session is paused
    pytest.param(False, marks=pytest.mark.variant("a pause nobody's exit asked for closes nothing, and "
                                                  "must not leave the agents recorded paused")),
])
def test_a_pause_whose_windows_process_list_fails_leaves_no_agent_paused_with_its_window_open(
        db, machine, monkeypatch, own_exit):
    machine.code = 1
    monkeypatch.setattr(tmux, "kill_session", machine.closed.append)
    if own_exit:
        agents.ended(db, "a1")      # brindle _ended
        assert "%7" in machine.closed
        assert db.get_agent("a1").status == "paused"
    else:
        with pytest.raises(procs.Unlisted):
            agents.pause(db, "a1")
        assert machine.closed == []
        assert db.get_agent("a1").status == "idle"
    assert machine.kernel.ended == []


def test_an_unlisted_pause_rollback_puts_back_subagents_and_the_restart_hold(db, machine):
    """PR 655 review: a pause that stopped nothing put back only the statuses. The
    agent's own subagent was left ended and its pending restart's hold dropped,
    though it all kept running."""
    import time

    from brindle import supervisor_state
    from brindle.db import RESTART_HOLD

    machine.code = 1
    db.start_native_subagent("sub1", "a1", "explore")
    assert supervisor_state._claim(db, db.get_agent("a1"), time.time()) is not None
    hold = db.mark("a1", RESTART_HOLD)
    with pytest.raises(procs.Unlisted):
        agents.pause(db, "a1")
    assert [s.ended_at for s in db.native_subagents("a1")] == [None]
    assert db.mark("a1", RESTART_HOLD) == hold


def test_a_windows_session_being_reaped_loses_only_this_homes_panes(machine):
    session = tmux.SessionInfo("s", False, 0, 0, None, [
        tmux.PaneInfo(f"%{pid}", pid, "", "", False, "", 0) for pid in (40, 50, 60)])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tmux, "kill_session", machine.closed.append)
        reap._kill(session, True)()
    assert sorted(machine.kernel.ended) == [40, 41]
    assert machine.closed == ["s"]


def test_what_a_closed_windows_pane_left_behind_is_ended(machine):
    procs.hand_off([30])
    assert procs.handed_orphans() == {}         # its pane still runs
    for pid in (30, 31):
        del machine.rows[pid]
        machine.kernel.rows[pid][2] = 0
    machine.kernel.rows[39][0] = 1
    left = procs.handed_orphans()
    assert set(left) == {32}
    assert procs.terminate(set(left), owned=left) == 1
    assert machine.kernel.ended == [32]


@pytest.mark.parametrize("version", [4, 6])
def test_a_windows_tcp_table_gives_one_processs_ports(version):
    """GetExtendedTcpTable's TCP_TABLE_OWNER_PID_ALL rows, ports in network order: a
    spare (5140) listening on 50211 and the connection it accepted there; a client's
    row (another pid) whose remote port is 50211 is not the spare's."""
    def row(state, local, remote, pid):
        ports = local.to_bytes(2, "big") + b"\0\0", remote.to_bytes(2, "big") + b"\0\0"
        if version == 4:
            return struct.pack("<I4s4s4s4sI", state, b"\x7f\0\0\1", ports[0], b"\x7f\0\0\1", ports[1], pid)
        return struct.pack("<16sI4s16sI4sII", b"\0" * 15 + b"\1", 0, ports[0], b"\0" * 15 + b"\1", 0, ports[1],
                           state, pid)

    rows = [row(2, 50211, 0, 5140), row(5, 50211, 50377, 5140), row(5, 50377, 50211, 6100)]
    raw = struct.pack("<I", len(rows)) + b"".join(rows) + b"\0" * 8
    assert pidctl._tcp_rows(raw, version, 5140) == [(50211, 0, pidctl.TCP_LISTEN), (50211, 50377, 5)]


def test_a_windows_process_that_ends_as_it_is_killed_is_gone_not_refused(monkeypatch):
    kernel = _Kernel32(p10=(1, 50))

    def ended_first(pid, code):
        kernel.rows[pid][2] = 0
        return 0

    kernel.TerminateProcess = ended_first
    _on_windows(monkeypatch, kernel)
    with pytest.raises(ProcessLookupError):
        pidctl.kill(10)
