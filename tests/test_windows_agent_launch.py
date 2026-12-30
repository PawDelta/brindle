"""Claude Code as a brindle agent on native Windows: from the launch command to
the hooks calling back, with no POSIX shell anywhere. Windows is forced, so
these run on every platform."""

import dataclasses
import io
import json
import os
import re
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from brindle import (active_ping, agents, autopilot, check_scope, checkpoint, config, coverage_map, demo, disk, entry, git,
                     history, intent, permissions, pidctl, provider_health, provider_homes, providers,
                     providers_install, quota, signin_pause, spawn, tmux, workspaces)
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

    monkeypatch.setenv("BRINDLE_HOME", os.path.join(ws.path, "another launch's"))

    def run(tool, payload):
        group = next(group for group in hooks["PreToolUse"] if re.fullmatch(group["matcher"], tool))
        args = group["hooks"][0]["args"][3:]
        monkeypatch.setattr(sys, "argv", ["brindle", *args])
        monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
        with pytest.raises(SystemExit) as done:
            entry.main()
        return done.value.code, capsys.readouterr().out

    code, out = run("PowerShell", json.dumps({
        "tool_name": "PowerShell", "permission_mode": "bypassPermissions",
        "tool_input": {"command": "iex $x"}, "cwd": ws.path,
    }))
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert os.environ["BRINDLE_HOME"] == home
    code, out = run("Workflow", json.dumps({"tool_name": "Workflow", "permission_mode": "bypassPermissions"}))
    assert code == 0 and out == ""
    # A check that breaks refuses the call: nobody is asked in this mode.
    monkeypatch.setattr(agents, "hook_main", lambda *a: 1 / 0)
    code, out = run("PowerShell", "{}")
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.variant("the only check that a launch fits Windows' 32767-character command line; the hooks test "
                     "builds the same argv without measuring it")
def test_a_session_with_a_long_system_prompt_fits_windows_command_line(db, ws):
    """A clone of a repo with long rule packs gave the supervisor a 37,596-character
    system prompt: Windows starts no command line over 32767 characters, so the
    pane's launcher couldn't start (WinError 206) and the session sat dead until
    a sweep paused it. The prompt goes in a file Claude Code reads."""
    profile = load_profile("supervisor")
    profile.prompt = "Follow the repo's rules. " * 1600
    argv = ClaudeCode().command(LaunchContext("w1", profile, "the task", mode="interactive", cwd=ws.path))
    assert len(subprocess.list2cmdline([sys.executable, "-P", "-m", "brindle", "_run-agent", "w1", "--", *argv])) < 32767
    kept = argv[argv.index("--append-system-prompt-file") + 1]
    with open(kept, encoding="utf-8") as f:
        assert f.read().startswith(profile.prompt)
    agents.forget_files(db.get_agent("w1"))     # the agent removed: its prompt goes with it
    assert not os.path.exists(kept)


@pytest.mark.parametrize("legacy_handoff", [False, pytest.param(True, marks=pytest.mark.variant(
    "A verified legacy supervisor handoff needs the fallback even when its saved task is below the preview budget"))])
def test_codex_switch_context_is_paged_when_its_windows_command_does_not_fit(db, ws, monkeypatch, legacy_handoff):
    from brindle import mcp_server, provider_switch, session_switch, sessions

    instruction = 'Check the quoted example: "' + '\\"' * 1800 + '"'
    if legacy_handoff:
        saved = sessions.handover_prompt(db, db.get_agent("w1"), instruction)
        agent = Agent("moved", ws.id, "supervisor", "codex", None, "interactive", "paused", "", None,
                      time.time(), task=saved)
        db.add_agent(agent)
        db.set_mark("w1", sessions.TRANSFERRED_TO, agent.id)
        assert len(saved.encode()) < provider_switch._prompt_budget()
    else:
        agent = Agent("moved", ws.id, "developer", "codex", "w1", "assign", "paused", "", None,
                      time.time(), task="Update the guide")
        db.add_agent(agent)
        db.set_mark(agent.id, session_switch.MOVED_WORKER, "w1")
        message_id = db.enqueue(agent.id, instruction, "w1")
        db.mark_delivered(message_id)
    profile = load_profile(agent.profile)
    profile.prompt = "Follow the repo's rules. " * 710
    monkeypatch.setattr(agents, "_profile_for", lambda *args: profile)
    monkeypatch.setattr(agents, "launch_blockers", lambda *args, **kwargs: [])
    monkeypatch.setattr(providers, "trust_codex_project", lambda *args: None)
    monkeypatch.setattr("brindle.prompt_answer.finish_launch", lambda *args: None)
    monkeypatch.setattr(agents, "_detach", lambda *args: None)
    opened = []

    def open_window(db, agent, ws, name, argv, watch, **kwargs):
        opened.append(argv)
        return "%8"

    monkeypatch.setattr(agents, "_open_window", open_window)
    provider = providers.Codex()
    fresh = agents._fresh_start_prompt(db, agent, ws, provider, agents.RESUME_NOTE)
    oversized = provider.command(LaunchContext(agent.id, profile, fresh, cwd=ws.path, mode=agent.mode))
    [spilled] = providers.task_files(oversized)     # too long: Codex.command alone would use a file
    with open(spilled, encoding="utf-8") as f:
        assert instruction in f.read()

    agents._launch_resolved(db, agent, ws, prompt=fresh, resume=None, watch_pane=False, model_checked=True)

    [argv] = opened
    assert providers._fits_windows(agent.id, argv) and instruction not in argv[-1]
    monkeypatch.setenv("BRINDLE_AGENT_ID", agent.id)
    if legacy_handoff:
        assert "read_messages(handoff_offset=0)" in argv[-1]
        assert agent.task in mcp_server.read_messages(handoff_offset=0)
        return
    assert agent.task in argv[-1]
    through = int(re.search(r"read_messages\(history_through=(\d+)\)", argv[-1])[1])
    assert mcp_server.read_messages(history_through=through, message_id=message_id) == instruction


LONG_TASK = "".join(f'line {i}: "quoted" %PATH% ^caret^ & | < > naïve 日本語 ☃\n' for i in range(1800))[:100_000]


@pytest.mark.parametrize("name", [
    pytest.param("codex", marks=pytest.mark.variant(
        "Codex leads its argument with the profile prompt and takes the task file in its own sandbox profile")),
    pytest.param("opencode", marks=pytest.mark.variant(
        "OpenCode takes the task after --prompt and its permissions in the environment; unasked, its plugin decides")),
])
def test_a_long_first_message_reaches_the_other_clis_on_windows(db, ws, tmp_path, monkeypatch, name):
    """The text goes through a private file, exactly as it would have been passed,
    and the CLI is let read it: without a prompt nobody would answer."""
    import tomllib

    from brindle import codex_hook, opencode

    worktree = str(tmp_path / "worktree")     # brindle's home, and so the file, is outside it
    os.mkdir(worktree)
    db.conn.execute("UPDATE workspaces SET path=?, repo_root=?", (worktree, worktree))
    monkeypatch.setattr(providers, "_codex_layers", lambda cwd: [])     # no CLI is run
    monkeypatch.setattr(codex_hook, "launch_flags", lambda *a, **k: [])
    cli = providers.get_provider(name)
    ctx = LaunchContext("w1", load_profile("developer"), LONG_TASK, mode="assign")
    with monkeypatch.context() as m:     # as the command line would have carried it
        m.setattr(pidctl, "WINDOWS", False)
        whole = cli.command(ctx)[-1]
    assert LONG_TASK in whole

    argv = cli.command(ctx)

    assert providers._fits_windows("w1", argv)
    [path] = providers.task_files(argv)
    assert argv[-1] == providers._task_pointer(path)
    with open(path, encoding="utf-8", newline="") as f:
        assert f.read() == whole
    folder = os.path.dirname(path)
    # Resumed with nothing new to say, it can read the file its conversation names.
    resumed = dataclasses.replace(ctx, initial_prompt="", resume="s1")
    argv = cli.command(resumed)
    assert not providers.task_files(argv)
    if name == "codex":
        old = os.path.join(os.path.dirname(folder), "w1-0123456789ab.md")     # where 0.6.24 kept it
        for kept in (old, os.path.join(folder, "w1-ba9876543210.md")):
            with open(kept, "w", encoding="utf-8") as f:
                f.write("an earlier task")
        [table] = [a.split("=", 1)[1] for a in cli.command(resumed)
                   if a.startswith(f"permissions.{providers.CODEX_PROFILE}.filesystem=")]
        # The folder once, however many files it holds: a line naming each would in time not start.
        assert {p for p, access in tomllib.loads(f"t={table}")["t"].items() if access == "read"} == {folder, old}
        ctx.mode = "doc_question"     # it may run no command, so it couldn't read the file
        with pytest.raises(agents.AgentError):
            cli.command(ctx)
    else:
        config_env = next(a for a in argv if a.startswith("OPENCODE_CONFIG_CONTENT="))
        rules = json.loads(config_env.split("=", 1)[1])["permission"]["external_directory"]
        assert rules[os.path.realpath(folder) + "/*"] == "allow" and os.listdir(folder) == [os.path.basename(path)]
        set_local(worktree, "permission_policy", "on")
        monkeypatch.setenv(opencode.UNASKED_ENV, "1")
        assert agents.permission_request_decision(db, db.get_agent("w1"), {
            "tool": "read", "args": {"filePath": path}}, provider="opencode") is None
    providers.forget_tasks("w1")
    assert not os.path.exists(path)


@pytest.mark.parametrize("task, inline", [
    pytest.param(LONG_TASK, False, id="long", marks=pytest.mark.variant(
        "newlines, quotes, %VAR%, carets and non-ASCII that a file not written byte for byte would change")),
    # Emoji, sized below to fit the budget in characters: CreateProcessW counts UTF-16 units, two each.
    pytest.param(None, False, id="non-BMP", marks=pytest.mark.variant(
        "a task measured in characters, not UTF-16 units, stays inline and fails to launch")),
    pytest.param("the task", True, id="short", marks=pytest.mark.variant(
        "a short task that went to a file would read its pointer, not its task, on the command line")),
])
def test_a_task_of_any_length_reaches_claude_code_on_windows(db, ws, monkeypatch, task, inline):
    """Windows starts no command line over 32767 UTF-16 units, and the task was the
    last argument of Claude Code's: a long one failed to launch (WinError 206). It
    goes to Claude Code through a private file instead, byte for byte, kept when the
    CLI exits (the session is paused, and may resume); a short one stays on the
    command line."""
    from brindle import pane_run

    profile = load_profile("developer")
    if task is None:
        rest = ClaudeCode().command(LaunchContext("w1", profile, "", mode="assign", cwd=ws.path))
        task = "\U0001F600" * (providers.WINDOWS_COMMAND_LINE - len(spawn.command_line(pane_run.argv("w1", rest))) - 100)
    argv = ClaudeCode().command(LaunchContext("w1", profile, task, mode="assign", cwd=ws.path))
    line = spawn.command_line(pane_run.argv("w1", argv))
    assert len(line.encode("utf-16-le", "surrogatepass")) // 2 < 32767
    files = providers.task_files(argv)
    assert (argv[-1] == task) is inline and bool(files) is not inline
    if inline:
        return
    [path] = files
    with open(path, encoding="utf-8", newline="") as f:
        assert f.read() == task
    # Read without a permission prompt nobody would answer, by one rule however many there are:
    # a line naming each would in time not start.
    providers._task_file("w1", "a later task")
    resumed = ClaudeCode().command(LaunchContext("w1", profile, "", mode="assign", cwd=ws.path, resume="s1"))
    tasks = providers._rule_path(str(providers._task_folder()))
    for launch in (argv, resumed):
        rules = [r for r in launch[launch.index("--allowedTools") + 1].split(",") if tasks in r]
        assert rules == [f"Read({tasks}/**/w1-*.md)"]
    # The CLI exits (the session pauses): a resume says only to continue, so the file stays.
    monkeypatch.setattr(spawn.signal, "signal", lambda *a: None)
    assert pane_run.main("-", [sys.executable, "-c", "", *argv[1:]]) == 0
    assert os.path.exists(path)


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
    answers = [OSError("busy"), subprocess.CompletedProcess([], 1, "2.1.139", ""),
               subprocess.CompletedProcess([], 0, "2.1.139 (Claude Code)", "")]

    def read(argv, **kw):
        answer = answers.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    monkeypatch.setattr(spawn, "read", read)
    assert providers_install.probe_version(str(exe)) is None
    assert providers_install.probe_version(str(exe)) is None     # a failed run's version doesn't count
    assert providers_install.probe_version(str(exe)) == "2.1.139"     # else no launch until the file changed


def test_a_claude_code_that_would_skip_the_hooks_is_not_launched(ws, monkeypatch):
    monkeypatch.setattr(providers_install, "probe_version", lambda path: "2.1.138")
    ctx = LaunchContext("w1", load_profile("developer"), "the task", mode="assign", cwd=ws.path)
    with pytest.raises(providers.ClaudeTooOld):
        ClaudeCode().command(ctx)


def test_an_agent_starts_and_ends_with_no_posix_shell(db, ws, tmp_path, monkeypatch):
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

    # OpenCode's settings come in front of it, as `env NAME=value`: Windows has no `env` to run.
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SETTINGS", "")
    reads = "import os, sys; sys.exit(5 if os.environ['SETTINGS'] == '{\"a\": \"b=c\"}' else 6)"
    assert pane_run.main("-", ["env", 'SETTINGS={"a": "b=c"}', sys.executable, "-c", reads]) == 5


@pytest.fixture
def no_posix(monkeypatch):
    """``os`` as it is on Windows, where these are missing. Not fchmod: private files
    are made by private_file, which follows the host it runs on whatever a test acts out
    (0600 by fchmod off Windows, an ACL on it); scripts/check_posix_only.py refuses an
    unguarded fchmod anywhere else, and on Windows these tests run without it."""
    for name in ("getuid", "getgid", "mkfifo", "O_NOFOLLOW"):
        monkeypatch.delattr(os, name, raising=False)
    monkeypatch.setattr(pidctl, "WINDOWS", True)


def test_a_send_waits_without_fifos(brindle_home, no_posix, monkeypatch):
    monkeypatch.setattr(active_ping, "_now", lambda: 0.0)     # a slow runner can't use up the wait
    checks = iter([False, True])
    active_ping._wait_for(lambda: next(checks), 0.05)
    assert next(checks, None) is None     # it waited, then looked again


@pytest.mark.variant("native Windows has no os.getuid: rotating the log raised AttributeError")
def test_a_log_is_rotated_without_uids(brindle_home, no_posix, monkeypatch):
    monkeypatch.setattr(disk, "retention", lambda: disk.Retention(log_mb=1))
    home = config.brindle_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "ollama.log").write_bytes(b"y\n" * disk.MB)
    disk.retain()
    assert (home / "ollama.log").stat().st_size == 0
    assert (home / "ollama.log.1").read_bytes() == b"y\n" * disk.MB


@pytest.mark.variant("O_NOFOLLOW is absent on Windows and the slot must still be written; its Windows branch is what it checks; on the Linux coverage run it reaches only lines other tests reach")
def test_an_intent_is_kept_without_nofollow(tmp_path, no_posix):
    with intent._slot(tmp_path / "slot", block=True) as slot:
        slot.write("1")
    assert (tmp_path / "slot").read_text() == "1"


@pytest.mark.variant("native Windows has no os.fchmod: the archive raised and the workspace could never be removed")
def test_a_finished_workspace_is_archived_without_fchmod(db, ws, no_posix):
    assert history.archive(db, ws, db.list_agents(ws.id), "workspace removed")     # else it could never be removed


@pytest.mark.variant("native Windows has no os.fchmod: saving the sign-in pause raised AttributeError")
def test_a_signin_pause_is_kept_without_fchmod(brindle_home, no_posix):
    signin_pause._save({"unowned": ["w1"]})
    assert json.loads(signin_pause._path().read_text()) == {"unowned": ["w1"]}


@pytest.mark.variant("the copy without O_NOFOLLOW must keep the bytes (CRLF) as they are; its Windows branch is what it checks; on the Linux coverage run it reaches only lines other tests reach")
def test_the_persons_instructions_are_copied_without_nofollow(tmp_path, no_posix):
    (tmp_path / "CLAUDE.md").write_bytes(b"Be brief.\r\n")
    provider_homes._copy(tmp_path, tmp_path / "ours", "CLAUDE.md")
    assert (tmp_path / "ours" / "CLAUDE.md").read_bytes() == b"Be brief.\r\n"


@pytest.mark.variant("a junction is not a symlink to os.path.islink, so the copy needs its own refusal; its Windows branch is what it checks; on the Linux coverage run it reaches only lines other tests reach")
def test_nothing_is_copied_through_a_junction(tmp_path, monkeypatch):
    agents_folder = tmp_path / "agents"
    agents_folder.mkdir()
    (agents_folder / "a.md").write_bytes(b"theirs")
    real = os.lstat

    def lstat(path, *args, **kwargs):      # as Windows shows a junction: a folder with this tag
        st = real(path, *args, **kwargs)
        return SimpleNamespace(st_mode=st.st_mode, st_reparse_tag=0xA0000003) if path == agents_folder else st

    monkeypatch.setattr(os, "lstat", lstat)
    provider_homes._copy(tmp_path, tmp_path / "ours", "agents/a.md")
    assert not (tmp_path / "ours").exists()


def test_a_limits_reset_time_is_told_without_glibcs_strftime(monkeypatch):
    real = time.strftime

    def strftime(form, *args):
        if "%-" in form:
            raise ValueError("Invalid format string")       # as Windows' does
        return real(form, *args)

    nine = time.mktime((2030, 1, 2, 9, 5, 0, 0, 0, -1))
    monkeypatch.setattr(time, "strftime", strftime)
    monkeypatch.setattr(quota, "_key_billed", lambda provider, *, auth=None: False)
    monkeypatch.setattr(quota, "_non_subscription_route", lambda provider, **kw: False)
    monkeypatch.setattr(quota, "get", lambda provider, **kw: quota.Quota(provider, [quota.Window(95.0, nine, 300)]))
    # Every assign ends with these notes.
    assert "9:05am" in quota.note("claude")
    assert "9:05am" in autopilot.usage_note({"window": "five_hour", "used": 95.0, "resets_at": nine})
    assert " 9:05am" in checkpoint.instruction(provider_health.Health("low", nine))


def test_repository_hooks_are_forwarded_without_symlinks(repo, tmp_path, monkeypatch):
    def refused(*args, **kwargs):
        raise OSError("A required privilege is not held by the client")

    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-commit").write_bytes(b"#!/bin/sh\necho pre-commit > hook-runs\n")
    (hooks / "pre-commit").chmod(0o755)
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(type(hooks), "symlink_to", refused)

    git.install_attribution_hook(repo)

    message = tmp_path / "message"
    message.write_text("A change\n\n🤖 Generated with Claude Code\n", encoding="utf-8")
    git.run(["commit", "--allow-empty", "-F", str(message)], repo)
    assert (repo / "hook-runs").read_text().strip() == "pre-commit"
    assert git.out(["log", "-1", "--format=%B"], repo).strip() == "A change"


def test_an_ended_practice_run_leaves_at_most_a_folder_psmux_is_in(db, brindle_home, monkeypatch):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    root = brindle_home / "demo" / "textkit-1"
    (root / ".git").mkdir(parents=True)
    git_object = root / ".git" / "object"
    git_object.write_text("as git leaves its objects")
    git_object.chmod(0o444)
    db.add_workspace(Workspace("w-1", str(root), "main", "root", "main", None, str(root), None, "brindle_demo", 1.0))
    holding, in_use = ["brindle_demo"], True
    monkeypatch.setattr(tmux, "kill_session", lambda name: name in holding and holding.remove(name))

    def rmtree(path):       # as Windows refuses, on any platform
        assert not holding and os.access(git_object, os.W_OK)
        if not in_use:
            git_object.unlink()
            git_object.parent.rmdir()
        raise PermissionError(13, "in use by another process", str(path))      # psmux's spare server's folder

    monkeypatch.setattr(demo.shutil, "rmtree", rmtree)
    with pytest.raises(agents.AgentError):      # files left: not ended, and it can be asked again
        demo.end(db)
    assert db.get_workspace("w-1")
    in_use = False
    assert demo.end(db) == [root]
    assert not any(root.iterdir()) and db.get_workspace("w-1") is None
    assert demo.end(db) == [] and not root.exists()
