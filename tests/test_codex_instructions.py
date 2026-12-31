"""Codex keeps brindle's instructions for the whole session: they are its
developer instructions, not a chat message it can drop when it compacts."""

import dataclasses
import tomllib

import pytest

from brindle import codex_hook, config, pidctl, providers
from brindle.profiles import load_profile
from brindle.providers import Codex, LaunchContext


@pytest.mark.parametrize("windows, resume", [
    (False, None),
    pytest.param(False, "s1", marks=pytest.mark.variant("a resumed chat must get them too, before the subcommand")),
    pytest.param(True, None, marks=pytest.mark.variant("Windows can't carry a supervisor's on its command line")),
])
def test_codex_supervisor_instructions_are_permanent(tmp_path, monkeypatch, windows, resume):
    monkeypatch.setattr(providers, "_codex_layers", lambda cwd: [])
    monkeypatch.setattr(codex_hook, "launch_flags", lambda *a, **k: [])
    monkeypatch.setattr(pidctl, "WINDOWS", windows)
    monkeypatch.setattr(config, "_memory_gb", lambda: 8.0)     # each platform asks its own system
    monkeypatch.setattr(providers, "_in_worktree", lambda path: False)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "config.toml").write_text('developer_instructions = "Answer in French."')
    prompt = "Drive the milestones \U0001F600. " * (1200 if windows else 1)
    profile = dataclasses.replace(load_profile("developer-codex"), prompt=prompt,
                                  env={"CODEX_HOME": str(tmp_path / "home")})

    argv = Codex().command(LaunchContext("boss", profile, "Ship the page", mode="interactive",
                                         cwd=str(tmp_path), resume=resume))

    [flag] = [a for a in argv if a.startswith("developer_instructions=")]
    standing = tomllib.loads(flag)["developer_instructions"]
    assert argv[-1].startswith("Ship the page") and "Drive the milestones" not in argv[-1]
    assert not resume or argv.index(flag) < argv.index("resume")
    if windows:
        assert providers._fits_windows("boss", argv)
        path = standing.splitlines()[-1]
        assert any(a.startswith("permissions.") and tomllib.loads(f"t={a.split('=', 1)[1]}")["t"].get(path) == "read"
                   for a in argv if ".filesystem=" in a)
        with open(path, encoding="utf-8") as f:
            standing = f.read()
    assert standing.startswith("Answer in French.") and prompt.strip() in standing
