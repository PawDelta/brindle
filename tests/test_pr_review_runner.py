"""The PR review launch (brindle.pr_review_runner) through brindle's real
review dispatch, with a fake reviewer in place of the provider CLI."""
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from brindle import agents, airgap, git, pr_review
from brindle.db import Agent


def _change(path, name, text=None):
    file = Path(path) / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text or name)
    git.run(["add", name], path)
    git.run(["commit", "-qm", name], path)
    return git.head(path)


@pytest.fixture
def review(db, repo, tmp_path, monkeypatch):
    """``run(mode)`` reviews the pinned range of ``repo``. The fake reviewer
    stands in at agents.spawn, where the configured reviewer's CLI would
    start: it records what it was given and saw, then answers through the
    real submit_review as ``mode`` says ("silent": never answers; "edits":
    writes into its checkout first)."""
    seen = {}

    def spawn(db_, ws, profile, *, prompt=None, mode="interactive", review_sha=None, **kw):
        files = sorted(n for n in os.listdir(ws.path) if n != ".git")
        seen.update(profile=profile, prompt=prompt, ws=ws, files=files)
        rid = f"rev-{len(db_.list_agents(ws.id))}"
        db_.add_agent(Agent(rid, ws.id, profile, "claude", kw.get("parent_id"), mode, "idle",
                            f"%fake-{rid}", None, time.time(), review_sha=review_sha))
        if seen["mode"] == "edits":
            (Path(ws.path) / "note.txt").write_text("x")
        if seen["mode"] != "silent":
            agents.submit_review(db_, rid, seen["mode"] == "approve", "saw " + " ".join(files))
        return db_.get_agent(rid)

    monkeypatch.setattr(agents, "spawn", spawn)
    base = git.head(repo)
    # The PR's own agent settings and a git hook it would run on checkout.
    _change(repo, ".claude/settings.json", "{}")
    _change(repo, ".codex/config.toml", "")
    hook = Path(repo) / ".githooks" / "post-checkout"
    _change(repo, ".githooks/post-checkout", f"#!/bin/sh\ntouch '{tmp_path / 'hook-ran'}'\n")
    hook.chmod(0o755)
    git.run(["add", ".githooks"], repo)
    git.run(["commit", "-qm", "hook mode", "--allow-empty"], repo)
    pin = pr_review.Target(str(repo), base, _change(repo, "on-pr"))
    git.run(["config", "core.hooksPath", ".githooks"], repo)

    def run(mode):
        seen["mode"] = mode
        return pr_review.run_reviewer(pin)

    run.seen, run.pin = seen, pin
    return run


def _left_behind(db, repo, seen):
    """What of the review is still there: its workspace record, git's worktree entry, its folder."""
    ws = seen["ws"]
    return (db.get_workspace(ws.id), ws.path in git.out(["worktree", "list"], repo),
            os.path.exists(ws.path))


@pytest.mark.parametrize("profile, approved", [
    pytest.param("review.gpt", False,
                 marks=pytest.mark.variant("a Codex reviewer's findings come back as a negative verdict")),
    pytest.param("review.gemini", True, marks=pytest.mark.variant("an agy reviewer goes through the same path")),
    pytest.param("review.opencode", True,
                 marks=pytest.mark.variant("an OpenCode reviewer goes through the same path")),
    pytest.param("review.qwen3-coder", True,
                 marks=pytest.mark.variant("a native local reviewer goes through the same path")),
])
def test_review_runs_the_configured_reviewer_on_the_pinned_head_and_cleans_up(db, repo, review, tmp_path,
                                                                              monkeypatch, profile, approved):
    from brindle import local_setup

    stub = tmp_path / "agent-cli"     # never run: the fake reviewer stands in for it
    stub.write_text("")
    stub.chmod(0o755)
    for name in ("BRINDLE_CODEX_BIN", "BRINDLE_AGY_BIN", "BRINDLE_OPENCODE_BIN"):
        monkeypatch.setenv(name, str(stub))
    monkeypatch.setattr(local_setup, "memory_problem", lambda p: None)   # the local model fits
    config = Path(repo) / ".brindle" / "config.local.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"review_profile": profile}))
    local = _change(repo, "local-only")
    # Another worktree whose folder is away for now: its record isn't the review's to drop.
    away = tmp_path / "away"
    git.run(["-c", f"core.hooksPath={tmp_path / 'no-hooks'}", "worktree", "add", "-q", "--detach", str(away)], repo)
    shutil.rmtree(away)

    verdict = review("approve" if approved else "findings")

    assert verdict.approved is approved
    seen = review.seen
    assert seen["profile"] == profile
    assert review.pin.head_sha in seen["prompt"] and "Whole-PR review" in seen["prompt"]
    assert seen["ws"].base_branch == review.pin.base_sha
    assert "on-pr" in seen["files"] and "local-only" not in seen["files"]
    assert ".claude" not in seen["files"] and ".codex" not in seen["files"]
    assert verdict.summary.endswith("saw " + " ".join(seen["files"]))
    assert not (tmp_path / "hook-ran").exists()
    assert git.head(repo) == local
    assert _left_behind(db, repo, seen) == (None, False, False)
    listed = git.out(["worktree", "list", "--porcelain"], repo).split("\nworktree ")
    assert len(listed) == 2 and listed[1].startswith(str(away))


@pytest.mark.parametrize("mode", ["silent", "edits"])
def test_review_fails_closed_without_a_verdict_for_the_untouched_head(db, repo, review, mode):
    with pytest.raises(RuntimeError, match="^Review incomplete"):
        review(mode)
    assert _left_behind(db, repo, review.seen) == (None, False, False)


def test_review_stops_before_a_reviewer_starts_when_the_shared_gate_refuses(review, monkeypatch):
    monkeypatch.setenv(airgap.ENV, "1")    # the variable, not a config: a config arms the whole process
    with pytest.raises(RuntimeError, match="^Review incomplete"):
        review("approve")
    assert "prompt" not in review.seen
