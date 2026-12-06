"""The subagent provider: brindle manages the workspace, the supervisor's own
Agent tool does the work."""

import asyncio
import os
import time

import pytest

from conftest import sh
from brindle import agents, bus, mcp_server, tmux, view, workspaces
from brindle.db import Agent


@pytest.fixture
def boss(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@0", None, time.time()))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    return ws


def _started(db) -> Agent:
    [worker] = [a for a in db.list_agents() if a.provider == "subagent"]
    return worker


def _subagent(db, workspace_id, agent_id, parent_id):
    worker = Agent(agent_id, workspace_id, "developer", "subagent", parent_id, "handoff_detached",
                   "processing", "", "previous result", time.time())
    db.add_agent(worker)
    return worker


def _completion_state(db, worker):
    return (db.get_agent(worker.id), db.get_workspace(worker.workspace_id), db.list_agents(),
            bus.tail(db))


def test_handoff_makes_a_workspace_and_starts_nothing(db, boss, monkeypatch):
    before = db.list_agents()
    for mode in ("interactive", "review"):
        with pytest.raises(agents.AgentError):
            agents.spawn(db, boss, "subagent", prompt="x", mode=mode)
        assert db.list_agents() == before

    def no_tmux(*a, **k):
        raise AssertionError("a subagent worker gets no tmux window")

    monkeypatch.setattr(tmux, "new_window", no_tmux)
    monkeypatch.setattr(tmux, "ensure_session", no_tmux)
    t0 = time.time()
    out = asyncio.run(mcp_server.handoff("subagent", "Add a greeting to app.py", branch="feat/greet",
                                         done_when="python app.py prints hello"))
    assert time.time() - t0 < 30  # doesn't wait for the work
    worker = _started(db)
    ws = db.get_workspace(worker.workspace_id)
    assert ws.kind == "worktree" and ws.branch == "feat/greet" and ws.base_branch == "main"
    assert os.path.isdir(ws.path)
    assert worker.parent_id == "boss" and worker.mode == "handoff_detached"   # nobody waits on a handoff
    assert worker.tmux_window == "" and worker.status == "processing"
    # The reply says exactly what to do next.
    for piece in (ws.path, "feat/greet", worker.id, "complete_subagent", "Agent tool",
                  f'workspace_diff("{ws.id}")'):
        assert piece in out
    prompt = out.split("----- prompt for your Agent tool -----\n")[1].split("\n----- end of prompt")[0]
    assert prompt == worker.task
    assert "Add a greeting to app.py" in prompt and "python app.py prints hello" in prompt
    assert f"cd {ws.path} && " in prompt and "commit" in prompt.lower()
    assert "report_result" not in prompt  # the subagent shares the supervisor's brindle tools


def test_other_supervisor_cannot_complete_subagent(db, boss, monkeypatch):
    worker = _subagent(db, boss.id, "worker", "boss")
    db.add_agent(Agent("other", boss.id, "supervisor", "claude", None, "interactive",
                       "processing", "@0", None, time.time()))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "other")
    before = _completion_state(db, worker)

    out = mcp_server.complete_subagent(worker.id, "unauthorized result")

    assert _completion_state(db, worker) == before
    assert "Not completed" in out


@pytest.mark.variant("authorized direct-parent completion is a distinct caller relationship with no additional measured coverage")
def test_parent_can_complete_own_subagent(db, boss):
    worker = _subagent(db, boss.id, "worker", "boss")

    out = mcp_server.complete_subagent(worker.id, "parent result")

    assert out.startswith("Recorded")
    done = db.get_agent(worker.id)
    assert done.result == "parent result" and done.status == "done"


@pytest.mark.variant("session-root ancestry completion is a distinct nested-supervisor authorization variant with no additional measured coverage")
def test_session_root_can_complete_nested_subagent(db, boss, monkeypatch):
    db.add_agent(Agent("child", boss.id, "supervisor", "claude", "boss", "interactive",
                       "processing", "@0", None, time.time()))
    worker = _subagent(db, boss.id, "nested-worker", "child")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")

    out = mcp_server.complete_subagent(worker.id, "root result")

    assert out.startswith("Recorded")
    done = db.get_agent(worker.id)
    from brindle import redact  # DIAG
    names = [k for k, v in os.environ.items() if v.strip() == "root"]
    assert done.result == "root result" and done.status == "done", (names, [k for k in os.environ if redact._SECRET_NAME.search(k)])


@pytest.mark.parametrize("caller_id", [
    pytest.param(None, marks=pytest.mark.variant("missing BRINDLE_AGENT_ID must remain denied")),
    pytest.param("missing", marks=pytest.mark.variant("unknown BRINDLE_AGENT_ID must remain denied")),
])
def test_completion_requires_a_valid_brindle_caller(db, boss, monkeypatch, caller_id):
    worker = _subagent(db, boss.id, "worker", "boss")
    if caller_id is None:
        monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
    else:
        monkeypatch.setenv("BRINDLE_AGENT_ID", caller_id)
    before = _completion_state(db, worker)

    out = mcp_server.complete_subagent(worker.id, "unauthorized result")

    assert _completion_state(db, worker) == before
    assert "Not completed" in out


@pytest.mark.variant("prefix-resolved subagent IDs are a distinct input-resolution variant with no additional measured coverage")
def test_completion_keeps_agent_id_prefix_resolution(db, boss):
    worker = _subagent(db, boss.id, "subagent-worker", "boss")

    out = mcp_server.complete_subagent("subagent-", "prefix result")

    assert out.startswith("Recorded")
    done = db.get_agent(worker.id)
    assert done.result == "prefix result" and done.status == "done"


@pytest.mark.slow("the subagent provider's one end-to-end run: a real worktree, commit, "
                  "merge and removal, about a hundred git commands")
def test_subagent_is_working_until_completed_then_merges_and_removes(db, boss, repo):
    process_worker = Agent("process", boss.id, "developer", "claude", "boss", "assign", "processing",
                           "@1", None, time.time())
    db.add_agent(process_worker)
    before = db.get_agent(process_worker.id)
    mcp_server.complete_subagent(process_worker.id, "done")
    assert db.get_agent(process_worker.id) == before

    out = asyncio.run(mcp_server.assign("subagent", "Add a file", branch="feat/file"))
    worker = _started(db)
    ws = db.get_workspace(worker.workspace_id)
    assert "complete_subagent" in out

    # Liveness: no process, yet it's working, not dead.
    assert agents.is_alive(worker)
    entry = view.agent_entry(db, worker, detail=True)
    assert entry["status"] == "processing" and entry["provider"] == "subagent"
    assert "complete_subagent" in mcp_server._await_worker(db, worker.id, wait_seconds=0)

    # brindle can't message it; say so rather than fail obscurely.
    with pytest.raises(agents.AgentError, match="Agent tool"):
        agents.send_message(db, worker.id, "hello")

    # The subagent does its work in the worktree and commits.
    sh("echo new > file.txt && git add file.txt && git commit -qm 'add file'", ws.path)
    reply = mcp_server.complete_subagent(worker.id, "Added file.txt")
    assert "Recorded" in reply and "1 commit(s) ahead" in reply
    done = db.get_agent(worker.id)
    assert done.result == "Added file.txt" and done.status == "done"
    assert not agents.is_alive(done)
    assert view.agent_entry(db, done)["status"] == "done"
    assert "Added file.txt" in mcp_server._await_worker(db, worker.id, wait_seconds=0)
    assert db.pending_count("boss") == 0  # nothing forwarded to the caller's own inbox

    assert "file.txt" in mcp_server.workspace_diff(ws.id)
    db.add_review(ws.id, sh("git rev-parse HEAD", ws.path), None, True, "approved")
    merged = asyncio.run(mcp_server.merge_workspace(ws.id))
    assert merged.startswith("Merged feat/file into main"), merged
    assert (repo / "file.txt").read_text() == "new\n"
    removed = mcp_server.remove_workspace(ws.id, delete_branch=True)
    assert removed.startswith("Removed")
    assert db.get_agent(worker.id) is None and not os.path.exists(ws.path)


def test_pause_and_resume_keep_subagent_records(db, boss, monkeypatch):
    monkeypatch.setattr(tmux, "kill_window", lambda w: None)
    monkeypatch.setattr(tmux, "kill_session", lambda s: None)
    monkeypatch.setattr(tmux, "windows", lambda s: [])
    asyncio.run(mcp_server.assign("subagent", "Open task", branch="feat/open"))
    open_one = _started(db)
    agents.pause(db, "boss")
    assert db.get_agent(open_one.id).status == "paused"
    assert not agents.is_alive(db.get_agent(open_one.id))

    launched = []
    real_launch = agents._launch

    def launch(db_, a, ws, **kw):
        if a.provider == "subagent":
            return real_launch(db_, a, ws, **kw)
        launched.append(a.id)

    monkeypatch.setattr(agents, "_launch", launch)
    agents.resume(db, "boss")
    assert launched == ["boss"]
    assert db.get_agent(open_one.id).status == "processing"
    assert [(e["kind"], e["root_id"], open_one.id in e["payload"]["agents"])
            for e in bus.tail(db, kinds=("session.paused", "session.resumed"))] == [
        ("session.paused", "boss", True), ("session.resumed", "boss", True)]
    assert [e["payload"]["status"] for e in bus.tail(db, kinds=("agent.status",))
            if e["agent_id"] == open_one.id][-2:] == ["paused", "processing"]


