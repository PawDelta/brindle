import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from brindle import agents, git, memory_index, wake, workspaces
from brindle.db import Agent, DB, Workspace


@pytest.fixture(autouse=True)
def default_auto_memory_env(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)


def _memory_path(config, project):
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(project))
    return config / "projects" / slug / "memory" / "MEMORY.md"


def _start(db, workspace, config, agent_id, *, cwd=None, parent=None, headless=None, project=None):
    db.add_agent(Agent(agent_id, workspace.id, "supervisor", "claude", parent, "interactive", "starting",
                       "", None, time.time(), headless=headless))
    cwd = str(cwd or workspace.path)
    transcript = _memory_path(config, project or cwd).parents[1] / f"{agent_id}.jsonl"
    payload = {"session_id": agent_id, "cwd": cwd, "transcript_path": str(transcript)}
    reply = agents.hook_main(db, agent_id, "session-start", json.dumps(payload))
    return json.loads(reply or "{}").get("hookSpecificOutput", {})


def test_session_start_asks_once_across_worktrees(db, repo, tmp_path, monkeypatch):
    checkout = tmp_path / "linked.checkout"
    git.add_worktree(repo, checkout, "linked", "main")
    linked = workspaces.adopt_root(db, str(checkout))
    main = workspaces.adopt_root(db, str(repo))
    config = tmp_path / "claude-profile"
    index = _memory_path(config, main.path)
    index.parent.mkdir(parents=True)
    original = "- private memory\n" * 180
    index.write_text(original, encoding="utf-8")
    now = time.time()
    monkeypatch.setattr(memory_index, "time", lambda: now)
    monkeypatch.setattr(wake, "silent", lambda agent: True)
    wake.arm_poke("first")

    reply = _start(db, linked, config, "first")

    assert reply["watchPaths"] == [str(wake.poke_path("first"))]
    assert "private memory" not in reply["additionalContext"]
    now += 24 * 60 * 60 - 1
    assert not _start(db, main, config, "second")
    now += 1
    subdir = checkout / "subdir"
    subdir.mkdir()
    # A slow machine must not skip the git lookup before both threads meet.
    monkeypatch.setattr(memory_index, "_GIT_PROBE_BUDGET", 60)
    simultaneous = Barrier(2)

    def claim_time():
        simultaneous.wait(5)
        return now

    monkeypatch.setattr(memory_index, "time", claim_time)
    other = DB(db.path)
    with closing(other.conn), ThreadPoolExecutor(max_workers=2) as pool:
        starts = [
            pool.submit(_start, db, linked, config, "next-day-linked", cwd=subdir),
            pool.submit(_start, other, main, config, "next-day-main"),
        ]
        asks = [context for start in starts if (context := start.result().get("additionalContext"))]
    assert len(asks) == 1
    assert index.read_text(encoding="utf-8") == original


@pytest.fixture
def memory_project(db, tmp_path):
    cwd = tmp_path / "plain.project"
    cwd.mkdir()
    workspace = Workspace("plain", str(cwd), "plain", "main", "", None, str(cwd), None, "plain", time.time())
    db.add_workspace(workspace)
    config = tmp_path / "claude-profile"
    index = _memory_path(config, cwd)
    index.parent.mkdir(parents=True)
    return workspace, config, index


def test_session_start_uses_byte_limit_without_wake(db, memory_project):
    workspace, config, index = memory_project
    index.write_bytes(("é" * 11_250).encode())

    reply = _start(db, workspace, config, "chat")

    assert reply["additionalContext"]
    assert "watchPaths" not in reply


def test_session_start_checks_the_configured_memory_folder(db, memory_project):
    workspace, config, index = memory_project
    index.write_text("- unused default\n" * 180, encoding="utf-8")
    custom = config / "custom-memory"
    custom.mkdir()
    (custom / "MEMORY.md").write_text("- topic\n", encoding="utf-8")
    (config / "settings.json").write_text(json.dumps({"autoMemoryDirectory": str(custom)}), encoding="utf-8")
    assert not _start(db, workspace, config, "small-custom")

    (custom / "MEMORY.md").write_text("- topic\n" * 180, encoding="utf-8")
    assert _start(db, workspace, config, "full-custom")["additionalContext"]


def test_session_start_checks_a_named_project_folder(db, memory_project, monkeypatch):
    workspace, config, _ = memory_project
    monkeypatch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "shared")
    index = _memory_path(config, "shared")
    index.parent.mkdir(parents=True)
    index.write_text("- topic\n" * 180, encoding="utf-8")

    assert _start(db, workspace, config, "chat", project="shared")["additionalContext"]


def test_session_start_trusts_only_the_reported_shortened_folder(db, memory_project, monkeypatch):
    workspace, config, default = memory_project
    monkeypatch.setattr(memory_index, "_LONGEST_SLUG", 12)
    name = default.parents[1].name[:12]
    other = _memory_path(config, f"{name}-other")
    other.parent.mkdir(parents=True)
    other.write_text("- topic\n" * 180, encoding="utf-8")
    assert not _start(db, workspace, config, "no-index", project=f"{name}-own")

    own = _memory_path(config, f"{name}-own")
    own.parent.mkdir(parents=True)
    own.write_text("- topic\n" * 180, encoding="utf-8")
    assert _start(db, workspace, config, "full", project=f"{name}-own")["additionalContext"]


@pytest.mark.parametrize("excluded", [
    pytest.param("small", marks=pytest.mark.variant("one line under the threshold must not ask")),
    "worker",
    pytest.param("headless", marks=pytest.mark.variant("a headless run has no person to tidy up after")),
    "environment",
    "user",
])
def test_session_start_skips_ineligible_memory(db, memory_project, monkeypatch, excluded):
    workspace, config, index = memory_project
    index.write_text("- topic\n" * (179 if excluded == "small" else 180), encoding="utf-8")
    if excluded == "environment":
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "1")
    if excluded == "user":
        (config / "settings.json").write_text('{"autoMemoryEnabled": false}', encoding="utf-8")

    if excluded == "worker":
        db.add_agent(Agent("parent", workspace.id, "supervisor", "claude", None, "interactive",
                           "idle", "", None, time.time()))
    assert not _start(db, workspace, config, "chat", parent="parent" if excluded == "worker" else None,
                      headless=True if excluded == "headless" else None)
