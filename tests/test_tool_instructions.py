import json
from contextlib import nullcontext
from pathlib import Path

import pytest

from brindle import git, providers
from brindle.coding_tools import copilot, gemini
from brindle.profiles import Profile


@pytest.mark.parametrize("tool,auth,credentials", [
    (gemini.SPEC, "api_key", {"GEMINI_API_KEY": "fake"}),
    (copilot.SPEC, "individual_pat", {"COPILOT_GITHUB_TOKEN": "fake"}),
], ids=["gemini", "copilot"])
def test_tool_supervisor_instructions(tmp_path, monkeypatch, tool, auth, credentials):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "brindle"))
    tmp_path = tmp_path / "work, tree"      # Copilot separates the folders it is given with commas
    tmp_path.mkdir()
    home = tmp_path / "home"
    config = home / ".gemini/settings.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"context": {"fileName": "AGENTS.md"}}), encoding="utf-8")
    personal = tmp_path.parent / "personal"
    personal.mkdir()
    rules = (tmp_path if tool is gemini.SPEC else personal) / "AGENTS.md"
    rules.write_text("Personal project rules", encoding="utf-8")
    profile = Profile("supervisor", "", tool.name, "Advance the current milestone.")
    ctx = providers.LaunchContext("agent", profile, None, cwd=str(tmp_path), own_worktree=True,
                                  coding_env={**credentials, "HOME": str(home), "USERPROFILE": str(home),
                                              "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": str(personal),
                                              "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(tmp_path / "system.json")})
    monkeypatch.setattr(git, "checkout_lock", lambda *_: nullcontext())
    monkeypatch.setattr(git, "out", lambda *_: "")
    excluded = set()
    monkeypatch.setattr(git, "exclude_name", lambda root, name: excluded.add(name))

    read = copilot.read_object
    monkeypatch.setattr(copilot, "read_object", lambda p: {} if p.name == "managed-settings.json" else read(p))
    (tmp_path / "system.json").write_text(json.dumps({"context": {"fileName": "ORG.md"}}), encoding="utf-8")
    overrides, _ = tool.prepare(ctx, auth)      # the organization's own list doesn't stop Gemini

    if tool is gemini.SPEC:
        settings = json.loads((tmp_path / ".gemini/settings.json").read_text(encoding="utf-8"))
        filenames = settings["context"]["fileName"]
        assert [name for name in filenames if name not in excluded] == [rules.name]
        files = [tmp_path / name for name in filenames if name in excluded]
        config.write_text(json.dumps({"context": {"fileName": "NOTES.md"}}), encoding="utf-8")
        write = gemini.write_settings
        with monkeypatch.context() as stopped, pytest.raises(gemini.ComplianceError):
            def cut_short(path, value):
                if path.name == "settings.json":
                    raise OSError("stopped")
                write(path, value)

            stopped.setattr(gemini, "write_settings", cut_short)
            tool.prepare(ctx, auth)
        tool.prepare(ctx, auth)     # the person's setting changed since the first launch
        settings = json.loads((tmp_path / ".gemini/settings.json").read_text(encoding="utf-8"))
        assert [name for name in settings["context"]["fileName"] if name not in excluded] == ["NOTES.md"]
    else:
        effective, _, _ = copilot.launch_environment(auth, ctx.coding_env, ())
        assert effective["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"] == str(personal)
        original, generated = overrides["COPILOT_CUSTOM_INSTRUCTIONS_DIRS"].split(",")
        assert Path(original) == personal
        path = Path(generated) / "AGENTS.md"
        files = [path]
    instructions = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert profile.prompt in instructions and providers.DELIVERY_NOTE in instructions
    assert rules.read_text(encoding="utf-8") == "Personal project rules"
