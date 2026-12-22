"""The shared reuse/simplicity/scope guidance (brindle.engineering) reaches
every building worker and every reviewer through their role briefs, whatever
the profile."""
import time
from pathlib import Path

import pytest

from brindle import agents, engineering, workspaces
from brindle.db import Agent


def _custom(repo, name, head):
    d = Path(repo) / ".brindle" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(f"---\nname: {name}\n{head}\nprovider: codex\n---\nWork.\n")


@pytest.mark.variant("the brief code runs in other tests, but none checks which shared guidance "
                     "each brief path carries (regression: a completion audit's brief had no review guidance)")
def test_builders_get_implementation_guidance_and_reviewers_review_guidance(db, repo):
    ws = workspaces.create(db, str(repo), "feat").workspace
    _custom(repo, "my-dev", "extends: developer")
    _custom(repo, "my-reviewer", "extends: reviewer")   # an ad hoc reviewer, started with assign
    _custom(repo, "security-auditor", "role: reviewer")   # standalone: its role says it reviews
    for name, builds in (("my-dev", True), ("my-reviewer", False), ("security-auditor", False)):
        brief = agents.worker_brief(ws, agents.is_review_profile(name, str(repo)))
        assert (engineering.WORKER in brief, engineering.REVIEW in brief) == (builds, not builds), name
    for report_only in (False, True):
        sub = agents.subagent_prompt("You are a subagent.", "add a flag", ws, None, report_only)
        assert (engineering.WORKER in sub, engineering.REVIEW in sub) == (not report_only, report_only)
    for branch_review in (True, False):   # a branch review; a completion audit (no branch sha)
        assert agents.review_brief(ws, branch_review).count(engineering.REVIEW) == 1, branch_review


@pytest.mark.variant("regression: fails on base, where a handoff_detached fresh start skipped decoration")
def test_detached_handoff_worker_restarted_fresh_keeps_its_brief(db, repo):
    """Regression: without prompt_cache_prefix the brief rides in the task's
    footer, and a detached handoff (stored raw, like assign) restarted without
    its conversation got its bare task back: no guidance, no report_result."""
    (Path(repo) / ".brindle").mkdir(exist_ok=True)
    (Path(repo) / ".brindle" / "config.json").write_text('{"prompt_cache_prefix": false}')
    ws = workspaces.create(db, str(repo), "feat").workspace
    db.add_agent(Agent("w1", ws.id, "developer", "codex", None, "handoff_detached", "idle", "@0", None,
                       time.time(), task="add a flag"))
    prompt = agents._fresh_start_prompt(db, db.get_agent("w1"), ws, agents.get_provider("codex"), "")
    assert engineering.WORKER in prompt
