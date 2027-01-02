import time
from contextlib import closing
from urllib.parse import urlencode

import pytest
from starlette.requests import Request

from brindle import agents, autopilot, bus
from brindle.daemon import routes_read
from brindle.db import Agent, DB, Workspace


@pytest.mark.variant("A cyclic parent chain must emit each agent once and preserve breadth-first order")
def test_agent_tree_preserves_breadth_first_order_through_cycle(monkeypatch):
    db = DB(":memory:")
    with closing(db.conn):
        ws = Workspace("ws", "/repo", "ws", "root", "main", None, "/repo", None, "session", 0)
        db.add_workspace(ws)
        root = Agent("root", ws.id, "supervisor", "claude", "grandchild", "interactive", "idle",
                     "@0", None, 0)
        for agent in (root, Agent("later", ws.id, "builder", "claude", "root", "assign", "done", "@0", "ok", 2),
                      Agent("earlier", ws.id, "builder", "claude", "root", "assign", "done", "@0", "ok", 1),
                      Agent("grandchild", ws.id, "builder", "claude", "earlier", "assign", "done", "@0", "ok", 0)):
            db.add_agent(agent)
        get_agent = db.get_agent
        visited = set()

        def bounded_get(agent_id):
            assert agent_id not in visited
            visited.add(agent_id)
            return get_agent(agent_id)

        monkeypatch.setattr(db, "get_agent", bounded_get)
        assert [a.id for a in agents.tree(db, "root")] == ["root", "earlier", "later", "grandchild"]


def test_goal_route_shares_tree_for_stage_and_phases(tmp_path, monkeypatch):
    db = DB(":memory:")
    with closing(db.conn):
        repo = str(tmp_path)
        ws = Workspace("ws", repo, "ws", "root", "main", None, repo, None, "session", 0)
        db.add_workspace(ws)
        db.add_agent(Agent("root", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
        db.add_agent(Agent("worker", ws.id, "builder", "claude", "root", "assign", "done", "", "ok", 1))
        db.update_agent("worker", pipeline="reviewing", reviewing_since=2)
        db.add_autopilot("root")
        db.update_autopilot("root", goal="Ship")
        db.set_milestones("root", [("Review", None, None)])
        monkeypatch.setattr("brindle.status_cache.read_head", lambda path: "")
        monkeypatch.setattr("brindle.git.out", lambda *args: "")
        calls = []
        load_tree = agents.tree

        def count_tree(*args):
            calls.append(None)
            return load_tree(*args)

        monkeypatch.setattr(agents, "tree", count_tree)
        request = Request({"type": "http", "query_string": urlencode({"repo": repo, "root": "root"}).encode()})
        result = routes_read.goal.__wrapped__(db, request)
        assert result["goal_phase"] == "in_review"
        assert len(calls) == 1


def test_goal_reads_share_history_and_follow_committed_samples(tmp_path, monkeypatch):
    path = str(tmp_path / "history.db")
    repo = str(tmp_path)
    midnight = 20000 * 86400
    now = midnight + 60
    yesterday = time.strftime("%Y-%m-%d", time.gmtime(midnight - 1))
    oldest = time.strftime("%Y-%m-%d", time.gmtime(midnight - 14 * 86400))
    ws = Workspace("ws", repo, "ws", "root", "main", None, repo, None, "session", now)
    event_reads = []

    def read(root, at=now):
        # The daemon opens a fresh connection for every goal request.
        db = DB(path)
        with closing(db.conn):
            db.conn.set_trace_callback(event_reads.append)
            return autopilot._goal_eta(db, [root], [], at)

    writer = DB(path)
    with closing(writer.conn):
        with monkeypatch.context() as clock:
            clock.setattr(bus.time, "time", lambda: now)
            writer.add_workspace(ws)
        roots = [Agent(f"root{i}", ws.id, "supervisor", "claude", None, "interactive", "idle",
                       "@0", None, now) for i in range(2)]
        with writer.tx() as conn:
            bus.record_stage(conn, oldest, repo, "report_to_merge", [100.] * 5)
            bus.record_stage(conn, yesterday, repo, "report_to_merge", [200.] * 4)
        assert read(roots[0]) == 100
        writer.conn.execute("INSERT INTO events(ts, kind) VALUES (?, 'agent.updated')", (now - 1,))
        event_reads.clear()
        assert read(roots[1], now + 1) == 100
        assert not any("SELECT ts, kind, repo_root, workspace_id, agent_id, payload FROM events" in sql
                       for sql in event_reads)

        writer.conn.executemany(
            "INSERT INTO events(ts, kind, repo_root, workspace_id) VALUES (?,?,?,?)",
            [(midnight - 499, "pipeline.reported", repo, ws.id),
             (midnight - 99, "pipeline.merged", repo, ws.id)],
        )
        assert read(roots[0]) == 150

        stage_event_rows = bus.stage_event_rows
        loaded = []

        def count_loaded(*args, **kwargs):
            rows = stage_event_rows(*args, **kwargs)
            loaded.append(len(rows))
            return rows

        writer.conn.executemany(
            "INSERT INTO events(ts, kind, repo_root, workspace_id) VALUES (?,?,?,?)",
            [(midnight - 899, "pipeline.reported", repo, ws.id),
             (midnight - 99, "pipeline.merged", repo, ws.id)],
        )
        with monkeypatch.context() as reader:
            reader.setattr(bus, "stage_event_rows", count_loaded)
            assert read(roots[1]) == 200
        assert loaded == [2]

        # An interior deletion can leave both id bounds unchanged.
        writer.conn.execute("DELETE FROM events WHERE ts=? AND kind='pipeline.reported'", (midnight - 899,))
        assert read(roots[0]) == 150
        assert bus.prune(writer, older_than=0, now=now + 2) == 5
        assert read(roots[1]) == 150
        assert read(roots[0], now + 86400) == 200
