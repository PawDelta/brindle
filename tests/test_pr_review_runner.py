"""The PR reviewer launch (brindle.pr_review_runner) against a fake Codex CLI."""
import json
import shutil
import sys
from pathlib import Path

import conftest
import pytest

from brindle import airgap, git, pr_review

# The fake reviewer: it refuses to run unless launched read-only with no MCP
# servers and without brindle's identity or a GitHub token, then answers as
# FAKE_REVIEW says, naming the files its working directory holds.
FAKE_CODEX = r'''
import json, os, re, sys
open(os.environ["FAKE_RAN"], "w").close()
argv = sys.argv[1:]
if argv[argv.index("--sandbox") + 1] != "read-only" or "mcp_servers={}" not in argv:
    sys.exit(3)
if "GH_TOKEN" in os.environ or "BRINDLE_AGENT_ID" in os.environ:
    sys.exit(4)
out = argv[argv.index("--output-last-message") + 1]
prompt = sys.stdin.read()
base = re.search(r"Base commit: (\w+)", prompt).group(1)
head = re.search(r"Head commit: (\w+)", prompt).group(1)
mode = os.environ["FAKE_REVIEW"]
if mode == "crash":
    sys.exit(1)
seen = " ".join(sorted(n for n in os.listdir(".") if n != ".git"))
block = {"base": base, "head": head, "complete": True, "approved": False, "summary": "done",
         "findings": [{"priority": "P2", "title": "saw " + seen, "location": "a.py:1", "detail": ""}]}
if mode == "approve":
    block.update(approved=True, findings=[])
elif mode == "wrong-head":
    block["head"] = "0" * 40
elif mode == "incomplete":
    block["complete"] = False
elif mode == "approve-with-finding":
    block["approved"] = True
reply = "notes\n" if mode == "no-block" else "notes\n```brindle-review\n" + json.dumps(block) + "\n```\n"
with open(out, "w", encoding="utf-8") as f:
    f.write(reply)
'''


def _change(path, name, text=None):
    file = Path(path) / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text or name)
    git.run(["add", name], path)
    git.run(["commit", "-qm", name], path)
    return git.head(path)


@pytest.fixture
def reviewer(repo, tmp_path, monkeypatch):
    """``repo`` reviewed by the built-in Codex reviewer, played by FAKE_CODEX."""
    config = Path(repo) / ".brindle" / "config.local.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"review_profile": "review.gpt"}))
    monkeypatch.setenv("FAKE_RAN", str(tmp_path / "reviewer-ran"))
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir()
    fake.write_text(f"#!{sys.executable}\n{FAKE_CODEX}", encoding="utf-8")
    fake.chmod(0o755)
    if conftest._WINDOWS:
        fake = conftest._windows_program(fake, FAKE_CODEX)
    monkeypatch.setenv("BRINDLE_CODEX_BIN", str(fake))

    def run(mode):
        monkeypatch.setenv("FAKE_REVIEW", mode)
        return pr_review.run_reviewer(pin)

    base = git.head(repo)
    # The PR's own agent settings and a git hook it would run on checkout.
    _change(repo, ".claude/settings.json", "{}")
    _change(repo, ".codex/config.toml", "")
    _change(repo, ".githooks/post-checkout", f"#!/bin/sh\ntouch '{tmp_path / 'hook-ran'}'\n")
    (Path(repo) / ".githooks" / "post-checkout").chmod(0o755)
    git.run(["add", ".githooks"], repo)
    git.run(["commit", "-qm", "hook mode", "--allow-empty"], repo)
    pin = pr_review.Target(str(repo), base, _change(repo, "on-pr"))
    git.run(["config", "core.hooksPath", ".githooks"], repo)
    return run


def test_reviewer_sees_only_the_pinned_head_and_leaves_the_checkout(repo, reviewer, tmp_path, monkeypatch):
    local = _change(repo, "local-only")
    # Another worktree whose folder is away for now: its record isn't the review's to drop.
    away = tmp_path / "away"
    git.run(["-c", f"core.hooksPath={tmp_path / 'no-hooks'}", "worktree", "add", "-q", "--detach", str(away)], repo)
    shutil.rmtree(away)
    monkeypatch.setenv("GH_TOKEN", "gh-secret")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")

    verdict = reviewer("finding")

    assert not verdict.approved
    assert "on-pr" in verdict.summary and "local-only" not in verdict.summary
    assert ".claude" not in verdict.summary and ".codex" not in verdict.summary
    assert not (tmp_path / "hook-ran").exists()
    assert git.head(repo) == local
    listed = git.out(["worktree", "list", "--porcelain"], repo).split("\nworktree ")
    assert len(listed) == 2 and listed[1].startswith(str(away))


def test_reviewer_air_gap_mode_refuses_stops_the_review_before_launch(reviewer, tmp_path, monkeypatch):
    monkeypatch.setenv(airgap.ENV, "1")    # the variable, not a config: a config arms the whole process
    with pytest.raises(RuntimeError, match="^Review incomplete"):
        reviewer("approve")
    assert not (tmp_path / "reviewer-ran").exists()


def test_reviewer_approves_a_complete_review_with_no_findings(reviewer):
    assert reviewer("approve").approved


@pytest.mark.parametrize("mode", ["no-block", "wrong-head", "incomplete", "approve-with-finding", "crash"])
def test_reviewer_fails_closed_on_output_that_isnt_a_complete_review(reviewer, mode):
    with pytest.raises(RuntimeError, match="^Review incomplete"):
        reviewer(mode)
