import io
import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from brindle import agents, cli, git, providers, providers_install, tmux
from brindle.coding_tools import copilot, provider
from brindle.db import Agent, DB, Workspace
from brindle.pro.managed_models import Managed
from brindle.profiles import Profile


@pytest.fixture
def launch(tmp_path, monkeypatch):
    setup = tmp_path / "coding-tools.json"
    setup.write_text(json.dumps({"copilot": {"auth": "individual_pat", "trust_worktree": True}}))
    monkeypatch.setattr(provider, "_setup_path", lambda: setup)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/copilot")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "1.0.129")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    read = copilot.read_object
    monkeypatch.setattr(copilot, "read_object", lambda p: {} if p.name == "managed-settings.json" else read(p))
    env = {"COPILOT_GITHUB_TOKEN": "fake-personal-token", "GH_TOKEN": "stray",
           "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    return providers.LaunchContext("agent", Profile("test", "", "copilot", "Review $HOME changes"), "work",
                                   cwd=str(tmp_path), coding_mode="attended", own_worktree=True, coding_env=env)


def test_copilot_launch_and_turn_delivery(launch, monkeypatch, capsys):
    tool = providers.get_provider("copilot")
    argv = tool.command(launch)
    legacy = Path(launch.cwd) / copilot.PLUGIN / "instructions.json"
    legacy.write_text(json.dumps({"prompt": "Old instructions"}), encoding="utf-8")
    assert tool.command(launch) == argv
    assert not legacy.exists()
    assert "fake-personal-token" not in str(argv) and "GH_TOKEN=" in argv
    options = dict(arg.split("=", 1) for arg in argv if arg.startswith("--") and "=" in arg)
    assert options["--interactive"] == launch.initial_prompt
    server = json.loads(options["--additional-mcp-config"])["mcpServers"]["brindle"]
    assert server["env"]["BRINDLE_AGENT_ID"] == launch.agent_id and "*" in server["tools"]
    plugin = Path(options["--plugin-dir"])
    manifest = json.loads((plugin / "plugin.json").read_text())
    hooks = json.loads((plugin / manifest["hooks"]).read_text())["hooks"]
    assert "copilot-agentStop" in hooks["agentStop"][0]["command"]
    db = DB(":memory:")
    db.add_workspace(Workspace("workspace", launch.cwd, "root", "root", "main", None, launch.cwd, None, "pane", 0))
    agent = Agent("agent", "workspace", "copilot", "copilot", None, "assign", "processing", "", None, 0)
    db.add_agent(agent)
    startup = tool.spec.hook_main(db, agent.id, "copilot-sessionStart", '{"sessionId":"s"}')
    assert launch.profile.prompt in startup["additionalContext"]
    current = Path(launch.cwd) / copilot.RULES / "AGENTS.md"
    kept = current.rename(current.with_name("kept"))        # a pane launched before brindle wrote that file
    legacy.write_text(json.dumps({"prompt": "Old instructions"}), encoding="utf-8")
    startup = tool.spec.hook_main(db, agent.id, "copilot-sessionStart", '{"sessionId":"s"}')
    assert "Old instructions" in startup["additionalContext"]
    legacy.unlink()
    kept.rename(current)
    db.enqueue(agent.id, "Check the queue", None)
    monkeypatch.setattr(cli, "DB", lambda: db)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"sessionId":"s","stop_hook_active":false}'))
    cli.hook("copilot-agentStop", agent=agent.id)
    reply = json.loads(capsys.readouterr().out)
    assert reply["decision"] == "block" and "Check the queue" in reply["reason"]
    assert db.pending_count(agent.id) == 0
    db.enqueue(agent.id, "Later", None)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"sessionId":"s","stop_hook_active":true}'))
    cli.hook("copilot-agentStop", agent=agent.id)
    assert db.pending_count(agent.id) == 1 and db.get_agent(agent.id).status == "idle"


def test_copilot_pane_keeps_only_the_personal_token(launch, monkeypatch):
    ws = Workspace("workspace", launch.cwd, "root", "root", "main", None, launch.cwd, None, "pane", 0)
    agent = Agent("agent", ws.id, "copilot", "copilot", None, "assign", "starting", "", None, 0)
    monkeypatch.setattr(agents, "_guarded_profile", lambda *_: launch.profile)
    monkeypatch.setattr(agents, "agent_env", lambda *_: {})
    monkeypatch.setattr(tmux, "inherited_env", lambda _: launch.coding_env)
    effective = agents._effective_window_env(agent, ws, m=None)
    assert effective.get("COPILOT_GITHUB_TOKEN") == launch.coding_env["COPILOT_GITHUB_TOKEN"]
    assert "GH_TOKEN" not in effective
    denied = agents._effective_window_env(agent, ws, m=Managed("org", None, deny_personal_keys=True))
    assert "COPILOT_GITHUB_TOKEN" not in denied
    # Neither a scrubbed pane nor a stray GitHub CLI token permits fallback login.
    for env in (denied, {"GH_TOKEN": "stray"}):
        launch.coding_env = env
        with pytest.raises(provider.ComplianceError):
            providers.get_provider("copilot").command(launch)


def test_copilot_refuses_byok_registry(launch, tmp_path):
    folder = tmp_path / ".copilot"
    folder.mkdir()
    (folder / "providers.json").write_text('{"providers":{"other":{}}}')
    with pytest.raises(provider.ComplianceError):
        providers.get_provider("copilot").command(launch)


@pytest.mark.parametrize("settings", [{"disableAllHooks": True}, {"disabledMcpServers": ["brindle"]}])
def test_copilot_refuses_disabled_integration(launch, tmp_path, settings):
    folder = tmp_path / ".copilot"
    folder.mkdir()
    (folder / "settings.json").write_text(json.dumps(settings))
    with pytest.raises(provider.ComplianceError):
        providers.get_provider("copilot").command(launch)
