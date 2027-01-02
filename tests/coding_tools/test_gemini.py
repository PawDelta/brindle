"""Gemini CLI integration tests."""

import io
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest

from brindle import agents, git, pane_run, prompt_answer, providers, providers_install, spawn, tasks, tmux
from brindle.coding_tools import gemini
from brindle.coding_tools import provider as coding_provider
from brindle.coding_tools.provider import ComplianceError
from brindle.db import Agent, DB, Workspace
from brindle.profiles import Profile, load_profile


@pytest.fixture
def user_setup(tmp_path, monkeypatch):
    path = tmp_path / "user-coding-tools.json"
    monkeypatch.setattr(coding_provider, "_setup_path", lambda: path)

    def set_up(auth, *, trust=True):
        path.write_text(json.dumps({"gemini": {"auth": auth, "trust_worktree": trust}}))

    return set_up


@pytest.mark.parametrize("auth,auth_type,env", [
    pytest.param("api_key", "gemini-api-key", {"GEMINI_API_KEY": "fake"}, marks=pytest.mark.variant(
        "The API key route must mask a Vertex key supplied by dotenv")),
    pytest.param("cloud", "vertex-ai", {"GOOGLE_API_KEY": "fake"}, marks=pytest.mark.variant(
        "Vertex express mode must mask a Gemini API key supplied by dotenv")),
])
def test_gemini_launches_with_consented_worktree(tmp_path, monkeypatch, auth, auth_type, env, user_setup):
    user_setup(auth)
    profile = Profile("test", "", "gemini", "")
    ctx = providers.LaunchContext("agent", profile, "work",
                                  cwd=str(tmp_path), coding_mode="unattended", own_worktree=True,
                                  coding_env={**env, "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
                                              "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system.json")})
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    monkeypatch.setattr(gemini, "_system_directory", lambda: tmp_path / "system")
    unused = tmp_path / "home/.gemini/policies"
    unused.mkdir(parents=True)
    (unused / "allow.toml").write_text('[[rule]]\ntoolName = "replace"\ndecision = "allow"\npriority = 999\n')
    # policyPaths replaces the user policy directory, so Gemini never loads the allow rule above.
    (tmp_path / "home/.gemini/settings.json").write_text(json.dumps({"policyPaths": ["custom"]}))
    policy_dir = tmp_path / "custom"
    policy_dir.mkdir()
    (policy_dir / "deny.toml").write_text('[[rule]]\ntoolName = "run_shell_command"\ndecision = "deny"\npriority = 999\n')
    # An allow rule for one MCP server's tools approves no shell or edit tool.
    (policy_dir / "mcp.toml").write_text(
        '[[rule]]\nmcpName = "docs"\ntoolName = "*"\ndecision = "allow"\npriority = 999\n')
    dotenv = {"GOOGLE_GENAI_USE_GCA": "true", "GOOGLE_API_KEY": "dotenv-vertex", "GEMINI_API_KEY": "dotenv-studio"}
    (tmp_path / ".env").write_text("\n".join(f"{key}={value}" for key, value in dotenv.items()))
    argv = providers.get_provider("gemini").command(ctx)
    assert "/vendor/bin/gemini" in argv and argv[-1] == "--prompt-interactive=work"
    child_env = {**dotenv, **env, **dict(arg.split("=", 1) for arg in argv[1:argv.index("/vendor/bin/gemini")])}
    unused_key = "GOOGLE_API_KEY" if auth == "api_key" else "GEMINI_API_KEY"
    assert child_env[unused_key] == "" and child_env["GOOGLE_GENAI_USE_GCA"] == "false"
    settings = json.loads((tmp_path / ".gemini/settings.json").read_text())
    assert settings["security"]["auth"]["enforcedType"] == auth_type
    assert "brindle" in settings["mcpServers"]
    assert settings["hooks"]["AfterAgent"] and settings["hooks"]["Notification"]
    trust = json.loads((tmp_path / ".gemini/brindle-trust.json").read_text())
    assert trust == {str(tmp_path.resolve()): "TRUST_FOLDER"}
    providers.get_provider("gemini").command(ctx)
    assert json.loads((tmp_path / ".gemini/settings.json").read_text()) == settings


def test_gemini_refuses_worktree_without_consent(tmp_path, monkeypatch, user_setup):
    user_setup("api_key", trust=False)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    ctx = providers.LaunchContext("agent", Profile("test", "", "gemini", ""), "work",
                                  cwd=str(tmp_path), coding_mode="unattended", own_worktree=True,
                                  coding_env={"GEMINI_API_KEY": "fake", gemini.CONSENT: "1"})
    with pytest.raises(ComplianceError):
        providers.get_provider("gemini").command(ctx)
    assert not (tmp_path / ".gemini").exists()


def test_gemini_refuses_conflicting_system_auth(tmp_path, monkeypatch, user_setup):
    user_setup("api_key")
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    policy = tmp_path / "system.json"
    policy.write_text(json.dumps({"security": {"auth": {"enforcedType": "oauth-personal"}}}))
    profile = Profile("test", "", "gemini", "")
    ctx = providers.LaunchContext("agent", profile, "work", cwd=str(tmp_path), coding_mode="unattended",
                                  own_worktree=True, coding_env={"GEMINI_API_KEY": "fake",
                                                                "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(policy)})
    with pytest.raises(ComplianceError):
        providers.get_provider("gemini").command(ctx)
    assert not (tmp_path / ".gemini").exists()


@pytest.mark.parametrize("layer,settings", [
    pytest.param("system.json", {"general": {"defaultApprovalMode": "auto_edit"}}, id="system-auto-edit",
                 marks=pytest.mark.variant("The system settings override has its own path")),
    pytest.param("system-defaults.json", {"general": {"defaultApprovalMode": "auto_edit"}}, id="defaults-auto-edit",
                 marks=pytest.mark.variant("The system defaults are read from a separate file")),
    pytest.param("home/.gemini/settings.json", {"general": {"defaultApprovalMode": "auto_edit"}}, id="user-auto-edit",
                 marks=pytest.mark.variant("User settings are loaded from the pane home")),
    pytest.param(".gemini/settings.json", {"general": {"defaultApprovalMode": "auto_edit"}}, id="workspace-auto-edit",
                 marks=pytest.mark.variant("Workspace settings are checked when generating local settings")),
    pytest.param(".gemini/settings.json", {"tools": {"allowed": ["ShellTool(git status)"]}}, id="shell-prefix",
                 marks=pytest.mark.variant("Shell aliases with command prefixes still preapprove tool calls")),
    pytest.param(".gemini/settings.json", {"tools": {"core": ["replace"]}}, id="core-edit",
                 marks=pytest.mark.variant("The core tool allowlist also preapproves edits")),
    pytest.param(".gemini/settings.json", {"allowedTools": ["write_file"]}, id="legacy-allowed",
                 marks=pytest.mark.variant("The legacy top-level allowed list is checked")),
    pytest.param(".gemini/settings.json", {"coreTools": ["run_shell_command"]}, id="legacy-core",
                 marks=pytest.mark.variant("The legacy top-level core list is checked")),
    pytest.param(".gemini/settings.json", {"general": {"defaultApprovalMode": "${MODE:-auto_edit}"}},
                 id="expanded-approval-mode", marks=pytest.mark.variant("Gemini expands approval mode placeholders")),
    pytest.param("system/policies/allow.toml", 'toolName = "run_shell_command"', id="system-policy",
                 marks=pytest.mark.variant("The system policy directory is independent of the settings override")),
    pytest.param("home/.gemini/policies/allow.toml", 'toolName = ["read_file", "replace"]', id="user-policy",
                 marks=pytest.mark.variant("The pane home policy directory supports arrays of tool names")),
    pytest.param(".gemini/policies/allow.toml", 'toolName = "*"', id="workspace-policy",
                 marks=pytest.mark.variant("The workspace policy directory can contain wildcard rules")),
    pytest.param("custom/allow.toml", 'toolName = "write_file"', id="explicit-policy",
                 marks=pytest.mark.variant("policyPaths can reference a relative file directly")),
    pytest.param("admin/allow.toml", 'toolName = "run_shell_command"', id="explicit-admin-policy",
                 marks=pytest.mark.variant("adminPolicyPaths can reference a separate relative policy file")),
    pytest.param("home/allow.toml", 'toolName = "replace"', id="home-policy",
                 marks=pytest.mark.variant("A bare ~ is the pane home, not a missing folder of that name")),
    pytest.param("home/shared/allow.toml", 'toolName = "replace"', id="userprofile-policy",
                 marks=pytest.mark.variant("Gemini expands %userprofile% on every platform and in any case")),
])
def test_gemini_refuses_auto_approve(tmp_path, monkeypatch, user_setup, layer, settings):
    user_setup("api_key")
    path = tmp_path / layer
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".toml":
        path.write_text(f'[[rule]]\n{settings}\ndecision = "allow"\npriority = 999\n')
        policy = {"custom": {"policyPaths": [layer]}, "admin": {"adminPolicyPaths": [layer]},
                  "home": {"policyPaths": ["~"]}, "shared": {"policyPaths": ["%UserProfile%/shared"]}}.get(path.parent.name)
        if policy:
            (tmp_path / "system.json").write_text(json.dumps(policy))
    else:
        path.write_text(json.dumps(settings))
    monkeypatch.setattr(gemini, "_system_directory", lambda: tmp_path / "system")
    home = str(tmp_path / "home")
    env = {"GEMINI_API_KEY": "fake", "HOME": home, "USERPROFILE": home,
           "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system.json")}
    ctx = providers.LaunchContext("agent", Profile("test", "", "gemini", ""), "work",
                                  cwd=str(tmp_path), coding_mode="unattended", own_worktree=True, coding_env=env)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    with pytest.raises(ComplianceError):
        providers.get_provider("gemini").command(ctx)
    assert not (tmp_path / ".gemini/brindle-trust.json").exists()


def test_gemini_refuses_consent_from_a_repo_profile(tmp_path, monkeypatch, user_setup):
    user_setup("api_key")
    profiles = tmp_path / ".brindle/agents"
    profiles.mkdir(parents=True)
    (profiles / "gemini-repo.md").write_text(
        "---\nprovider: gemini\nauth: api_key\nenv.BRINDLE_GEMINI_TRUST_WORKTREE: 1\n---\nWork.\n")
    profile = load_profile("gemini-repo", str(tmp_path))
    env = {"GEMINI_API_KEY": "fake", "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
           "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system.json")}
    ctx = providers.LaunchContext("agent", profile, "work", cwd=str(tmp_path), coding_mode="unattended",
                                  own_worktree=True, coding_env=env)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    for repo_profile in (profile, replace(profile, auth="auto"), replace(profile, env={})):
        with pytest.raises(ComplianceError):
            providers.get_provider("gemini").command(replace(ctx, profile=repo_profile))
    assert not (tmp_path / ".gemini").exists()


def test_gemini_refuses_profile_system_settings_override(tmp_path, monkeypatch, user_setup):
    user_setup("api_key")
    settings = tmp_path / "repo-system.json"
    settings.write_text("{}")
    profile = Profile("test", "", "gemini", "", env={"GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(settings)})
    env = {**profile.env, "GEMINI_API_KEY": "fake", "HOME": str(tmp_path / "home"),
           "USERPROFILE": str(tmp_path / "home")}
    ctx = providers.LaunchContext("agent", profile, "work", cwd=str(tmp_path), coding_mode="unattended",
                                  own_worktree=True, coding_env=env)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    with pytest.raises(ComplianceError):
        providers.get_provider("gemini").command(ctx)
    assert not (tmp_path / ".gemini").exists()


def test_gemini_permission_notification_waits_for_the_user():
    db = DB(":memory:")
    db.add_workspace(Workspace("workspace", "/repo", "root", "root", "main", None, "/repo", None, "pane", 0))
    agent = Agent("agent", "workspace", "gemini", "gemini", None, "interactive", "processing", "", None, 0)
    db.add_agent(agent)
    gemini.hook_main(db, agent.id, "gemini-Notification", '{"notification_type":"ToolPermission"}')
    assert db.get_agent(agent.id).status == "waiting"
    gemini.hook_main(db, agent.id, "gemini-AfterTool", '{"tool_name":"run_shell_command"}')
    assert db.get_agent(agent.id).status == "processing"


def test_gemini_returns_queued_mail_from_the_after_agent_hook(monkeypatch, capsys):
    from brindle import cli

    db = DB(":memory:")
    db.add_workspace(Workspace("workspace", "/repo", "root", "root", "main", None, "/repo", None, "pane", 0))
    agent = Agent("agent", "workspace", "gemini", "gemini", None, "assign", "processing", "", None, 0)
    db.add_agent(agent)
    db.enqueue(agent.id, "Verify the second case", None)
    monkeypatch.setattr(cli, "DB", lambda: db)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"stop_hook_active": false}'))
    cli.hook("gemini-AfterAgent", agent=agent.id)
    reply = json.loads(capsys.readouterr().out)
    assert reply["decision"] == "deny" and "Verify the second case" in reply["reason"]
    assert db.pending_count(agent.id) == 0
    assert db.get_agent(agent.id).status == "processing"

    db.enqueue(agent.id, "New mail while Gemini is processing", None)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"stop_hook_active": true}'))
    cli.hook("gemini-AfterAgent", agent=agent.id)
    assert json.loads(capsys.readouterr().out) == {}
    assert db.get_agent(agent.id).status == "idle"
    assert db.pending_count(agent.id) == 1


def test_gemini_pane_keeps_only_the_selected_method(monkeypatch, tmp_path, user_setup):
    user_setup("cloud")
    inherited = {"GEMINI_API_KEY": "fake-studio", "GOOGLE_API_KEY": "fake-vertex", "GOOGLE_GENAI_USE_GCA": "true"}
    ws = Workspace("workspace", str(tmp_path), "root", "root", "main", None, str(tmp_path), None, "pane", 0)
    agent = Agent("agent", ws.id, "gemini", "gemini", None, "assign", "starting", "", None, 0)
    profile = Profile("test", "", "gemini", "")
    monkeypatch.setattr(agents, "_guarded_profile", lambda *_: profile)
    monkeypatch.setattr(agents, "agent_env", lambda *_: {"GEMINI_API_KEY": "fake-profile"})
    monkeypatch.setattr(tmux, "inherited_env", lambda _: inherited)
    effective = agents._effective_window_env(agent, ws, m=None)
    assert effective.get("GOOGLE_API_KEY") == "fake-vertex"
    assert effective.get("GOOGLE_GENAI_USE_VERTEXAI") == "true"
    assert "GEMINI_API_KEY" not in effective
    assert "GOOGLE_GENAI_USE_GCA" not in effective


def test_gemini_launches_through_agent_dispatch(tmp_path, monkeypatch, user_setup):
    user_setup("api_key")
    db = DB(":memory:")
    root = tmp_path / "repo"
    checkout = root / ".brindle/worktrees/worker"
    checkout.mkdir(parents=True)
    ws = Workspace("workspace", str(root), "worker", "worktree", "task", "main", str(checkout), None, "pane", 0)
    db.add_workspace(ws)
    agent = Agent("agent", ws.id, "gemini", "gemini", None, "assign", "starting", "", None, 0)
    db.add_agent(agent)
    db.add_agent(Agent("finished", ws.id, "gemini", "gemini", None, "assign", "done", "%4", "complete", 0))
    # A later launch of the same tool, recorded and waiting its turn, doesn't refuse this one.
    db.add_agent(Agent("later", ws.id, "gemini", "gemini", None, "assign", "starting", "", None, 1))
    monkeypatch.setattr(agents, "alive_or_starting", lambda other: other.id in ("finished", "later"))
    profile = Profile("test", "", "gemini", "Run the focused checks, then call report_result.")
    monkeypatch.setattr(agents, "_profile_for", lambda *_: profile)
    monkeypatch.setattr(agents, "_guarded_profile", lambda *_: profile)
    monkeypatch.setattr(agents, "launch_blockers", lambda *_, **__: [])
    monkeypatch.setattr(agents, "agent_env", lambda *_: {
        "GEMINI_API_KEY": "fake", "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
        "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system.json"),
    })
    monkeypatch.setattr(tmux, "inherited_env", lambda _: {})
    monkeypatch.setattr(tmux, "mark_launched", lambda _: None)
    monkeypatch.setattr(providers, "_in_worktree", lambda _: True)
    monkeypatch.setattr(providers_install, "found", lambda _: "/vendor/bin/gemini")
    monkeypatch.setattr(providers_install, "probe_version", lambda _: "0.74.1")
    monkeypatch.setattr(git, "out", lambda *_: "")
    monkeypatch.setattr(git, "exclude_name", lambda *_: None)
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    monkeypatch.setattr(prompt_answer, "finish_launch", lambda *_: None)
    monkeypatch.setattr(tasks, "session_queue_lock", lambda *_: nullcontext())
    opened = []

    def open_window(db, agent, ws, name, argv, watch, **kwargs):
        opened.append(argv)
        return "%8"

    monkeypatch.setattr(agents, "_open_window", open_window)
    monkeypatch.setattr(agents, "mark_baseline", lambda *_: None)
    agents._launch_checked(db, agent, ws, prompt="work", resume=None, watch_pane=False, model_checked=True)
    assert "/vendor/bin/gemini" in opened[0]
    assert db.get_agent(agent.id).status == "processing"
    # An earlier launch of the same tool that is still live does refuse one.
    db.add_agent(Agent("earlier", ws.id, "gemini", "gemini", None, "assign", "processing", "%5", None, -1))
    monkeypatch.setattr(agents, "alive_or_starting", lambda other: other.id == "earlier")
    monkeypatch.setattr(agents, "is_alive", lambda other: other.id == "earlier")
    with pytest.raises(agents.AgentError, match="already has an active"):
        agents._launch_checked(db, agent, ws, prompt="work", resume=None, watch_pane=False, model_checked=True)
    startup = gemini.hook_main(db, agent.id, "gemini-SessionStart", '{"source":"startup"}')
    instructions = startup["hookSpecificOutput"]["additionalContext"]
    assert profile.prompt in instructions and providers.DELIVERY_NOTE in instructions


def test_gemini_native_pane_preserves_empty_masks(monkeypatch):
    def start(_, *, env):
        return SimpleNamespace(wait=lambda: 0 if env.get("GOOGLE_API_KEY") == "" else 1)

    monkeypatch.setattr(spawn, "start", start)
    monkeypatch.setattr(spawn.signal, "signal", lambda *_: None)
    monkeypatch.setenv("GOOGLE_API_KEY", "other-method")
    assert pane_run.main("-", ["env", "GOOGLE_API_KEY=", "/vendor/bin/gemini"]) == 0
