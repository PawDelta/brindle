"""The shared reuse/simplicity/scope guidance (brindle.engineering) reaches
supervisors, and a worker's later review rounds ask it to reassess the
design rather than patch again."""
import json
import time

import pytest

from git_lines import adopt_root
from brindle import agents, engineering, pipeline, workspaces
from brindle.config import load_repo_config
from brindle.db import Agent
from test_merge_order import add


@pytest.mark.variant("supervisor launch assembly runs in other tests, but none checks the shared "
                     "guidance lands in it exactly once, for a session's chat or a delegated supervisor; "
                     "the composed rows are a regression: the model's role used to decide")
@pytest.mark.parametrize("mode, model, agent, design", [
    ("interactive", "supervisor", None, 1),   # a session's chat
    ("assign", "supervisor", None, 1),        # a delegated supervisor
    ("assign", "dev.gpt", "supervisor", 1),   # composed: the agent's role decides, not its model's
    ("assign", "supervisor", "developer", 0),
])
def test_launched_supervisor_carries_design_and_implementation_guidance_once(db, repo, mode, model, agent, design):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({"rules": ["Push once per batch."]}))
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("s1", ws.id, model, "codex", None, mode, "idle", "@0", None, time.time()))
    db.update_agent("s1", agent=agent)
    prompt = agents._profile_for(db, db.get_agent("s1"), ws).prompt
    assert (prompt.count(engineering.DESIGN), prompt.count(engineering.IMPLEMENTATION)) == (design, 1)


@pytest.mark.variant("the fix-round lines run in other pipeline tests, but none checks that only "
                     "review findings at a second commit ask for a reassessment")
def test_repeat_review_findings_ask_for_a_design_reassessment(db, repo, monkeypatch):
    """A failed check run, then a first review's findings: no reassessment,
    though both are fix rounds. A second commit's review findings: reassess."""
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({"review_stall_stop": False}))
    root = adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor", status="processing")
    ws = workspaces.create(db, str(repo), "feat").workspace
    add(db, ws, "w1", "assign", parent="boss", status="done", result="done", task="Add the None check")
    add(db, ws, "rev", "review", "reviewer", parent="boss")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "boss")
    monkeypatch.setattr(agents, "reconcile", lambda db_, a, **kw: a)
    launched = []
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws_, *, prompt, resume, **kw: launched.append(prompt))
    db.update_agent("w1", pipeline="checking")
    pipeline._send_back(db, ws, db.get_agent("w1"), load_repo_config(str(repo)), "test_x failed", False,
                        subject="Checks on your branch", verb="failed", what="checks", sender_id=None)
    assert engineering.REPEAT_FINDINGS not in launched[-1]
    for sha, expected in (("a" * 40, False), ("b" * 40, True)):
        db.update_agent("w1", pipeline="reviewing")
        db.add_review(ws.id, sha, "rev", False, "- blocker: missing check for None.")
        assert pipeline.on_review(db, db.get_agent("rev"), ws, False, "- blocker: missing check for None.")
        assert (engineering.REPEAT_FINDINGS in launched[-1]) is expected, sha
