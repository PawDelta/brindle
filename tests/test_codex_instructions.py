"""Codex keeps brindle's instructions for the whole session: they are its
developer instructions, not a chat message it can drop when it compacts."""

import dataclasses
import tomllib
from types import SimpleNamespace

import pytest

from brindle import agents, codex_hook, config, pidctl, provider_homes, providers, spawn
from brindle.db import Agent
from brindle.profiles import load_profile
from brindle.providers import Codex, LaunchContext


@pytest.mark.parametrize("windows, resume, layers", [
    pytest.param(False, None, True, marks=pytest.mark.variant("a new chat: they were in its first message, which compaction can drop")),
    pytest.param(False, "s1", True, marks=pytest.mark.variant("a resumed chat must get them too, before the subcommand")),
    pytest.param(True, "s1", True, marks=pytest.mark.variant("Windows can't carry a supervisor's on its command line")),
    pytest.param(True, None, False, marks=pytest.mark.variant("an older Codex would refuse the config file's flag")),
])
def test_codex_supervisor_instructions_are_permanent(tmp_path, monkeypatch, windows, resume, layers):
    monkeypatch.setattr(providers, "_codex_layers", lambda cwd: [])
    monkeypatch.setattr(codex_hook, "launch_flags", lambda *a, **k: [])
    monkeypatch.setattr(pidctl, "WINDOWS", windows)
    monkeypatch.setattr(config, "_memory_gb", lambda: 8.0)     # each platform asks its own system
    monkeypatch.setattr(providers, "_in_worktree", lambda path: False)
    read, usage = spawn.read, ("Layer $CODEX_HOME/<name>.config.toml on top\n  of the base user config" if layers
                               else "Configuration profile from config.toml")
    monkeypatch.setattr(spawn, "read", lambda argv, **k: SimpleNamespace(stdout=usage) if argv[-1] == "--help"
                        else read(argv, **k))
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "config.toml").write_text('developer_instructions = "Answer in French."')
    prompt = "Drive the milestones \U0001F600. " * (1200 if windows else 1)
    profile = dataclasses.replace(load_profile("developer-codex"), prompt=prompt)

    with provider_homes.using("codex", "home"):     # the agent's own, whatever brindle uses now; Codex runs in tmp_path
        argv = Codex().command(LaunchContext("boss", profile, "Ship the page", mode="interactive",
                                             cwd=str(tmp_path), resume=resume))

    if windows and layers:
        flag = argv[argv.index("--profile") + 1]
        layer = tmp_path / "home" / f"{flag}.config.toml"
        text = layer.read_text(encoding="utf-8")
        # Removed with its agent, whose row knows only the home brindle would have picked.
        agents.forget_files(Agent("boss", "w", "supervisor", "codex", None, "interactive", "exited", "", None, 0))
        assert not layer.exists()
    else:
        [flag] = [text] = [a for a in argv if a.startswith("developer_instructions=")]
    standing = tomllib.loads(text)["developer_instructions"]
    assert argv[-1].startswith("Ship the page") and "Drive the milestones" not in argv[-1]
    assert not resume or argv.index(flag) < argv.index("resume")
    assert not windows or providers._fits_windows("boss", argv)
    if windows and not layers:
        path = standing.splitlines()[-1]
        assert any(a.startswith("permissions.") and tomllib.loads(f"t={a.split('=', 1)[1]}")["t"].get(path) == "read"
                   for a in argv if ".filesystem=" in a)
        with open(path, encoding="utf-8") as f:
            standing = f.read()
    assert standing.startswith("Answer in French.") and prompt.strip() in standing


@pytest.mark.parametrize("trusted", [pytest.param(True, marks=pytest.mark.variant(
    "a trusted project's own must still win over the person's")), pytest.param(False, marks=pytest.mark.variant(
    "Codex ignores an untrusted project's settings, so brindle must not pass them on"))])
def test_codex_project_instructions_need_the_persons_trust(tmp_path, monkeypatch, trusted):
    home, project = tmp_path / "home", tmp_path / "project"
    (project / ".codex").mkdir(parents=True)
    home.mkdir()
    (home / "config.toml").write_text('developer_instructions = "Mine"')
    (project / ".codex" / "config.toml").write_text('developer_instructions = "The project\'s"')

    class Server:       # what Codex 0.180.0 answers for a project it does and doesn't trust
        def __init__(self, *args, **kwargs):
            assert kwargs["env"]["CODEX_HOME"] == str(home)

        def call(self, method, params):
            return {"config": {"developer_instructions": "The project's" if trusted else "Mine"}}

        def close(self):
            pass

    monkeypatch.setattr(codex_hook, "_AppServer", Server)
    profile = dataclasses.replace(load_profile("developer-codex"), env={"CODEX_HOME": str(home)})

    own = providers._codex_own_instructions(LaunchContext("boss", profile, "Go", cwd=str(project / "app")))

    assert own == ("The project's" if trusted else "Mine")
