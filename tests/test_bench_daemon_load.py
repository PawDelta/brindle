from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import pytest

from brindle import tasks, view
from brindle.db import DB

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bench_daemon_load  # noqa: E402


def test_workload_preserves_mix_and_bursts_in_short_windows():
    minute = list(bench_daemon_load.schedule(60))
    short = list(bench_daemon_load.schedule(35))
    mix = Counter(name for _, name, _ in minute)

    assert mix == {
        "goal": 39, "readiness": 17, "transcript": 15, "list_sessions": 13,
        "snapshot": 6, "inbox": 5, "routing": 2, "token-saving": 2, "permission asks": 1,
    }
    assert all(0 <= at < 35 for at, _, _ in short)
    for burst, calm in ((0, 4), (20, 24), (40, 44)):
        burst_count = sum(burst <= at < calm for at, _, _ in minute)
        calm_count = sum(calm <= at < calm + 4 for at, _, _ in minute)
        assert burst_count >= 3 * calm_count


def test_overrunning_replay_is_not_compared():
    assert bench_daemon_load.check_window(35.1, 35, .1) == 35.1
    with pytest.raises(RuntimeError):
        bench_daemon_load.check_window(50, 35, .1)
    with pytest.raises(RuntimeError):
        bench_daemon_load.check_window(35.1, 35, 5)


def test_late_finish_does_not_lower_measured_work():
    def sample(n):
        routes = {key: {"runs": n, "cpu_ms": n, "process_cpu_ms": n, "subprocesses": 0}
                  for *_, key, _ in bench_daemon_load.ROUTES}
        return {"cpu": [n, 0], "cycles": None, "routes": routes}

    on_time, late = (bench_daemon_load.report("run", sample(0), sample(10), elapsed)[1] for elapsed in (35, 36.9))
    assert late == on_time


def test_fixture_keeps_one_finished_reviewer_per_leftover_worktree(tmp_path):
    repo = tmp_path / "repo"
    base = "a" * 40
    heads = ["b" * 40, "c" * 40]
    db = DB(":memory:")
    now = datetime(2026, 7, 1, tzinfo=timezone.utc)

    with closing(db.conn) as conn:
        bench_daemon_load.seed_records(db, tmp_path, repo, heads, base, now, "bench-fixture-test")
        assert conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == 26
        rows = conn.execute(
            "SELECT w.path, w.kind, w.branch, w.base_branch, a.mode, a.status, a.parent_id,"
            " a.review_sha, r.sha, a.dismissed_at IS NOT NULL"
            " FROM workspaces w LEFT JOIN agents a ON a.workspace_id=w.id"
            " LEFT JOIN reviews r ON r.workspace_id=w.id AND r.reviewer_id=a.id"
            " WHERE w.id LIKE 'repo/pr-review-%' ORDER BY w.id")
        assert [tuple(row) for row in rows] == [
            (str(tmp_path / "reviews" / f"brindle-pr-review-{i:032x}" / "tree"),
             "main", "HEAD", base, "review", "done", None, head, head, 1)
            for i, head in enumerate(heads)
        ]
        assert conn.execute("SELECT COUNT(*) FROM agents WHERE status IN ('idle','waiting')").fetchone()[0] == 20
        live_workers = dict(conn.execute(
            "SELECT parent_id, COUNT(*) FROM agents WHERE parent_id IS NOT NULL AND status='waiting'"
            " GROUP BY parent_id").fetchall())
        assert live_workers.pop(bench_daemon_load.ROOT_ID) == 2
        assert len(live_workers) == 3 and sum(live_workers.values()) == 14
        assert conn.execute("SELECT COUNT(*) FROM agents WHERE parent_id=? AND status='done'",
                            (bench_daemon_load.ROOT_ID,)).fetchone()[0] == 240
        reviewers = [agent for agent in db.list_agents() if agent.mode == "review"]
        assert reviewers and all(view.past_worker(agent) for agent in reviewers)
        pending, = tasks.queued(db)
        assert pending.state == "pending" and pending.caller_id == bench_daemon_load.ROOT_ID
        assert Counter(task.state for task in db.list_tasks()) == {"pending": 1, "cancelled": 190, "started": 9}
        dependencies = json.loads(pending.depends_on)
        assert tasks.unmet_dependencies(db, db.get_workspace(pending.caller_ws_id), dependencies,
                                        caller_id=pending.caller_id, inspect=False) == dependencies


def test_snapshot_requires_the_live_workspaces_even_with_review_rows():
    expected = {"ws-0", "ws-1"}
    snapshot = [{"id": "ws-0"}, {"id": "repo/pr-review-1"}]

    with pytest.raises(RuntimeError):
        bench_daemon_load.check_snapshot(snapshot, expected)
    bench_daemon_load.check_snapshot(snapshot + [{"id": "ws-1"}], expected)
