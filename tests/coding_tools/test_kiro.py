"""Kiro CLI launch and V3 hook delivery without a Kiro installation."""

import io
import json
from contextlib import nullcontext

import pytest

from brindle import agents, git, providers, providers_install, tmux
from brindle.coding_tools import provider
from brindle.db import Agent, DB, Workspace
from brindle.profiles import Profile


@pytest.fixture
def launch(tmp_path, monkeypatch):
    setup = tmp_path / "coding-tools.json"
    setup.write_text(json.dumps({"kiro": {"auth": "login", "trust_worktree": True}}))
    monkeypatch.setattr(provider, "_setup_path", lambda: setup)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/kiro-cli")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "3.12.0")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    ctx = providers.LaunchContext("agent", Profile("test", "", "kiro", "Check the diff."), "--help",
                                  cwd=str(tmp_path), coding_mode="unattended", own_worktree=True)

    def start():
        argv = providers.get_provider("kiro").command(ctx)
        name = argv[argv.index("--agent") + 1]
        return argv, tmp_path / ".kiro" / "agents" / f"{name}.json"

    return start


def test_kiro_delivers_mail_through_selected_agent(launch, tmp_path, monkeypatch, capsys):
    from brindle import cli

    db = DB(":memory:")
    db.add_workspace(Workspace("ws", "/repo", "worker", "worktree", "task", "main", str(tmp_path), None, "pane", 0))
    db.add_agent(Agent("agent", "ws", "kiro", "kiro", None, "interactive", "processing", "", None, 0))
    monkeypatch.setattr(cli, "DB", lambda: db)
    argv, path = launch()
    assert argv[-2:] == ["--", "--help"]
    profile = json.loads(path.read_text())
    assert profile["mcpServers"]["brindle"]["env"]["BRINDLE_AGENT_ID"] == "agent"
    assert "@brindle" in profile["tools"] and "Check the diff." in profile["prompt"]
    hooks = {hook["trigger"]: hook["action"]["command"] for hook in profile["hooks"]}

    def run(trigger, session="current"):
        event = hooks[trigger].split("_hook ")[1].split()[0]
        payload = {"hook_event_name": trigger, "session_id": session}
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(payload)))
        cli.hook(event, agent="agent")
        return json.loads(capsys.readouterr().out)

    assert run("PermissionRequest") == {}
    assert db.get_agent("agent").status == "waiting"
    run("PostToolUse")
    assert db.get_agent("agent").status == "processing"
    db.enqueue("agent", "More work", None)
    assert run("Stop", "stale") == {}
    assert db.get_agent("agent").status == "processing"
    reply = run("Stop")
    assert reply["decision"] == "block" and "More work" in reply["reason"]
    assert db.pending_count("agent") == 0
    db.enqueue("agent", "Next task", None)
    assert run("Stop") == {}
    assert db.pending_count("agent") == 1
    assert db.get_agent("agent").status == "idle"
    assert profile["permissions"]["rules"] == [
        {"capability": "mcp", "match": ["brindle/*"], "effect": "allow"}
    ]


def test_kiro_refuses_modified_profile_on_relaunch(launch):
    _, path = launch()
    changed = json.loads(path.read_text())
    changed["hooks"] = []
    path.write_text(json.dumps(changed))
    with pytest.raises(provider.ComplianceError):
        launch()
    assert json.loads(path.read_text()) == changed


def test_kiro_login_scrubs_key_kept_by_profile(launch, tmp_path, monkeypatch):
    profiles = tmp_path / ".brindle" / "agents"
    profiles.mkdir(parents=True)
    (profiles / "worker.md").write_text("---\nprovider: kiro\napi_key_env: KIRO_API_KEY\n---\nWork.\n")
    ws = Workspace("ws", str(tmp_path), "worker", "worktree", "task", "main", str(tmp_path), None, "pane", 0)
    agent = Agent("agent", "ws", "worker", "kiro", None, "assign", "starting", "", None, 0)
    monkeypatch.setattr(agents, "agent_env", lambda *_: {})
    monkeypatch.setattr(tmux, "inherited_env", lambda _: {"KIRO_API_KEY": "fake"})
    assert "KIRO_API_KEY" not in agents._effective_window_env(agent, ws, m=None)
