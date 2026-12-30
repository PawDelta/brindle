"""Crush CLI launch and hook delivery without a Crush installation."""

import io
import json
import shlex
from contextlib import nullcontext

import pytest

from brindle import agents, git, providers, providers_install, tmux
from brindle.coding_tools import crush, provider
from brindle.db import Agent, DB, Workspace
from brindle.pro.managed_models import Managed
from brindle.profiles import Profile


@pytest.fixture
def launch(tmp_path, monkeypatch):
    setup = tmp_path / "coding-tools.json"
    monkeypatch.setattr(provider, "_setup_path", lambda: setup)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/crush")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "1.2.1")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())

    def start(auth="api_key", env={"ANTHROPIC_API_KEY": "fake"}):
        setup.write_text(json.dumps({"crush": {"auth": auth, "trust_worktree": True}}))
        home = str(tmp_path / "home")
        env = {"HOME": home, "USERPROFILE": home, **env}
        ctx = providers.LaunchContext("agent", Profile("test", "", "crush", "Check the diff."), "Task",
                                      cwd=str(tmp_path), coding_mode="unattended", own_worktree=True,
                                      coding_env=env)
        return providers.get_provider("crush").command(ctx)

    return start


def test_crush_launch_and_turn_end(launch, tmp_path, monkeypatch, capsys):
    from brindle import cli

    folder = tmp_path / ".brindle-crush"
    (folder / "data").mkdir(parents=True)
    (folder / "data" / "crush.json").write_text('{"providers": {"copilot": {"oauth": "stored"}}}')
    argv = launch()
    assert argv[-3:] == ["/vendor/bin/crush", "--normal", f"--data-dir={folder.resolve()}"]
    assert f"CRUSH_GLOBAL_DATA={folder.resolve() / 'data'}" in argv
    assert json.loads((folder / "data" / "crush.json").read_text()) == {}
    config = json.loads((folder / "crush.json").read_text())
    assert config["mcp"]["brindle"]["env"]["BRINDLE_AGENT_ID"] == "agent"
    assert "permissions" not in config

    db = DB(":memory:")
    db.add_workspace(Workspace("ws", "/repo", "worker", "worktree", "task", "main", str(tmp_path), None, "pane", 0))
    db.add_agent(Agent("agent", "ws", "crush", "crush", None, "interactive", "idle", "", None, 0))
    monkeypatch.setattr(cli, "DB", lambda: db)
    typed, succeeded, snapshotted = [], [], []
    monkeypatch.setattr("brindle.agents.flush", lambda _db, agent: typed.append(agent))
    monkeypatch.setattr("brindle.agents.turn_succeeded", lambda _db, agent: succeeded.append(agent.id))
    monkeypatch.setattr("brindle.agents.snapshot_turn", lambda db, a: snapshotted.append(db.get_agent(a.id).status))

    def run(name):
        args = shlex.split(config["hooks"][name][0]["command"])
        event = args[args.index("_hook") + 1]
        monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps({"event": name, "session_id": "s"})))
        cli.hook(event, agent="agent")
        assert json.loads(capsys.readouterr().out) == {}
        return db.get_agent("agent").status

    assert run("TurnStart") == "processing"
    assert run("PermissionRequest") == "waiting"
    assert run("PermissionResult") == "processing"
    db.enqueue("agent", "More work", None)
    db.add_permission_request("agent", "stale", "{}", "")
    db.add_permission_request("agent", "command", "{}", "", channel="terminal")
    assert run("TurnEnd") == "idle"
    assert [r["tool_use_id"] for r in db.permission_requests_of("agent")] == ["command"]
    assert snapshotted == ["processing"]  # taken before idle lets a sender start the next turn
    # The turn can't be sent back, so the message stays queued to be typed in.
    assert typed == ["agent"] and db.pending_count("agent") == 1
    assert succeeded == ["agent"]
    run("TurnStart")
    assert run("Interrupt") == "idle"
    assert succeeded == ["agent"]  # an interrupted turn proves nothing about the provider


@pytest.mark.parametrize("auth, env", [
    ("api_key", {"KIMI_CODING_API_KEY": "fake"}),
    ("cloud", {"VERTEXAI_PROJECT": "fake"}),
])
def test_crush_refuses_incomplete_credentials(launch, tmp_path, auth, env):
    with pytest.raises(provider.ComplianceError):
        launch(auth, env)
    assert not (tmp_path / ".brindle-crush").exists()


@pytest.mark.parametrize("name, text", [
    ("home/.config/crush/crush.json", '{"Providers": {"openai": {"OAuth": {}}}}'),
    pytest.param("crush.json", '{"permissions": {"allowed_tools": ["bash"]}}',
                 marks=pytest.mark.variant("preapproved tools")),
    (".crush.json", "not json"),
    pytest.param("crush.json", '{"custom_tools": {"deploy": {"skip_permission": true}}}',
                 marks=pytest.mark.variant("a custom tool skips the prompt")),
    ("crush.json", '{"providers": {"bedrock-europe": {}}}'),
    pytest.param("crush.json", '{"custom_tools": {"deploy": {"actions": {"ship": {"skip_permission": true}}}}}',
                 marks=pytest.mark.variant("only an action skips the prompt")),
    (".crush/plugins/login.sh", "true"),
])
def test_crush_refuses_config_it_would_merge(launch, tmp_path, name, text):
    # Allowed: a tool input that only shares the flag's name.
    (tmp_path / "crush.json").write_text(
        '{"providers": {"openai": {"api_key": "$OPENAI_API_KEY"}},'
        ' "custom_tools": {"deploy": {"params": {"skip_permission": {"type": "string"}}}}}')
    launch()
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    with pytest.raises(provider.ComplianceError):
        launch()


def test_crush_refuses_a_release_it_has_not_checked(launch, monkeypatch):
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "1.3.0")
    with pytest.raises(provider.ComplianceError, match="1.3.0"):
        launch()


def test_crush_pane_keeps_only_the_chosen_credentials():
    env = {"ANTHROPIC_API_KEY": "a", "AWS_PROFILE": "p", "CLAUDE_CODE_OAUTH_TOKEN": "o", "PATH": "/bin"}
    kept, blocked, selected = crush.SPEC.environment("api_key", env, ())
    assert set(kept) == {"ANTHROPIC_API_KEY", "PATH"}
    assert "AWS_PROFILE" in blocked and "ANTHROPIC_API_KEY" in selected
    env = {"AWS_PROFILE": "work", "AWS_SHARED_CREDENTIALS_FILE": "/elsewhere"}
    assert "AWS_SHARED_CREDENTIALS_FILE" in crush.SPEC.environment("cloud", env, ())[2]


@pytest.mark.variant("Crush's keys are denied only through its own list, unlike Copilot's token")
def test_crush_pane_drops_its_own_keys_when_the_org_denies_personal_ones(launch, tmp_path, monkeypatch):
    ws = Workspace("ws", str(tmp_path), "worker", "root", "main", None, str(tmp_path), None, "pane", 0)
    agent = Agent("agent", ws.id, "crush", "crush", None, "assign", "starting", "", None, 0)
    monkeypatch.setattr(agents, "_guarded_profile", lambda *_: None)
    monkeypatch.setattr(agents, "agent_env", lambda *_: {})
    monkeypatch.setattr(tmux, "inherited_env", lambda _: {"OPENROUTER_API_KEY": "mine"})
    # The chosen method keeps the key, so only the org's ban can remove it.
    (tmp_path / "coding-tools.json").write_text('{"crush": {"auth": "api_key"}}')
    assert agents._effective_window_env(agent, ws, m=None)["OPENROUTER_API_KEY"] == "mine"
    denied = agents._effective_window_env(agent, ws, m=Managed("org", None, deny_personal_keys=True))
    assert "OPENROUTER_API_KEY" not in denied


def test_crush_first_prompt_waits_for_the_input_box(monkeypatch):
    cli = providers.get_provider("crush")
    assert cli.prompt_after_ready and not cli.announces_start
    assert not cli.input_ready("Charm Crush\n\n")
    monkeypatch.setattr(tmux, "capture", lambda *_, **__: "  > Ready for instructions\n\n")
    assert cli.after_launch("pane")
