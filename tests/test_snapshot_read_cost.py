import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import tmux, usage, view
from brindle.daemon import routes_read
from brindle.db import Agent, DB, Workspace
from brindle.service import inbox


@pytest.mark.variant("Counts agent queries across live and paused lists with descendants in several workspaces")
def test_session_list_reads_agent_rows_once(monkeypatch):
    db = DB(":memory:")
    for i in range(3):
        key = str(i)
        db.add_workspace(Workspace(key, "/repo", key, "worktree", key, "main", key, None, key, i))
        db.add_agent(Agent(key, key, "lead", "codex", None, "interactive", "paused", "", None, i))
        db.add_agent(Agent(f"child-{i}", key, "worker", "codex", key, "assign", "done", "", None, i))
    monkeypatch.setattr(routes_read, "_shared_panes", lambda db: (tmux.PaneSnapshot(), {}))
    request = SimpleNamespace(query_params={"repo": "/repo"}, app=SimpleNamespace(state=SimpleNamespace()))
    reads = []
    db.conn.set_trace_callback(reads.append)

    rows = routes_read.list_sessions.__wrapped__(db, request)

    assert [row["id"] for row in rows] == ["2", "1", "0"]
    assert sum("FROM agents a LEFT JOIN agent_roles" in sql for sql in reads) == 1


@pytest.mark.variant("Counts queries and agent loads when several workspaces have no document requests")
def test_inbox_doc_scan_skips_workspaces_without_requests():
    db = DB(":memory:")
    for i in range(3):
        key = str(i)
        db.add_workspace(Workspace(key, "/repo", key, "worktree", key, "main", key, None, key, i))
        db.add_agent(Agent(key, key, "lead", "codex", None, "interactive", "paused", "", None, i))
    reads = []
    db.conn.set_trace_callback(reads.append)

    assert inbox._doc_items(db, "/repo", set()) == []
    assert sum("FROM doc_requests" in sql for sql in reads) == 1
    assert not any("FROM agents a LEFT JOIN agent_roles" in sql for sql in reads)


@pytest.mark.variant("Counts calendar conversions for two recent agents with distinct start times in one rendering")
def test_rollout_lookups_share_date_conversion(tmp_path, monkeypatch):
    rollouts = usage.Rollouts(tmp_path)
    localtime = time.localtime
    converted = []

    def counted(day):
        converted.append(day)
        return localtime(day)

    now = 1_700_000_000.0
    monkeypatch.setattr(usage, "time", SimpleNamespace(time=lambda: now, localtime=counted, strftime=time.strftime))
    first_started = now - 5 * 86400
    for cwd, started in (("first", first_started), ("second", first_started + 1800)):
        assert usage.find_codex_rollout(None, str(tmp_path / cwd), started, rollouts=rollouts) is None
    assert len(converted) == 4  # The two endpoints per lookup, regardless of how many days overlap.


@pytest.mark.variant("Counts checkout work for a retained private review and checks live and missing-verdict rows")
def test_snapshot_skips_git_and_agent_liveness_for_a_completed_private_pr_review(tmp_path, monkeypatch):
    db = DB(":memory:")
    ids = [f"repo/pr-review-{i:032x}" for i in range(4)] + ["repo/ordinary"]
    sha = "a" * 40
    panes = tmux.PaneSnapshot(tmux.current_server())
    panes["%2"] = True
    for i, (key, window, result) in enumerate(zip(ids, ("%1", "%2", "", "", ""),
                                                  ("approved", "approved", None, "approved", "approved"))):
        checkout = tmp_path / f"brindle-pr-review-{i}" / "tree"
        checkout.mkdir(parents=True)
        db.add_workspace(Workspace(key, str(tmp_path), key.split("/")[1], "main", "HEAD", sha,
                                   str(checkout), None, key, i))
        db.add_agent(Agent(key, key, "reviewer", "claude", None, "review", "done", window, result, i, review_sha=sha))
        if i != 3:
            db.add_review(key, sha, key, True, "approved")
    looked = []
    checked = []

    def alive(agent, panes=None):
        checked.append(agent.id)
        return bool(panes and panes.get(agent.tmux_window))

    monkeypatch.setattr(view.agents, "is_alive", alive)

    def counts(ws):
        looked.append(ws.id)
        return view.GitCounts()

    counts.pending = []
    monkeypatch.setattr(view, "KnownGit", lambda db: counts)
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    stat = os.stat
    completed_checkout = tmp_path / "brindle-pr-review-0" / "tree"
    file_checks = []

    def record_stat(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and (completed_checkout == Path(path) or completed_checkout in Path(path).parents):
            file_checks.append(path)
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        sql = []
        db.conn.set_trace_callback(sql.append)
        patch.setattr(os, "stat", record_stat)
        rows = routes_read._snapshot_rows(db, str(tmp_path), read_screens=False)
    assert {row["id"] for row in rows} == set(ids[1:])
    assert set(looked) == set(ids[1:])
    assert ids[0] not in checked
    assert not file_checks
    assert sum("FROM reviews WHERE workspace_id" in query for query in sql) == 1

    rows = view.snapshot(db, str(tmp_path), panes, read_screens=False, known_git=counts)
    assert {row["id"] for row in rows} == set(ids)  # CLI listing still includes the checkout
    looked.clear()
    checked.clear()
    db.set_status(ids[0], "starting")
    rows = routes_read._snapshot_rows(db, str(tmp_path), read_screens=False)
    assert {row["id"] for row in rows} == set(ids)
    assert ids[0] in looked
    assert ids[0] in checked
