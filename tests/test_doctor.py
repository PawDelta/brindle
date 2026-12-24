"""brindle doctor on native Windows (the platform faked: no real processes)."""

import ctypes
import json
import os
import shutil
import subprocess

import pytest

from brindle import config, doctor, local_setup, pidctl
from brindle.daemon import winproc


@pytest.mark.variant("gh prints a release URL after its version line; doctor must show the version")
def test_gh_version_ignores_release_url(monkeypatch):
    from brindle import providers

    version = "gh version 2.83.1 (2025-11-14)"
    output = f"{version}\nhttps://github.com/cli/cli/releases/tag/v2.83.1\n"
    monkeypatch.setattr(providers, "which_cli", lambda name: "/fake/bin/gh")
    monkeypatch.setattr(doctor, "_version", doctor._read_version)
    monkeypatch.setattr(doctor.spawn, "read", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, output, ""))

    check = doctor._tool("gh", False, "only needed for pull requests")

    assert version in check.detail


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
    mcp = {"mcpServers": {"brindle": {"env": {"BRINDLE_AGENT_ID": "abc123", "BRINDLE_HOME": home}}}}
    rows = {os.getpid(): (1, 10, "python -m brindle doctor"), 4: (0, None, ""),
            4242: (1, 20, subprocess.list2cmdline(["claude.exe", "--mcp-config", json.dumps(mcp)]))}

    def answers(listed):
        monkeypatch.setattr(pidctl, "windows_processes", listed)

    if os.name != "nt":
        monkeypatch.setattr(winproc, "split_command_line", lambda cmd: ["claude.exe", "--mcp-config", json.dumps(mcp)])
    answers(lambda: (100, rows))
    [stray] = doctor._process_check(db)
    assert stray.level == doctor.WARN
    assert "abc123" in stray.detail and "4242" in stray.detail

    def no_list():
        raise OSError("no snapshot")

    answers(no_list)     # no list at all must not read as no leftovers
    [unread] = doctor._process_check(db)
    assert unread.level == doctor.WARN


def test_windows_clipboard_is_clip_exe(monkeypatch):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(shutil, "which",
                        lambda name, *a, **k: r"C:\Windows\System32\clip.exe" if name == "clip.exe" else None)
    [c] = doctor._clipboard_check()
    assert c.level == doctor.OK
    assert c.detail.startswith("clip.exe")


@pytest.mark.variant("doctor's code-map level follows whether graphify is installed, and looking changes nothing in git")
def test_code_map_missing_graph_depends_on_graphify(repo, monkeypatch):
    exclude = repo / ".git" / "info" / "exclude"
    before = exclude.read_bytes() if exclude.exists() else None
    for installed, expected in ((True, doctor.OK), (False, doctor.WARN)):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: "/bin/graphify" if installed and name == "graphify" else None)
        check = next(c for c in doctor._repo_checks(str(repo)) if c.name == "code map")
        assert check.level == expected
    assert (exclude.read_bytes() if exclude.exists() else None) == before


@pytest.mark.variant("a repo that turned the code map off is neither told it builds nor warned to install graphify")
def test_code_map_turned_off_is_not_reported_as_building(repo, monkeypatch):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text('{"graphify": false}')
    for installed in (True, False):
        monkeypatch.setattr(doctor.shutil, "which", lambda name: "/bin/graphify" if installed and name == "graphify" else None)
        check = next(c for c in doctor._repo_checks(str(repo)) if c.name == "code map")
        assert check.level == doctor.OK and "automatically" not in check.detail

