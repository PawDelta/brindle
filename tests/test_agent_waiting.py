from __future__ import annotations

import os
import time
from typer.testing import CliRunner

from brindle import agents, autopilot, config, cull, fair_share, mcp_server, policy, supervisor_state, tasks, view
from brindle.cli import app
from brindle.db import Agent, Workspace


def _setup_workspace(db, tmp_path, now: float) -> tuple[Workspace, Agent, Agent]:
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%0", None, now)
    worker = Agent("w1", ws.id, "developer", "claude", "boss", "assign", "processing", "%1", None, now)
    db.add_agent(boss)
    db.add_agent(worker)
    return ws, boss, worker


def test_stop_hook_background_tasks_lifecycle_and_config_flag(db, tmp_path, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    ws, _boss, worker = _setup_workspace(db, tmp_path, now[0])
    monkeypatch.setattr(agents, "snapshot_turn", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "warn_predicted_conflicts", lambda *a, **k: None)

    # 1. Payload with no background_tasks key behaves as before (blocks with reminder).
    out = agents.handle_hook(db, worker.id, "stop", {})
    assert out is not None and out["decision"] == "block" and "report_result" in out["reason"]
    assert db.get_agent_wait(worker.id) is None
    assert db.get_wait_metrics(worker.id).reminders_bg_empty == 1

    # 2. Stop with running background_tasks sets agent_waits (including job_id) and doesn't block.
    bg_payload = {
        "background_tasks": [
            {
                "id": "bg1",
                "type": "shell",
                "status": "running",
                "description": "full test suite",
                "command": "pytest -q",
                "job_id": "job-42",
            },
            {"id": "bg2", "type": "monitor", "status": "pending", "description": "build watcher", "command": "make all"},
        ]
    }
    assert agents.handle_hook(db, worker.id, "stop", bg_payload) is None
    assert db.get_agent(worker.id).status == "waiting"
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "waiting"
    wait = db.get_agent_wait(worker.id)
    assert wait is not None and wait.kind == "background"
    assert wait.task_ids == ["bg1", "bg2"] and wait.task_types == ["shell", "monitor"]
    assert "full test suite" in wait.description and wait.command == "pytest -q"
    assert wait.job_id == "job-42"

    # 3. Next Stop with an empty background_tasks list clears the wait and blocks with reminder.
    now[0] += 120.0
    out2 = agents.handle_hook(db, worker.id, "stop", {"background_tasks": []})
    assert out2 is not None and out2["decision"] == "block" and "report_result" in out2["reason"]
    assert db.get_agent_wait(worker.id) is None
    metrics = db.get_wait_metrics(worker.id)
    assert metrics.wait_spells == 1 and metrics.wait_seconds == 120.0
    assert metrics.reminders_bg_empty == 2 and metrics.reminders_bg_nonempty == 0

    # 4. With waiting_state=False, Stop with running background_tasks blocks as before.
    config.set_local(ws.repo_root, "waiting_state", False)
    out3 = agents.handle_hook(db, worker.id, "stop", bg_payload)
    assert out3 is not None and out3["decision"] == "block" and "report_result" in out3["reason"]
    assert db.get_agent_wait(worker.id) is None
    assert db.get_wait_metrics(worker.id).reminders_bg_nonempty == 1


def test_agent_state_transitions_and_stall_safety_net(db, tmp_path, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    monkeypatch.setattr(mcp_server.time, "time", lambda: now[0])
    ws, boss, worker = _setup_workspace(db, tmp_path, now[0])
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
    monkeypatch.setattr(agents, "same_server", lambda *a, **k: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *a, **k: True)
    monkeypatch.setattr(agents, "pane_owners", lambda *a, **k: {"%0": "boss", "%1": "w1"})
    monkeypatch.setattr(agents, "command_running", lambda *a, **k: False)

    transcript = tmp_path / "w1.jsonl"
    transcript.write_text('{"type":"text"}\n')
    os.utime(transcript, (now[0], now[0]))
    db.update_agent(worker.id, transcript_path=str(transcript))

    # 1. "working": processing with recent transcript activity.
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "working"
    assert mcp_server._stall_indicator(db, db.get_agent(worker.id)) == ""

    # 2. "waiting": quiet for 20 min (> 3 min stall threshold), but waiting on a background task.
    db.set_background_wait(worker.id, description="pytest", command="pytest -q", now=now[0])
    db.set_status(worker.id, "waiting")
    now[0] += 20 * 60.0
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "waiting"
    assert mcp_server._stall_indicator(db, db.get_agent(worker.id)) == ""
    assert cull.note_stuck(db, now[0], {"%1": True}) == []
    assert cull.note_idle_unreported(db, now[0], {"%1": True}) == []
    assert db.pending_count(boss.id) == 0

    # At 60 min (wait_ceiling_minutes), sends a single safety-net note to parent once.
    now[0] += 41 * 60.0
    ind = mcp_server._stall_indicator(db, db.get_agent(worker.id))
    assert "still waiting on pytest for 61 min" in ind
    msg = db.pop_pending(boss.id)
    assert msg is not None and "still waiting on pytest for 61 min" in msg.body
    assert db.get_wait_metrics(worker.id).ceiling_hits == 1
    assert agents.check_wait_ceilings(db, now=now[0]) == [f"worker {worker.id}: still waiting on pytest for 61 min"]
    assert db.pop_pending(boss.id) is None

    # With waiting_state=False, agent_state ignores the wait record and reports "stuck" when processing & quiet.
    config.set_local(ws.repo_root, "waiting_state", False)
    db.set_status(worker.id, "processing")
    db.update_agent(worker.id, status_since=now[0] - 600.0)
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "stuck"
    assert "no progress for 10 min" in mcp_server._stall_indicator(db, db.get_agent(worker.id))
    config.set_local(ws.repo_root, "waiting_state", True)
    db.clear_agent_wait(worker.id, now=now[0])

    # 3. "blocked": waiting on plan approval or a permission prompt.
    db.update_agent(worker.id, plan_state="proposed", status="idle")
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "blocked"
    db.update_agent(worker.id, plan_state=None, status="waiting")
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "blocked"

    # 4. "stuck": idle without reporting and no wait or running command.
    db.update_agent(worker.id, status="idle", status_since=now[0] - 400.0)
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "stuck"

    # 5. "done": reported result (or status == "done").
    db.set_result(worker.id, "all tests pass")
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "done"


def test_scheduler_load_distinguishes_background_pid_and_time_file_waits(db, tmp_path, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    ws, _boss, worker = _setup_workspace(db, tmp_path, now[0])

    # 1. Background-shell wait counts as load.
    db.set_background_wait(worker.id, description="pytest", command="pytest -q", now=now[0])
    db.set_status(worker.id, "waiting")
    assert fair_share.running(db) == {"boss": 1}
    assert tasks.load_counts(db)[0] == 1
    assert [a.id for a in policy.worker_agents(db, ws.repo_root)] == ["w1"]
    db.clear_agent_wait(worker.id, now=now[0])

    # 2. Declared pid wait counts as load.
    autopilot.wait_on(db, worker.id, pid=1234, note="local compile")
    assert agents.agent_state(db, db.get_agent(worker.id), now=now[0]) == "waiting"
    assert fair_share.running(db) == {"boss": 1}
    assert tasks.load_counts(db)[0] == 1
    assert [a.id for a in policy.worker_agents(db, ws.repo_root)] == ["w1"]
    db.clear_agent_wait(worker.id, now=now[0])

    # 3. Declared wait on until or path does NOT count as load.
    done_file = tmp_path / "build.done"
    autopilot.wait_on(db, worker.id, until=now[0] + 60.0, path=str(done_file), note="artifact upload")
    assert fair_share.running(db) == {}
    assert tasks.load_counts(db)[0] == 0
    assert policy.worker_agents(db, ws.repo_root) == []


def test_waiting_display_and_cli_stats(db, tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(agents.time, "time", lambda: now)
    monkeypatch.setattr(mcp_server.time, "time", lambda: now)
    ws, _boss, worker = _setup_workspace(db, tmp_path, now - 420.0)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")

    db.set_background_wait(worker.id, description="pytest", command="pytest -q", now=now - 420.0)
    db.set_status(worker.id, "waiting")

    # MCP list_agents, view.agent_entry, and supervisor_state._row_state display "waiting on pytest (7 min)".
    listed = mcp_server.list_agents()
    assert "waiting on pytest (7 min)" in listed
    entry = view.agent_entry(db, db.get_agent(worker.id), now=now, alive=True, read_screen=False)
    assert entry.get("waiting_on") == "waiting on pytest (7 min)"
    assert supervisor_state._row_state(db.get_agent(worker.id), db) == "waiting on pytest (7 min)"

    # CLI `brindle status`, `brindle ls`, `brindle stats`, and `brindle history --stats`.
    monkeypatch.chdir(ws.path)
    monkeypatch.setattr("brindle.git.status", lambda path, base: type("S", (), {
        "branch": "main", "base": "main", "ahead": 0, "behind": 0, "unpushed": 0, "dirty_files": []
    })())
    monkeypatch.setattr("brindle.git.main_repo_root", lambda cwd: ws.repo_root)
    st_res = CliRunner().invoke(app, ["status", ws.id])
    assert st_res.exit_code == 0 and "waiting on pytest (7 min)" in st_res.output
    ls_res = CliRunner().invoke(app, ["ls"])
    assert ls_res.exit_code == 0 and "waiting on pytest (7 min)" in ls_res.output

    db.clear_agent_wait(worker.id, now=now)
    db.record_wait_reminder(worker.id, bg_nonempty=False, now=now)
    db.record_stall_alert(worker.id, now=now)
    stats_res = CliRunner().invoke(app, ["stats", "--days", "7", "--baseline-days", "14"])
    assert stats_res.exit_code == 0
    assert "w1" in stats_res.output and "wait_spells=1" in stats_res.output and "baseline (14d prior" in stats_res.output
    hist_res = CliRunner().invoke(app, ["history", "--stats"])
    assert hist_res.exit_code == 0 and "stall_alerts=1" in hist_res.output
