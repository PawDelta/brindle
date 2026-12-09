"""brindle doctor on native Windows (the platform faked: no real processes)."""

import ctypes
import json
import os
import shutil
import subprocess

from brindle import config, doctor, local_setup, pidctl, spawn
from brindle.daemon import winproc


def test_windows_check_concurrency_reads_ram_without_sysconf(monkeypatch):
    class Kernel32:
        def GlobalMemoryStatusEx(self, status):
            status._obj.total = 16 * 2**30
            return 1

    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.delattr(os, "sysconf", raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: Kernel32(), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    assert config.host_check_concurrency() == 6
    assert local_setup.machine_memory_gb() == 16     # the local-model guard's own read


def test_windows_leftover_processes_are_read_from_command_lines(db, monkeypatch, real_process_table):
    home = r"C:\Users\me\.brindle"
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setenv("BRINDLE_HOME", home)
    stray_id = "ab" + "c123"
    mcp = {"mcpServers": {"brindle": {"env": {"BRINDLE_AGENT_ID": stray_id, "BRINDLE_HOME": home}}}}
    argv = ["claude.exe", "--mcp-config", json.dumps(mcp)]
    if os.name != "nt":
        monkeypatch.setattr(winproc, "split_command_line", lambda cmd: argv)
    rows = [{"ProcessId": os.getpid(), "ParentProcessId": 1, "CommandLine": "python -m brindle doctor"},
            {"ProcessId": 4, "ParentProcessId": 0, "CommandLine": None},
            {"ProcessId": 4242, "ParentProcessId": 1,
             "CommandLine": subprocess.list2cmdline(argv)}]

    def answers(code, out):
        monkeypatch.setattr(spawn, "read", lambda argv, **kw: subprocess.CompletedProcess(argv, code, out, ""))

    answers(0, json.dumps(rows))
    [stray] = doctor._process_check(db)
    assert stray.level == doctor.WARN
    assert stray_id in stray.detail and "4242" in stray.detail
    answers(1, "")     # no list at all must not read as no leftovers
    [unread] = doctor._process_check(db)
    assert unread.level == doctor.WARN


def test_windows_clipboard_is_clip_exe(monkeypatch):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(shutil, "which",
                        lambda name, *a, **k: r"C:\Windows\System32\clip.exe" if name == "clip.exe" else None)
    [c] = doctor._clipboard_check()
    assert c.level == doctor.OK
    assert c.detail.startswith("clip.exe")
