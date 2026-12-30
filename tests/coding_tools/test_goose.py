"""Goose launch and turn-end delivery with a fake vendor binary."""

import io
import json
import shlex
from contextlib import nullcontext

import pytest

from brindle import agents, cli, git, keystore, providers, providers_install, tmux
from brindle.coding_tools import provider
from brindle.db import Agent, DB, Workspace
from brindle.profiles import Profile


@pytest.fixture
def launch(tmp_path, monkeypatch):
    setup = tmp_path / "coding-tools.json"
    setup.write_text(json.dumps({"goose": {"auth": "local", "trust_worktree": True}}))
    monkeypatch.setattr(provider, "_setup_path", lambda: setup)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/goose")
    monkeypatch.setattr(providers_install, "turned_off", lambda _: False)
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "1.64.0")
    monkeypatch.setattr(providers, "brindle_invocation", lambda: ["/Brindle App/brindle"])
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())

    def start(selected="ollama", agent_id="agent"):
        ctx = providers.LaunchContext(agent_id, Profile("test", "", "goose", "Check the diff."), "Check it",
                                      cwd=str(tmp_path), coding_mode="unattended", own_worktree=True,
                                      coding_env={"GOOSE_PROVIDER": selected})
        return providers.get_provider("goose").command(ctx)

    return start


def test_goose_configures_reporting_and_delivers_pending_mail(launch, tmp_path, monkeypatch, capsys):
    argv = launch()
    extension = argv[argv.index("--with-extension") + 1]
    name, command = extension.split(":", 1)
    mcp_args = shlex.split(command)
    assert name == "brindle"
    assert "BRINDLE_AGENT_ID=agent" in mcp_args
    assert mcp_args[-2:] == ["/Brindle App/brindle", "mcp"]

    db = DB(":memory:")
    db.add_workspace(Workspace("ws", "/repo", "worker", "worktree", "task", "main", str(tmp_path), None, "pane", 0))
    db.add_agent(Agent("agent", "ws", "goose", "goose", None, "interactive", "processing", "", None, 0))
    monkeypatch.setattr(cli, "DB", lambda: db)
    monkeypatch.setattr(agents, "mark_baseline", lambda *_: None)
    for assignment in argv[1:argv.index("/vendor/bin/goose")]:
        monkeypatch.setenv(*assignment.split("=", 1))
    path = tmp_path / ".agents/plugins/brindle-goose/hooks/hooks.json"
    hooks = json.loads(path.read_text())["hooks"]

    def run(trigger, session="goose-session"):
        hook = hooks[trigger][0]["hooks"][0]["command"]
        event = hook.split("_hook ")[1].split()[0]
        payload = {"event": trigger, "session_id": session}
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(payload)))
        cli.hook(event, agent="agent")
        return json.loads(capsys.readouterr().out)

    run("SessionStart")
    assert db.get_agent("agent").session_ref == "goose-session"
    db.enqueue("agent", "More work", None)
    run("Stop", "old-session")
    assert db.pending_count("agent") == 1
    assert run("Stop")["decision"] == "block"
    assert db.pending_count("agent") == 0
    db.enqueue("agent", "Next task", None)
    run("Stop")
    assert db.pending_count("agent") == 1
    assert db.get_agent("agent").status == "idle"


def test_goose_refuses_subscription_provider(launch, tmp_path):
    with pytest.raises(provider.ComplianceError):
        launch("claude-code")
    assert not (tmp_path / ".agents").exists()


@pytest.mark.parametrize(("auth", "inherited"), [
    pytest.param(
        "api_key", {"GOOSE_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "fake"},
        marks=pytest.mark.variant("The API key must survive when the provider selector comes only from tmux"),
    ),
    pytest.param(
        "cloud", {"GOOSE_PROVIDER": "bedrock", "AWS_ACCESS_KEY_ID": "fake", "AWS_SECRET_ACCESS_KEY": "fake"},
        marks=pytest.mark.variant("Bedrock uses AWS credential names distinct from the API key route"),
    ),
])
def test_goose_keeps_inherited_credentials(tmp_path, monkeypatch, auth, inherited):
    setup = tmp_path / "coding-tools.json"
    setup.write_text(json.dumps({"goose": {"auth": auth}}))
    monkeypatch.setattr(provider, "_setup_path", lambda: setup)
    monkeypatch.setattr(agents, "agent_env", lambda *_: {})
    monkeypatch.setattr(tmux, "inherited_env", lambda _: inherited)
    monkeypatch.setattr(keystore, "prompts_allowed", lambda: False)
    ws = Workspace("ws", str(tmp_path), "worker", "worktree", "task", "main", str(tmp_path), None, "pane", 0)
    agent = Agent("agent", "ws", "worker", "goose", None, "assign", "starting", "", None, 0)

    assert inherited.items() <= agents._effective_window_env(agent, ws, m=None).items()


def test_goose_rebinds_owned_hooks_but_preserves_foreign_settings(launch, tmp_path, monkeypatch):
    path = tmp_path / ".agents/plugins/brindle-goose/hooks/hooks.json"
    launch()
    old_settings = json.loads(path.read_text())
    launch(agent_id="other-agent")
    settings = json.loads(path.read_text())
    assert settings != old_settings

    monkeypatch.setattr(providers, "brindle_invocation", lambda: ["/Moved App/brindle"])
    launch(agent_id="other-agent")
    moved_settings = json.loads(path.read_text())
    assert moved_settings != settings
    settings = moved_settings
    settings["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "external-hook"}]})
    path.write_text(json.dumps(settings))
    with pytest.raises(provider.ComplianceError):
        launch()
    assert json.loads(path.read_text()) == settings
