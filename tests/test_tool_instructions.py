import json
from contextlib import nullcontext

import pytest

from brindle import git, providers
from brindle.coding_tools import gemini
from brindle.profiles import Profile


@pytest.mark.parametrize("tool,auth,credentials", [
    (gemini.SPEC, "api_key", {"GEMINI_API_KEY": "fake"}),
], ids=["gemini"])
def test_tool_supervisor_instructions(tmp_path, monkeypatch, tool, auth, credentials):
    home = tmp_path / "home"
    config = home / ".gemini/settings.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"context": {"fileName": "AGENTS.md"}}), encoding="utf-8")
    rules = tmp_path / "AGENTS.md"
    rules.write_text("Personal project rules", encoding="utf-8")
    profile = Profile("supervisor", "", tool.name, "Advance the current milestone.")
    ctx = providers.LaunchContext("agent", profile, None, cwd=str(tmp_path), own_worktree=True,
                                  coding_env={**credentials, "HOME": str(home), "USERPROFILE": str(home),
                                              "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system.json")})
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    monkeypatch.setattr(git, "out", lambda *_: "")
    excluded = set()
    monkeypatch.setattr(git, "exclude_name", lambda root, name: excluded.add(name))

    tool.prepare(ctx, auth)

    settings = json.loads((tmp_path / ".gemini/settings.json").read_text(encoding="utf-8"))
    filenames = settings["context"]["fileName"]
    assert rules.name in filenames
    instructions = "\n".join((tmp_path / name).read_text(encoding="utf-8") for name in filenames
                             if name in excluded)
    assert profile.prompt in instructions and providers.DELIVERY_NOTE in instructions
    assert rules.read_text(encoding="utf-8") == "Personal project rules"
