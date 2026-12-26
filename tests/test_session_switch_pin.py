import pytest

from brindle import agents, autopilot, pipeline
from brindle.config import RepoConfig
from test_handover import REAL_SPAWN, setup  # noqa: F401 - worker worktree and fake launcher


@pytest.fixture
def pinned(db, setup):
    ws, _, task, _ = setup
    db.conn.execute("INSERT INTO session_provider_pins VALUES ('boss', 'codex')")
    return ws, db.get_agent("w1"), task


def test_conflict_without_light_candidate_skips_off_provider_default(db, pinned, monkeypatch):
    ws, worker, task = pinned
    cfg = RepoConfig(default_agent="developer-sonnet", routing={"light": ["developer-sonnet"]},
                     routing_locked={"light": True}, routing_rules=False)
    monkeypatch.setattr(autopilot, "load_repo_config", lambda *_: cfg)
    monkeypatch.setattr(agents, "is_alive", lambda agent, **kw: False)
    monkeypatch.setattr(agents, "admission", lambda *_: "busy")
    pipeline._resolve_conflict(db, worker, ws, cfg, ["parse.py"], "finished")
    assert [t.id for t in db.list_tasks(ws.repo_root)] == [task.id]
    assert db.get_agent(worker.id).merge_failed


def test_heavy_escalation_preserves_worker_when_opus_is_off_provider(db, pinned, monkeypatch):
    ws, worker, task = pinned
    db.update_task(task.id, weight="heavy")
    cfg = RepoConfig(routing={"heavy": ["dev.claude-opus"]}, fable_escalation=True)
    monkeypatch.setattr(agents, "close", lambda db, aid: db.set_status(aid, "paused"))
    monkeypatch.setattr(agents, "admission", lambda *_: "busy")
    monkeypatch.setattr(pipeline, "load_repo_config", lambda *args, **kw: cfg)
    monkeypatch.setattr(pipeline, "_try_merge", lambda *_: "Not merged. Failed checks")
    pipeline._finish_locked(db, worker, ws, None)
    assert db.get_agent(worker.id).status == worker.status
    assert db.get_agent(worker.id).merge_failed


def test_spawn_checks_resolved_provider_for_descendant(db, pinned, monkeypatch):
    ws, worker, _ = pinned
    monkeypatch.setattr(agents, "_launch", lambda *args, **kw: None)
    with pytest.raises(agents.AgentError, match="codex"):
        REAL_SPAWN(db, ws, "developer-codex", provider_name="claude", parent_id=worker.id, mode="assign")
    assert [a.id for a in db.list_agents(ws.id)] == [worker.id]
