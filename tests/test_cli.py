import json
import time

import pytest
from typer.testing import CliRunner

from brindle import workspaces
from brindle.cli import app
from brindle.db import Agent
from brindle.doctor import _version as doctor_version

from conftest import sh
from portable import py


def test_init_no_false_warnings(repo, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from brindle import doctor, providers

    binary = tmp_path / "installed-cli"
    binary.touch()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(providers, "which_cli", lambda name: str(binary))
    monkeypatch.setattr(doctor, "_version", doctor_version)
    monkeypatch.setattr(doctor, "_probe_cache", {})
    monkeypatch.setattr(doctor, "_probe_pending", set())
    read = doctor.spawn.read

    def read_version(argv, **kwargs):
        if argv[0] == str(binary):
            return SimpleNamespace(returncode=0, stdout="1.2.3\n", stderr="")
        return read(argv, **kwargs)

    monkeypatch.setattr(doctor.spawn, "read", read_version)
    steps = doctor._steps
    tools = {doctor.mux_name(), "claude", "codex"}
    monkeypatch.setattr(doctor, "_steps", lambda root, db: [
        step for step in steps(root, db) if step[0] in tools
    ])

    result = CliRunner().invoke(app, ["init", "--yes"])

    assert result.exit_code == 0, result.output
    assert "unavailable" not in result.output, result.output
    assert not any(line.startswith("! ") and line.split()[1] in tools
                   for line in result.output.splitlines()), result.output


@pytest.mark.parametrize("command", [[], pytest.param(["start", "--no-attach"], marks=pytest.mark.variant(
    "the explicit start command must migrate the deprecated flag just like the root command"))])
@pytest.mark.parametrize("flag", ["--no-autopilot"])
def test_deprecated_driver_flags_still_start_a_goal_session(db, repo, monkeypatch, command, flag):
    from brindle import agents, cli, config

    monkeypatch.chdir(repo)
    config.set_local(str(repo), "autopilot", False)
    monkeypatch.setattr(cli, "_resolve_supervisor", lambda *a, **k: "claude")
    for name in ("_preflight", "_trust_codex_hook", "_pause_transferred", "_check_updates",
                 "_cull_detached", "_local_models_detached", "_settings_sync_detached", "_attach"):
        monkeypatch.setattr(cli, name, lambda *a, **k: None)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    monkeypatch.setattr(agents, "_launch", lambda *a, **k: None)
    result = CliRunner().invoke(app, [*command, flag, "--yes"])
    assert result.exit_code == 0, result.output
    roots = db.conn.execute("SELECT root_id FROM autopilot").fetchall()
    assert len(roots) == 1
    assert db.get_agent(roots[0][0]).profile == "supervisor"
    assert db.get_autopilot(roots[0][0]).enabled
    assert config.load_repo_config(str(repo)).autopilot


@pytest.mark.variant("guards the suite against launching the real agent CLI")
@pytest.mark.parametrize("argv, override", [
    (["/usr/bin/env", "-u", "X", "A=b", "--", "codex"], None),
    (["brindle", "_headless", "abc"], "/usr/bin/true"),
])
def test_unmocked_agent_cli_launch_raises(argv, override, monkeypatch, tmp_path):
    import subprocess

    from brindle import tmux

    if override:
        monkeypatch.setenv("BRINDLE_CLAUDE_BIN", override)
    launch = ((lambda: tmux.new_window("s", "w", str(tmp_path), argv)) if "_headless" in argv
              else (lambda: subprocess.Popen(argv)))
    with pytest.raises(AssertionError, match="test_unmocked_agent_cli_launch_raises"):
        launch()


@pytest.mark.parametrize("command", [[], ["new", "feat/provider"]])
@pytest.mark.parametrize("flag", ["--supervisor"])
def test_supervisor_provider_rejects_worker_only_cli(db, repo, monkeypatch, command, flag):
    monkeypatch.chdir(repo)
    # Native is a worker provider; either spelling must reach supervisor validation.
    result = CliRunner().invoke(app, [*command, flag, "native"])
    assert result.exit_code == 1, result.output
    assert result.exception is not None and isinstance(result.exception, SystemExit)


@pytest.mark.variant("JSON workspace status must report dirty files and an exited agent without a tmux window")
def test_ls_json(db, repo, monkeypatch):
    ws = workspaces.create(db, str(repo), "feat/x").workspace
    sh("echo change >> app.py && touch new.txt", ws.path)
    db.add_agent(Agent("a1", ws.id, "developer", "claude", None, "interactive", "idle", "", None, time.time()))

    monkeypatch.chdir(repo)
    res = CliRunner().invoke(app, ["ls", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert len(data) == 1
    entry = data[0]
    assert set(entry) == {"id", "name", "branch", "base_branch", "path", "ahead", "behind", "dirty", "agents"}
    assert entry["id"] == ws.id and entry["name"] == "feat-x"
    assert entry["branch"] == "feat/x" and entry["base_branch"] == "main"
    assert entry["path"] == ws.path
    assert (entry["ahead"], entry["behind"], entry["dirty"]) == (0, 0, 2)
    # No tmux window, so the agent reads as exited.
    assert entry["agents"] == [
        {"id": "a1", "profile": "developer", "provider": "claude", "status": "exited", "mode": "interactive",
         "role": "developer", "surface": "terminal", "accepts_files": True, "model_display": "Claude"}
    ]


def test_rm_survives_a_missing_base_branch(db, repo, monkeypatch):
    sh("git branch tmp-base", repo)
    ws = workspaces.create(db, str(repo), "feat/x", "tmp-base", fetch=False).workspace
    sh("git branch -D tmp-base", repo)  # the base is gone, so git.status raises

    monkeypatch.chdir(repo)
    res = CliRunner().invoke(app, ["rm", ws.id])
    assert res.exit_code == 0, res.output
    assert "removed" in res.output
    assert db.get_workspace(ws.id) is None


_BOOM = py("print('boom'); raise SystemExit(1)")


@pytest.mark.parametrize("check,pushed,said", [   # each a line cmd.exe and /bin/sh run alike
    pytest.param(_BOOM, False, f"checks failed: {_BOOM}", marks=pytest.mark.variant(
        "a failed check must prevent opening or pushing a pull request")),
    ("git -c user.name=a -c user.email=a@a commit --allow-empty -qm moved", False, "changed while its checks ran"),
    (py("import subprocess,sys; ok = 'fixed' in open('app.py').read(); "      # passes only dirty
        "subprocess.run(['git','checkout','-q','app.py']); sys.exit(not ok)"), False, "uncommitted changes"),
    (py("pass"), True, ""),
], ids=["fails", "head-moves", "dirty-start", "passes"])
def test_pr_runs_the_checks_before_pushing(db, repo, monkeypatch, check, pushed, said):
    from brindle import config

    ws = workspaces.create(db, str(repo), "feat/x").workspace
    config.set_local(str(repo), "checks", [check])
    if "dirty" in said or "fixed" in check:
        sh("echo fixed >> app.py", ws.path)
    verified = sh("git rev-parse HEAD", ws.path)
    opened = []

    def fake_pull_request(ws, title, draft, **kw):
        opened.append(kw["sha"])    # a commit landing now must not be what is pushed
        sh("git -c user.name=a -c user.email=a@a commit --allow-empty -qm late", ws.path)
        return "https://gh.test/pr/1"

    monkeypatch.setattr(workspaces, "pull_request", fake_pull_request)
    monkeypatch.setattr(workspaces, "keeps_merged_branches", lambda root: False)
    monkeypatch.chdir(ws.path)
    res = CliRunner().invoke(app, ["pr"])
    assert (opened == [verified], res.exit_code == 0) == (pushed, pushed) and said in res.output


def test_app_command_opens_the_app_or_prints_the_download_url(monkeypatch):
    import subprocess
    import sys

    from brindle import cli, providers

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(providers, "is_wsl", lambda: False)
    runs = []
    no_opener = []

    def run(cmd, **kw):
        runs.append(cmd)
        if no_opener:
            raise OSError("no opener")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    installed = CliRunner().invoke(cli.app, ["app"])
    assert runs == [["xdg-open", "brindle://"]]
    assert cli.APP_DOWNLOAD_URL not in installed.output

    no_opener.append(True)
    missing = CliRunner().invoke(cli.app, ["app"])
    assert cli.APP_DOWNLOAD_URL in missing.output


def test_app_command_on_wsl_without_windows_app_prints_download(monkeypatch):
    import subprocess
    import sys

    from brindle import cli, providers

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(providers, "is_wsl", lambda: True)
    monkeypatch.setattr(cli.os.path, "isfile", lambda path: False)

    def run(cmd, **kw):
        output = {
            "cmd.exe": "C:\\Users\\tester\\AppData\\Local\r\n",
            "wslpath": "/mnt/c/Users/tester/AppData/Local\n",
        }.get(cmd[0], "")
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    def launch(*args, **kwargs):
        pytest.fail("an absent Windows app must not be launched")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", launch)
    result = CliRunner().invoke(cli.app, ["app"])
    assert result.exit_code == 0
    assert cli.APP_DOWNLOAD_URL in result.output
    assert "opened" not in result.output


def test_app_command_on_macos_opens_the_engines_own_bundle_by_path(monkeypatch):
    import subprocess
    import sys

    from brindle import cli

    bundle = "/Volumes/Build/brindle.app"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "executable", f"{bundle}/Contents/Resources/engine/bin/python")
    runs = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    res = CliRunner().invoke(cli.app, ["app"])
    assert runs == [["open", bundle]]
    assert "opened the brindle app" in res.output
