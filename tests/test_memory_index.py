import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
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


@pytest.mark.variant("the person's own settings choose the folder")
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


def _choose_folder(checkout, config, name, lines, file="settings.local.json", **settings):
    folder = config / name
    folder.mkdir(parents=True)
    (folder / "MEMORY.md").write_text("- topic\n" * lines, encoding="utf-8")
    (checkout / ".claude").mkdir(exist_ok=True)
    (checkout / ".claude" / file).write_text(
        json.dumps({"autoMemoryDirectory": str(folder), **settings}), encoding="utf-8")


@pytest.mark.parametrize(("file", "settings", "asked"), [
    pytest.param("settings.local.json", {}, True,
                 marks=pytest.mark.variant("a personal choice for one project counts")),
    pytest.param("settings.local.json", {"permissions": {"blockReadsOutsideWorkingDirectories": True}}, False,
                 marks=pytest.mark.variant("Claude ignores the choice under this restriction")),
    pytest.param("settings.json", {}, False,
                 marks=pytest.mark.variant("a repository must not choose the file brindle opens")),
])
def test_session_start_follows_only_a_personal_folder_choice(db, memory_project, file, settings, asked):
    workspace, config, index = memory_project
    index.write_text("- topic\n" * (1 if asked else 180), encoding="utf-8")   # the folder not in use
    _choose_folder(Path(workspace.path), config, "chosen", 180, file, **settings)

    assert bool(_start(db, workspace, config, "chat")) is asked


@pytest.mark.skipif(os.name == "nt", reason="Claude reads only the launch folder's local settings on Windows")
@pytest.mark.variant("the main checkout's choice beats the linked one's")
def test_linked_checkout_follows_the_main_checkouts_folder_choice(db, repo, tmp_path, monkeypatch):
    checkout = tmp_path / "linked"
    git.add_worktree(repo, checkout, "linked", "main")
    monkeypatch.setattr(memory_index, "_GIT_PROBE_BUDGET", 60)
    config = tmp_path / "claude-profile"
    _choose_folder(checkout, config, "from-linked", 1)
    _choose_folder(Path(repo), config, "from-main", 180)

    assert _start(db, workspaces.adopt_root(db, str(checkout)), config, "chat")["additionalContext"]


def test_linked_checkout_of_a_separate_git_folder(db, repo, tmp_path, monkeypatch):
    monkeypatch.setattr(memory_index, "_GIT_PROBE_BUDGET", 60)
    storage = tmp_path / "storage"
    git.run(["init", "--separate-git-dir", str(storage)], repo)
    checkout = tmp_path / "linked"
    git.add_worktree(repo, checkout, "linked", "main")
    config = tmp_path / "claude-profile"
    index = _memory_path(config, storage)
    index.parent.mkdir(parents=True)
    index.write_text("- topic\n" * 180, encoding="utf-8")

    assert _start(db, workspaces.adopt_root(db, str(checkout)), config, "chat")["additionalContext"]


def test_long_project_name_matches_claudes():
    # Hashes from a separate JavaScript implementation; the rule was checked against Claude Code 2.1.358.
    # The last one's 32-bit number is negative.
    assert memory_index._project_name("/srv/" + "a" * 200) == "-srv-" + "a" * 195 + "-7bwfuv"
    assert memory_index._project_name("/srv/" + "k" * 200) == "-srv-" + "k" * 195 + "-xlx2gp"


@pytest.mark.variant("a repository can commit the personal settings file")
def test_a_committed_local_settings_file_is_not_a_personal_choice(db, repo, tmp_path, monkeypatch):
    monkeypatch.setattr(memory_index, "_GIT_PROBE_BUDGET", 60)
    config = tmp_path / "claude-profile"
    _choose_folder(Path(repo), config, "chosen", 180)
    workspace = workspaces.adopt_root(db, str(repo))
    git.run(["add", "-f", ".claude/settings.local.json"], repo)
    assert not _start(db, workspace, config, "committed")

    git.run(["rm", "-q", "--cached", ".claude/settings.local.json"], repo)
    assert _start(db, workspace, config, "personal")["additionalContext"]


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
@pytest.mark.variant("each file a repository can turn into a link")
def test_linked_project_settings_are_never_opened(db, memory_project, monkeypatch, name):
    workspace, config, index = memory_project
    index.write_text("- topic\n" * 180, encoding="utf-8")
    target = config / "target.json"
    target.write_text("{}", encoding="utf-8")
    settings = Path(workspace.path) / ".claude"
    settings.mkdir()
    (settings / name).symlink_to(target)
    opened = []
    real = memory_index._open_nonblocking
    monkeypatch.setattr(memory_index, "_open_nonblocking",
                        lambda path, flags: opened.append(Path(path).name) or real(path, flags))

    assert not _start(db, workspace, config, "chat")
    assert name not in opened


def test_a_failed_read_keeps_the_cooldown(db, memory_project, monkeypatch):
    workspace, config, index = memory_project
    index.write_text("- topic\n" * 180, encoding="utf-8")
    assert _start(db, workspace, config, "first")

    def refuse(path, flags):
        raise PermissionError(path)

    with monkeypatch.context() as patch:
        patch.setattr(memory_index, "_open_nonblocking", refuse)
        assert not _start(db, workspace, config, "unreadable")
    assert not _start(db, workspace, config, "again")


@pytest.mark.variant("a reset must not erase an ask made after it looked")
def test_a_late_reset_keeps_another_sessions_newer_ask(db, memory_project, monkeypatch):
    workspace, config, index = memory_project
    now = time.time()
    monkeypatch.setattr(memory_index, "time", lambda: now)
    index.write_text("- topic\n" * 180, encoding="utf-8")
    assert _start(db, workspace, config, "first")
    now += 24 * 60 * 60
    index.write_text("- topic\n", encoding="utf-8")
    measure = memory_index._index_size

    def refill_after_measuring(path):
        size = measure(path)
        monkeypatch.setattr(memory_index, "_index_size", measure)
        index.write_text("- topic\n" * 180, encoding="utf-8")
        assert _start(db, workspace, config, "meanwhile")
        return size

    monkeypatch.setattr(memory_index, "_index_size", refill_after_measuring)
    assert not _start(db, workspace, config, "late")
    assert not _start(db, workspace, config, "after")


@pytest.mark.variant("an index that refills after a tidy asks before the day is up")
def test_session_start_asks_again_once_a_tidied_index_refills(db, memory_project):
    workspace, config, index = memory_project
    asked = []
    for lines in (180, 20, 205, 205):
        index.write_text("- topic\n" * lines, encoding="utf-8")
        asked.append(bool(_start(db, workspace, config, f"chat-{len(asked)}")))
    assert asked == [True, False, True, False]


@pytest.mark.variant("a link moved mid-check must not silence the new file")
def test_retargeted_index_keeps_its_own_reminder(db, memory_project, monkeypatch):
    workspace, config, index = memory_project
    old, new = config / "old.md", config / "new.md"
    old.write_text("- topic\n" * 180, encoding="utf-8")
    new.write_text("- topic\n" * 180, encoding="utf-8")
    index.symlink_to(old)
    measure = memory_index._index_size

    def retarget_after_measuring(path):
        size = measure(path)
        index.unlink()
        index.symlink_to(new)
        return size

    monkeypatch.setattr(memory_index, "_index_size", retarget_after_measuring)
    assert _start(db, workspace, config, "first")
    assert _start(db, workspace, config, "second")   # the new file was never asked about


@pytest.mark.parametrize("excluded", [
    pytest.param("small", marks=pytest.mark.variant("one line under the threshold must not ask")),
    pytest.param("worker", marks=pytest.mark.variant("a worker must not tidy its supervisor's memory")),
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
