"""Cost experiments in a Claude worker's launch (lean_worker_context,
prompt_suggestions_off): each setting changes the real command, and with it
off nothing changes."""

import json
import time
from pathlib import Path

import pytest

from brindle import agents, workspaces
from brindle.db import Agent
from brindle.providers import ClaudeCode, LaunchContext


def _argv(db, repo, settings, profile="developer", mode="assign", weight="medium"):
    """The Claude Code argv an agent of ``profile`` launches with under the repo's ``settings``."""
    (Path(repo) / ".brindle").mkdir(exist_ok=True)
    (Path(repo) / ".brindle" / "config.json").write_text(json.dumps(settings))
    ws = workspaces.create(db, str(repo), "feature").workspace
    db.add_agent(Agent("a1", ws.id, profile, "claude", None, mode, "starting", "", None, time.time()))
    db.update_agent("a1", weight=weight)   # as spawn records it
    agent = db.get_agent("a1")
    return ClaudeCode().command(LaunchContext(agent.id, agents._profile_for(db, agent, ws), None,
                                              cwd=ws.path, mode=mode, chrome_chosen=True))


def _flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


@pytest.mark.parametrize("profile,mode,keep", [
    ("developer", "assign", agents.WORKER_TOOLS),
    pytest.param("reviewer", "review", agents.REVIEWER_TOOLS, marks=pytest.mark.variant(
        "a reviewer goes lean too, keeping its own role's tool set and the 5-minute cache")),
])
@pytest.mark.parametrize("on", [True, False])
def test_lean_worker_context_trims_tools_and_servers(db, repo, profile, mode, keep, on):
    from brindle.mcp_server import mcp

    argv = _argv(db, repo, {"lean_worker_context": on}, profile, mode)
    hidden = _flag(argv, "--disallowedTools")
    if not on:
        assert "--tools" not in argv and "--no-chrome" not in argv
        # the setting off: a medium worker keeps every brindle tool and MCP server,
        # a reviewer its usual set (its profile is strict_mcp already)
        if mode == "assign":
            assert hidden is None and "--strict-mcp-config" not in argv
        else:
            assert hidden
        return
    every = {t.name for t in mcp._tool_manager.list_tools()}
    assert every - {t.removeprefix("mcp__brindle__") for t in hidden.split(",")} == set(keep)
    assert "--strict-mcp-config" in argv and "--no-chrome" in argv
    assert _flag(argv, "--tools").split(",") == list(agents.LEAN_BUILTIN_TOOLS)
    cache = json.loads(_flag(argv, "--settings"))["env"].get("FORCE_PROMPT_CACHING_5M")
    assert cache == ("1" if mode == "review" else None)   # only a short-lived role takes the short cache


@pytest.mark.parametrize("on", [True, False])
def test_prompt_suggestions_off_turns_off_the_suggestion_call(db, repo, on):
    argv = _argv(db, repo, {"prompt_suggestions_off": on})
    settings = json.loads(_flag(argv, "--settings"))
    if on:
        assert settings["promptSuggestionEnabled"] is False
        assert settings["env"]["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] == "false"
    else:
        assert "promptSuggestionEnabled" not in settings
        assert "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION" not in settings["env"]
