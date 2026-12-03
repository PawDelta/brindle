"""Claude Code as a brindle agent on native Windows: from the launch command to
the hooks calling back, with no POSIX shell anywhere. Windows is forced, so
these run on every platform."""

import io
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from brindle import (agents, autopilot, check_scope, config, coverage_map, entry, git, permissions, pidctl, providers,
                     providers_install, spawn, tmux, workspaces)
from brindle.config import set_local
from brindle.db import Agent, Workspace
from brindle.inbox import SOCKET_VAR
from brindle.profiles import load_profile
from brindle.providers import ClaudeCode, LaunchContext


@pytest.fixture
def ws(db, tmp_path, monkeypatch):
    """A workspace by its row only, and an agent in it."""
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(config, "_memory_gb", lambda: 8.0)     # each platform asks its own system
    monkeypatch.setattr(providers, "_in_worktree", lambda path: False)     # this Python, not an installed brindle
    monkeypatch.setattr(providers_install, "probe_version", lambda path: "2.1.139")     # no CLI is run
    db.add_workspace(Workspace("w-1", str(tmp_path), "main", "main", "main", None, str(tmp_path),
                               None, "brindle-x", time.time()))
    db.add_agent(Agent("w1", "w-1", "developer", "claude", None, "interactive", "processing", "%1", None, time.time()))
    return db.get_workspace("w-1")


def test_hooks_run_brindle_itself_with_no_shell(db, ws, monkeypatch, capsys):
    home = os.environ["BRINDLE_HOME"]
    set_local(ws.repo_root, "permission_policy", "on")
    permissions.apply_preset("standard")
    profile = load_profile("developer")
    profile.permission_mode = "bypassPermissions"
    argv = ClaudeCode().command(LaunchContext("w1", profile, "the task", mode="assign", cwd=ws.path))
    hooks = json.loads(argv[argv.index("--settings") + 1])["hooks"]

    for hook in [h for groups in hooks.values() for g in groups for h in g["hooks"]]:
        # With args, Claude Code starts the program itself: both are words, never shell text.
        assert hook["command"] == sys.executable
        assert hook["args"][:3] == ["-P", "-m", "brindle"]

    # The PreToolUse hook as Claude Code starts it: it finds brindle's state and answers.
    [group] = hooks["PreToolUse"]
    args = group["hooks"][0]["args"][3:]
    monkeypatch.setenv("BRINDLE_HOME", os.path.join(ws.path, "another launch's"))

    def run(payload):
        monkeypatch.setattr(sys, "argv", ["brindle", *args])
        monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
        with pytest.raises(SystemExit) as done:
            entry.main()
        return done.value.code, capsys.readouterr().out

    code, out = run(json.dumps({"tool_name": "PowerShell", "permission_mode": "bypassPermissions",
                                "tool_input": {"command": "iex $x"}, "cwd": ws.path}))
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert os.environ["BRINDLE_HOME"] == home
    # A check that breaks blocks the call (exit 2): nobody is asked in this mode.
    monkeypatch.setattr(agents, "hook_main", lambda *a: 1 / 0)
    assert run("{}") == (2, "")


@pytest.mark.parametrize("command, expected", [
    pytest.param("Get-Content README.md | Select-Object -First 5", "allow", id="plain read"),
    pytest.param("Get-Content (Join-Path $HOME x)", "deny", id="unreadable",
                 marks=pytest.mark.variant("PowerShell that can't be parsed is denied, never left to the preset")),
    pytest.param(r"Get-Content ~\.ssh\id_rsa", "deny", id="credential",
                 marks=pytest.mark.variant("a cmdlet with a backslash path reaches the credential check")),
    pytest.param(r"Select-String '-Encoding' C:\Users\x\.ssh\id_rsa", "deny", id="quoted parameter",
                 marks=pytest.mark.variant("a quoted '-Encoding' is the pattern, so the file after it is read")),
])
def test_powershell_commands_are_decided(db, ws, command, expected):
    set_local(ws.repo_root, "permission_policy", "on")
    permissions.apply_preset("autonomous")     # allows what no rule speaks of
    out = agents.pre_tool_decision(db, db.get_agent("w1"), {
        "tool_name": "PowerShell", "permission_mode": "default", "cwd": ws.path, "tool_input": {"command": command}})
    assert out["hookSpecificOutput"]["permissionDecision"] == expected


@pytest.mark.parametrize("command", [
    "Get-ChildItem | Remove-Item", "Get-Content a; iex b", "& 'cmd' /c del x", "git log > $env:X", "'ls'",
    "Select-String -- -Encoding secret", "sort.exe a /o b", "git status &", "Get-Content \u2018a\u2019",
    "python -c 'print(\"x\")'", r"Microsoft.PowerShell.Utility\Invoke-Expression x",
    "Write-Output a\rInvoke-Expression b", r"Write-Output x > $null\..\victim.txt", "clc README.md",
    "curl https://example.com/a -OutFile README.md", "& WGET https://example.com/a",
])
@pytest.mark.variant("each is a separate way PowerShell runs something other than what it looks like")
def test_powershell_that_only_looks_plain_is_not_read(command):
    from brindle import powershell

    assert powershell.read(command) is None


@pytest.mark.variant("Git Bash's /c/Users spelling, in another case, is not seen as a home's .ssh")
def test_git_bash_spellings_of_a_credential_are_denied(db, ws):
    set_local(ws.repo_root, "permission_policy", "on")
    permissions.apply_preset("autonomous")
    out = agents.pre_tool_decision(db, db.get_agent("w1"), {
        "tool_name": "Bash", "permission_mode": "default", "cwd": ws.path,
        "tool_input": {"command": "cat /c/Users/someone/.SSH/id_rsa"}})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_scoped_check_is_a_line_for_cmd(ws, monkeypatch):
    monkeypatch.setattr(coverage_map, "changed_since", lambda path, data: ["tests/test_a b.py"])
    monkeypatch.setattr(coverage_map, "targets", lambda *a: {"tests/test_a b.py"})
    monkeypatch.setattr(check_scope, "collectable", lambda root, files: files)
    monkeypatch.setattr(check_scope, "_collected", lambda *a: None)
    test = os.path.join(ws.path, "tests", "test_a b.py")
    os.makedirs(os.path.dirname(test))
    with open(test, "w", encoding="utf-8") as f:
        f.write("def test_a():\n    pass\n")
    lines = []
    for data in (None, {"files": {}, "tests": [], "cases": []}):     # no coverage map: in full, saying why
        monkeypatch.setattr(coverage_map, "load", lambda *a: data)
        lines.append(check_scope.command(ws, "pytest -m fast", check_scope.CheckScope(coverage=True),
                                         ("base", ["tests/test_a b.py"])))
    assert lines[0].startswith("echo ") and lines[0].endswith("& pytest -m fast")
    assert '"tests/test_a b.py"' in lines[1] and "errorlevel" in lines[1]
    assert not any(posix in line for line in lines for posix in ("printf", "$?"))


def test_a_repo_command_runs_in_cmd(ws, monkeypatch):
    comspec = r"C:\Windows\System32\cmd.exe"
    monkeypatch.setenv("COMSPEC", comspec)
    started = []

    def action(argv, **kw):
        started.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def start(argv, **kw):
        started.append(argv)
        assert not kw.get("shell")     # shell=True would run cmd without /d, so with its AutoRun
        return SimpleNamespace(communicate=lambda **kw: ("", ""), returncode=0)

    monkeypatch.setattr(spawn, "action", action)
    monkeypatch.setattr(spawn, "start", start)
    command = 'echo "a b" & ver'
    assert workspaces.run_commands([command], ws.path, {}).ok     # setup and teardown
    assert autopilot.run_check(command, ws.path, {}, 60)[0]     # checks
    # One string, so the command's own quotes reach cmd as written.
    assert started == [f'{comspec} /d /s /c "{command}"'] * 2

    # cmd would run only the first of two lines and report its success: run neither, and fail.
    two = spawn.shell_line("ruff check\r\npytest")
    assert "\n" not in two and "ruff" not in two and two.endswith('exit /b 1"')
    assert spawn.shell_line("ver\n") == spawn.shell_line("ver")     # a YAML block's last newline is no second line


def test_a_version_probe_that_failed_is_asked_again(tmp_path, monkeypatch):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    exe = tmp_path / "claude.exe"
    exe.write_text("")
    answers = [OSError("busy"), subprocess.CompletedProcess([], 0, "2.1.139 (Claude Code)", "")]

    def read(argv, **kw):
        answer = answers.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    monkeypatch.setattr(spawn, "read", read)
    assert providers_install.probe_version(str(exe)) is None
    assert providers_install.probe_version(str(exe)) == "2.1.139"     # else no launch until the file changed


def test_a_claude_code_that_would_skip_the_hooks_is_not_launched(ws, monkeypatch):
    monkeypatch.setattr(providers_install, "probe_version", lambda path: "2.1.138")
    ctx = LaunchContext("w1", load_profile("developer"), "the task", mode="assign", cwd=ws.path)
    with pytest.raises(providers.ClaudeTooOld):
        ClaudeCode().command(ctx)


def test_an_agent_starts_and_ends_with_no_posix_shell(db, ws, monkeypatch):
    opened, orphans = {}, []
    monkeypatch.setattr(git, "identity_env", lambda path, env=None: {})
    monkeypatch.setattr(git, "pane_git_config", lambda gh=True: None)
    monkeypatch.setattr(tmux, "new_window", lambda s, n, cwd, command, env, **kw: opened.update(argv=command) or "%7")
    for fn in ("ensure_session", "apply_theme"):
        monkeypatch.setattr(tmux, fn, lambda *a, **k: None)
    monkeypatch.setattr(tmux, "inherited_names", lambda session: set())
    monkeypatch.setattr(tmux, "inherited_env", lambda session: {})
    cli = [sys.executable, "-c", f"import os, sys; sys.exit(3 if {SOCKET_VAR!r} in os.environ else 7)"]

    agents._open_window(db, db.get_agent("w1"), ws, "w1", cli, watch_pane=False)

    argv = opened["argv"]
    assert argv[0] == sys.executable and argv[-len(cli):] == cli
    assert not {"/bin/sh", "env", "-u"} & set(argv)

    # What the pane then runs: the CLI without the launcher's inbox, then the pause.
    from brindle import pane_run

    monkeypatch.setenv(SOCKET_VAR, "the launcher's")
    monkeypatch.setattr(spawn, "orphan", lambda args, output=None: orphans.append(args[-2:]))
    monkeypatch.setattr(spawn.signal, "signal", lambda *a: None)
    command = argv[argv.index("_run-agent") + 1:]
    assert pane_run.main(command[0], command[2:]) == 7
    assert orphans == [["_ended", "w1"]]
