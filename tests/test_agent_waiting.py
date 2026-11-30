from __future__ import annotations

import json
import os
import time

import pytest
from typer.testing import CliRunner

from brindle import agents, autopilot, config, cull, fair_share, mcp_server, permissions, policy, supervisor_state, tasks, view
from brindle.cli import app
from brindle.db import Agent, Workspace


@pytest.mark.parametrize("file_first", [True, False])
def test_declared_and_background_waits_complete_independently(db, tmp_path, monkeypatch, file_first):
    _, _, worker = _setup_workspace(db, tmp_path, time.time())
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: False)
    artifact = tmp_path / "artifact"
    autopilot.wait_on(db, worker.id, path=str(artifact))
    agents._stop_decision(db, worker, {"background_tasks": [{"type": "shell"}]})

    if file_first:
        artifact.touch()
        autopilot.usage_sweep(db)
        assert db.pending_count(worker.id) == 1
        assert db.get_agent_wait(worker.id).kind == "background"
        assert db.get_agent(worker.id).status == "waiting"
        assert agents._stop_decision(db, db.get_agent(worker.id), {"background_tasks": []}) is not None
        assert db.pending_count(worker.id) == 0
    else:
        assert agents._stop_decision(db, db.get_agent(worker.id), {"background_tasks": []}) is None
        assert db.get_agent_wait(worker.id).kind == "declared"
        assert db.pending_count(worker.id) == 0
        artifact.touch()
        autopilot.usage_sweep(db)
        assert db.pending_count(worker.id) == 1
    assert db.get_agent_wait(worker.id) is None
    assert db.get_wait_metrics(worker.id).wait_spells == 2


@pytest.mark.parametrize("channel", [
    "hook",
    None,
    pytest.param("prompt", marks=pytest.mark.variant("A hook handback uses the prompt channel instead of NULL")),
    "codex-no-row",
    "claude-subagent",
])
def test_permission_prompt_routes_during_background_wait(db, tmp_path, monkeypatch, channel):
    now = time.time()
    _, boss, worker = _setup_workspace(db, tmp_path, now)
    db.set_background_wait(worker.id, "tests")
    db.set_status(worker.id, "waiting")
    if channel == "codex-no-row":
        db.update_agent(worker.id, provider="codex")
        pane = ("Would you like to run the following command?\n\n  $ make\n\n"
                "› 1. Yes, proceed\n  2. No, cancel\n\nPress enter to confirm or esc to cancel")
        assert db.permission_requests_of(worker.id) == []
    else:
        request = permissions.Request("claude", "bash", "Bash", command="make")
        if channel == "claude-subagent":
            db.add_permission_request(worker.id, "sub-call",
                                      json.dumps({**request.to_dict(), "subagent": "child"}),
                                      "Ask first", channel="answered")
            db.update_permission_request(worker.id, "sub-call", answer="allow")
        else:
            db.add_permission_request(worker.id, "call", json.dumps(request.to_dict()), "Ask first", channel=channel)
        pane = "" if channel == "hook" else "Bash command\nmake\nDo you want to proceed?"
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
    monkeypatch.setattr(agents, "pane_owners", lambda *a, **k: {"%1": worker.id})
    screen = [pane]
    monkeypatch.setattr(cull.tmux, "capture", lambda *a, **k: screen[0])
    sent = []
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **kw: sent.append((to, body)))
    monkeypatch.setattr(agents, "_send_message", lambda db, to, body, sender: sent.append((to.id, body)))
    cull.note_stuck(db, now, {"%0": True, "%1": True})
    [(recipient, body)] = sent
    assert recipient == boss.id and "make" in body
    assert agents.agent_state(db, db.get_agent(worker.id)) == "blocked"
    assert "waiting_on" not in view.agent_entry(db, db.get_agent(worker.id), now=now, alive=True, read_screen=False)
    if channel in (None, "prompt"):
        db.update_permission_request(worker.id, "call", channel="answered", answer="allow")
        # An identical permission can follow with no intervening pane read.
        assert agents.agent_state(db, db.get_agent(worker.id)) == "blocked"
        cull.note_stuck(db, now, {"%0": True, "%1": True})
        assert len(sent) == 2
    if channel != "hook":
        screen[0] = ""
        assert agents.agent_state(db, db.get_agent(worker.id)) == "waiting"


def test_stop_delivers_supervisor_message_before_yielding_for_wait(db, tmp_path, monkeypatch):
    from brindle import wake

    _, boss, worker = _setup_workspace(db, tmp_path, time.time())
    monkeypatch.setattr(wake, "enabled", lambda a: False)
    monkeypatch.setattr(agents, "snapshot_turn", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "warn_predicted_conflicts", lambda *a, **k: None)
    message = "Change direction and inspect the test failures."
    db.enqueue(worker.id, message, boss.id)
    payload = {"background_tasks": [{"type": "shell"}]}

    decision = agents.handle_hook(db, worker.id, "stop", payload)

    assert decision == {"decision": "block", "reason": message}
    assert db.pending_count(worker.id) == 0
    assert db.get_agent(worker.id).status == "processing"
    assert db.get_agent_wait(worker.id).kind == "background"


def test_wait_on_keeps_large_finite_deadline(db, tmp_path):
    _, _, worker = _setup_workspace(db, tmp_path, time.time())
    autopilot.wait_on(db, worker.id, until=1e20)
    assert db.get_agent_wait(worker.id).until == 1e20
    assert autopilot.usage_sweep(db) == []
    assert db.pending_count(worker.id) == 0


def test_sweep_skips_long_command_and_silence_during_active_wait(db, tmp_path, monkeypatch):
    now = time.time()
    _, _, worker = _setup_workspace(db, tmp_path, now - 2500)
    screen = "⏺ Bash(make)\n  ⎿  Running… (41m 9s · esc to interrupt)\n"
    monkeypatch.setattr(cull.tmux, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(cull.tmux, "window_activity", lambda *a, **k: now - 2500)
    panes = cull.tmux.PaneSnapshot(cull.tmux.current_server())
    panes.update({"%0": True, "%1": True})
    monkeypatch.setattr(cull.tmux, "list_panes", lambda *a, **k: panes)
    monkeypatch.setattr(cull.procs, "table", lambda: {})
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
    sent = []
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **kw: sent.append(body))
    db.set_background_wait(worker.id, "tests", now=now - 2400)
    cull.sweep(db, now=now)
    assert not any("inside one command" in body or "shown nothing new" in body for body in sent)
    db.clear_agent_wait(worker.id, now=now)
    cull.sweep(db, now=now)
    assert any("inside one command" in body for body in sent)
    assert any("shown nothing new" in body for body in sent)


def test_rollback_keeps_legacy_wakes_and_scheduler_load(db, tmp_path):
    now = time.time()
    ws, _, worker = _setup_workspace(db, tmp_path, now)
    artifact = tmp_path / "artifact"
    autopilot.wait_on(db, worker.id, path=str(artifact))
    config.set_local(ws.repo_root, "waiting_state", False)
    artifact.touch()
    autopilot.usage_sweep(db, now=now)
    assert db.pending_count(worker.id) == 0
    assert db.get_agent_wait(worker.id) is not None
    db.set_result(worker.id, "reported")
    db.update_agent(worker.id, status="processing", dismissed_at=None)
    assert fair_share.running(db) == {"boss": 1}
    assert tasks.load_counts(db)[0] == 1
    assert [a.id for a in policy.worker_agents(db, ws.repo_root)] == [worker.id]


def test_wait_metrics_use_event_windows(db, tmp_path):
    from brindle import history

    now = time.time()
    day = 86400
    _, _, worker = _setup_workspace(db, tmp_path, now - 3 * day)
    db.record_wait_reminder(worker.id, bg_nonempty=False, now=now - 1.5 * day)
    assert "bg_empty=1, bg_nonempty=0" in history.wait_stats_summary(db, days=1, baseline_days=1, now=now)
    db.record_wait_reminder(worker.id, bg_nonempty=True, now=now)
    recent, baseline = history.wait_stats_summary(db, days=1, baseline_days=1, now=now).splitlines()[-2:]
    assert "reminders=1 (bg_empty=0, bg_nonempty=1)" in recent
    assert "reminders=1 (bg_empty=1, bg_nonempty=0)" in baseline
    shorter = history.wait_stats_summary(db, days=1.25, baseline_days=0.75, now=now).splitlines()[-1]
    assert "reminders=1 (bg_empty=1, bg_nonempty=0)" in shorter


def test_reminder_and_stall_metrics_track_actual_events(db, tmp_path, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    _, boss, worker = _setup_workspace(db, tmp_path, now[0])
    monkeypatch.setenv("BRINDLE_AGENT_ID", boss.id)
    payload = {"background_tasks": [{"type": "shell", "status": "completed"}]}
    assert agents._stop_decision(db, worker, payload)
    db.update_agent(worker.id, mode="review")
    assert agents._stop_decision(db, db.get_agent(worker.id), payload)
    transcript = tmp_path / "worker.jsonl"
    transcript.write_text('{"type":"text"}\n')
    os.utime(transcript, (now[0], now[0]))
    db.update_agent(worker.id, mode="assign", transcript_path=str(transcript))
    now[0] += 240
    mcp_server.list_agents()
    mcp_server.list_agents()
    metrics = db.get_wait_metrics(worker.id)
    assert (metrics.reminders_bg_empty, metrics.reminders_bg_nonempty, metrics.stall_alerts) == (0, 1, 1)
    os.utime(transcript, (now[0], now[0]))
    now[0] += 240
    mcp_server.list_agents()
    assert db.get_wait_metrics(worker.id).stall_alerts == 2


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


@pytest.mark.xfail(strict=True, reason="task 4")
def test_job_wait_links_and_resolves_independently_of_other_owned_jobs(tmp_path):
    import sqlite3
    from brindle import jobs
    from brindle.db import DB

    db_file = tmp_path / "legacy_waits.db"
    raw = sqlite3.connect(db_file)
    raw.executescript(
        """
        CREATE TABLE agent_waits (
            agent_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            description TEXT NOT NULL,
            command TEXT,
            task_ids TEXT,
            task_types TEXT,
            output_path TEXT,
            pid INTEGER,
            until_ts REAL,
            path TEXT,
            since REAL NOT NULL,
            last_cpu REAL,
            last_size INTEGER,
            last_mtime REAL,
            last_progress_at REAL NOT NULL,
            last_output_at REAL NOT NULL,
            exited_at REAL,
            checked_at REAL,
            alerted_at REAL
        );
        INSERT INTO agent_waits (
            agent_id, kind, description, command, since, last_progress_at, last_output_at
        ) VALUES ('w1', 'background', 'legacy pytest', 'pytest -q', 50.0, 50.0, 50.0);
        """
    )
    raw.commit()
    raw.close()

    now = time.time()
    migrated = DB(str(db_file))
    try:
        ws, _boss, worker = _setup_workspace(migrated, tmp_path, now)
        legacy_wait = migrated.get_agent_wait(worker.id)
        assert legacy_wait is not None and legacy_wait.kind == "background" and legacy_wait.job_id is None
        migrated.clear_agent_wait(worker.id, now=now)

        job1 = jobs.add_job(
            migrated,
            jobs.Job(
                id="job-wait-1",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root=str(tmp_path),
                request_key="req-wait-1",
                command_key="job:v1:w1",
                command_display="pytest tests/test_one.py -q",
                cwd=".",
                created_at=now,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
            ),
        )
        job2 = jobs.add_job(
            migrated,
            jobs.Job(
                id="job-wait-2",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root=str(tmp_path),
                request_key="req-wait-2",
                command_key="job:v1:w2",
                command_display="pytest tests/test_two.py -q",
                cwd=".",
                created_at=now + 1.0,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
            ),
        )
        assert [j.id for j in jobs.list_jobs(
            migrated,
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            lifecycles=[jobs.JobLifecycle.RUNNING.value],
        )] == [job1.id, job2.id]

        # A referenced job row cannot be deleted while an agent_waits row links to it.
        migrated.set_background_wait(worker.id, "linked", job_id=job1.id, now=now)
        assert not jobs.delete_unreferenced_job(migrated, job1.id)
        with pytest.raises(sqlite3.IntegrityError):
            with migrated.tx() as c:
                c.execute("DELETE FROM jobs WHERE id=?", (job1.id,))
        migrated.clear_agent_wait(worker.id, now=now)

        _, active_wait = jobs.wait_for_job(migrated, worker.id, job1.id, now=now)
        assert active_wait is not None and active_wait.kind == "job" and active_wait.job_id == job1.id
        assert not jobs.resolve_job_wait(migrated, job2.id, now=now + 10.0)
        assert migrated.get_agent_wait(worker.id, kind="job") is not None
    finally:
        migrated.conn.close()
