from dataclasses import replace

import pytest

from brindle import agents, cull, gates, git, pipeline
from brindle.config import RepoConfig
from brindle.db import Agent, Workspace


@pytest.fixture
def restarted_review(db, tmp_path, monkeypatch):
    ws = Workspace("proj/feat", str(tmp_path), "feat", "worktree", "feat", "main", str(tmp_path), None, "s", 1)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, 1))
    db.add_agent(Agent("worker", ws.id, "developer", "claude", "boss", "assign", "done", "@2", "done", 2))
    db.update_agent("worker", pipeline="reviewing", reviewing_since=10, review_restarted=10)
    monkeypatch.setattr(gates, "head", lambda ws: "new")
    cfg = RepoConfig(pipeline=True, checks=["check"])
    monkeypatch.setattr(cull, "load_repo_config", lambda root: cfg)
    monkeypatch.setattr(pipeline, "load_repo_config", lambda root, **kw: cfg)
    monkeypatch.setattr(agents, "_review_choice", lambda *args, **kw: ("reviewer", None))
    sent = []
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **kw: sent.append(body))
    return ws, sent, 10 + cull.UNPICKED_AFTER + 1


def test_restarted_review_only_nudges_when_idle(db, restarted_review):
    ws, sent, now = restarted_review
    with gates.marker("checks-running", ws.id):
        cull.note_reported_stuck(db, now, {})
        assert not sent
    with pipeline.review_run(ws.id):
        cull.note_reported_stuck(db, now, {})
        assert not sent
    agents._review_request_file(ws.id, "reviewer").write_text("request\nnew\n10\n10")
    with gates.marker("review-request", "request"):
        cull.note_reported_stuck(db, now, {})
        assert not sent
    # The helper died and left its expired claim behind.
    cull.note_reported_stuck(db, now, {})
    assert len(sent) == 1


def test_failed_head_recheck_skips_only_that_workspace(db, restarted_review, monkeypatch, tmp_path):
    ws, sent, now = restarted_review
    path = tmp_path / "later"
    path.mkdir()
    later = replace(ws, id="proj/later", name="later", branch="later", path=str(path), tmux_session="later")
    db.add_workspace(later)
    db.add_agent(Agent("other", later.id, "developer", "claude", "boss", "assign", "done", "@3", "done", 3))
    db.update_agent("other", pipeline="reviewing", reviewing_since=10, review_restarted=10)
    reads = 0

    def head(workspace):
        nonlocal reads
        if workspace.id == ws.id:
            reads += 1
            if reads == 2:
                raise git.GitError("worktree gone")
        return "new"

    monkeypatch.setattr(gates, "head", head)
    cull.note_reported_stuck(db, now, {})
    assert db.get_agent("worker").stuck_noted is None
    assert db.get_agent("other").stuck_noted == 10
    assert len(sent) == 1
