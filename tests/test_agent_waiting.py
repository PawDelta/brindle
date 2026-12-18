from __future__ import annotations

import json
import os
import time
from dataclasses import replace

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


@pytest.mark.parametrize("finished", [
    pytest.param([], id="empty", marks=pytest.mark.variant("An empty registry clears the last active wait")),
    pytest.param([{"status": "cancelled"}, {"status": "error"}, {"status": "timeout"}],
                 id="terminal", marks=pytest.mark.variant("Terminal entries release a wait before the registry empties")),
])
def test_stop_hook_background_tasks_lifecycle_and_config_flag(db, tmp_path, monkeypatch, finished):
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
    from brindle import jobs

    jobs.add_job(
        db,
        jobs.Job(
            id="job-42",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=ws.repo_root,
            request_key="bg1",
            command_key="job:v1:bg1",
            command_display="pytest -q",
            cwd=".",
            created_at=now[0],
            lifecycle=jobs.JobLifecycle.RUNNING.value,
        ),
    )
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

    # 3. Next Stop without active tasks clears the wait and blocks with reminder.
    now[0] += 120.0
    out2 = agents.handle_hook(db, worker.id, "stop", {"background_tasks": finished})
    assert out2 is not None and out2["decision"] == "block" and "report_result" in out2["reason"]
    assert db.get_agent_wait(worker.id) is None
    metrics = db.get_wait_metrics(worker.id)
    assert metrics.wait_spells == 1 and metrics.wait_seconds == 120.0
    assert (metrics.reminders_bg_empty, metrics.reminders_bg_nonempty) == ((1, 1) if finished else (2, 0))

    # 4. With waiting_state=False, Stop with running background_tasks blocks as before.
    config.set_local(ws.repo_root, "waiting_state", False)
    out3 = agents.handle_hook(db, worker.id, "stop", bg_payload)
    assert out3 is not None and out3["decision"] == "block" and "report_result" in out3["reason"]
    assert db.get_agent_wait(worker.id) is None
    assert db.get_wait_metrics(worker.id).reminders_bg_nonempty == metrics.reminders_bg_nonempty + 1


@pytest.mark.variant("Only a late stop must close its child while leaving the relaunched parent untouched")
def test_old_subagent_finishes_without_changing_current_session(db, tmp_path):
    _, _, worker = _setup_workspace(db, tmp_path, time.time())
    db.start_native_subagent("old-child", worker.id, "Explore")
    db.update_agent(worker.id, session_ref="current")
    db.set_background_wait(worker.id, "new work")
    agents.handle_hook(db, worker.id, "subagent-stop", {
        "agent_id": "old-child", "session_id": "old", "background_tasks": [],
    })
    assert db.native_subagents(worker.id)[0].ended_at is not None
    assert db.get_agent(worker.id).session_ref == "current"
    assert db.get_agent_wait(worker.id) is not None


@pytest.mark.parametrize("channel", [
    pytest.param(None, marks=pytest.mark.variant("Without an approval the final task must publish idle")),
    pytest.param("hook", marks=pytest.mark.variant("A pending tool hook still blocks idle delivery")),
    pytest.param("supervisor", marks=pytest.mark.variant("A supervisor approval also holds the worker")),
])
def test_pidless_background_tasks_lifecycle_uses_parent_registry(db, tmp_path, monkeypatch, channel):
    from brindle import bus

    now = time.time()
    _, boss, worker = _setup_workspace(db, tmp_path, now)
    monkeypatch.setattr(agents, "snapshot_turn", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "warn_predicted_conflicts", lambda *a, **k: None)
    shell = {"id": "task-001", "type": "shell", "status": "running",
             "description": "Run tests", "command": "pytest -q"}
    common = {"session_id": "abc123", "cwd": str(tmp_path), "permission_mode": "default",
              "transcript_path": str(tmp_path / "abc123.jsonl"), "stop_hook_active": False}
    agents.handle_hook(db, worker.id, "stop", {
        **common, "hook_event_name": "Stop", "last_assistant_message": "Waiting for tests",
        "background_tasks": [shell], "session_crons": [],
    })
    assert db.get_agent_wait(worker.id).pid is None
    subagent_stop = {**common, "hook_event_name": "SubagentStop", "agent_id": "def456",
                     "agent_type": "Explore", "last_assistant_message": "Done",
                     "agent_transcript_path": str(tmp_path / "agent-def456.jsonl")}
    agents.handle_hook(db, worker.id, "subagent-stop", subagent_stop)
    agents.handle_hook(db, worker.id, "subagent-stop", {
        **subagent_stop, "session_id": "older-session", "background_tasks": [], "session_crons": [],
    })
    agents.handle_hook(db, worker.id, "subagent-stop", {
        **subagent_stop, "background_tasks": [shell], "session_crons": [],
    })
    assert db.get_agent_wait(worker.id).task_ids == [shell["id"]]
    if channel:
        db.add_permission_request(worker.id, "call", "{}", "Ask first", channel=channel)
    agents.handle_hook(db, worker.id, "subagent-stop", {
        **subagent_stop, "background_tasks": [], "session_crons": [],
    })
    assert db.get_agent_wait(worker.id) is None
    expected = "waiting" if channel else "idle"
    assert db.get_agent(worker.id).status == expected
    assert [e["payload"]["status"] for e in bus.tail(db, kinds=("agent.status",))
            if e["agent_id"] == worker.id][-1:] == [expected]
    assert agents.check_wait_ceilings(db, now=now + 61 * 60) == []
    assert db.pending_count(boss.id) == 0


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
    assert agents.check_wait_ceilings(db, now=now[0]) == [
        f"worker {worker.id}: still waiting on pytest for 61 min (target unknown)"]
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


@pytest.mark.parametrize("target, expected", [
    pytest.param("command", "still waiting on suite for 61 min (target alive)",
                 marks=pytest.mark.variant("A background wait with no pid is alive while its command runs")),
    pytest.param("pid", "still waiting on suite for 61 min (target alive)",
                 marks=pytest.mark.variant("A declared wait on a running pid is not unknown or exited")),
    ("file", "wait on suite ended after 61 min (target exited)"),
])
def test_stale_wait_alert_names_target_state(db, tmp_path, monkeypatch, target, expected):
    now = 1_000_000.0
    monkeypatch.setattr(agents.time, "time", lambda: now)
    _, _, worker = _setup_workspace(db, tmp_path, now)
    monkeypatch.setattr("brindle.procs.alive", lambda pid: True)
    monkeypatch.setattr(agents, "command_running", lambda *a, **k: target == "command")
    if target == "command":
        db.set_background_wait(worker.id, "suite", now=now)
    else:
        artifact = tmp_path / "done"
        autopilot.wait_on(db, worker.id, note="suite", pid=4242 if target == "pid" else None,
                          path=str(artifact) if target == "file" else None)
        if target == "file":
            artifact.touch()
    db.set_status(worker.id, "waiting")
    assert agents.check_wait_ceilings(db, now=now + 61 * 60) == [f"worker {worker.id}: {expected}"]


def test_stale_wait_exited_background_pid_is_cleared(db, tmp_path, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(agents.time, "time", lambda: now)
    _, boss, worker = _setup_workspace(db, tmp_path, now)
    monkeypatch.setattr("brindle.procs.alive", lambda pid: False)
    db.set_background_wait(worker.id, "suite", task_ids=["b1"], pid=4242, now=now)
    db.set_status(worker.id, "waiting")
    assert agents.check_wait_ceilings(db, now=now + 61 * 60) == []
    assert db.get_agent_wait(worker.id) is None
    assert db.get_agent(worker.id).status == "idle"
    assert db.pending_count(boss.id) == 0


@pytest.mark.variant("A PID from an earlier Stop must not clear a different live task")
def test_replaced_background_pid_does_not_clear_new_wait(db, tmp_path, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(agents.time, "time", lambda: now)
    _, _, worker = _setup_workspace(db, tmp_path, now)
    monkeypatch.setattr(agents, "snapshot_turn", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "warn_predicted_conflicts", lambda *a, **k: None)
    monkeypatch.setattr("brindle.procs.alive", lambda pid: False)

    agents.handle_hook(db, worker.id, "stop", {
        "background_tasks": [{"id": "old", "type": "shell", "pid": 4242}],
    })
    agents.handle_hook(db, worker.id, "stop", {
        "background_tasks": [{"id": "new", "type": "shell", "status": "running"}],
    })
    agents.check_wait_ceilings(db, now=now + 61 * 60)
    wait = db.get_agent_wait(worker.id)
    assert wait is not None and wait.task_ids == ["new"] and wait.pid is None


@pytest.mark.parametrize("event, payload, ends", [
    pytest.param("prompt-submit", {"prompt": "stop that run"}, True, marks=pytest.mark.variant(
        "bug report: a worker told to stop its run kept alerting; its next prompt must end the wait")),
    # A background subagent's tool call is the waited-on work itself.
    ("pre-tool", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "agent_id": "child"}, False),
])
def test_stale_wait_ends_at_the_workers_next_step(db, tmp_path, event, payload, ends):
    now = time.time()
    _, boss, worker = _setup_workspace(db, tmp_path, now)
    db.set_background_wait(worker.id, "suite", now=now)
    db.set_status(worker.id, "waiting")
    agents.handle_hook(db, worker.id, event, payload)
    assert (db.get_agent_wait(worker.id) is None) == ends
    assert agents.agent_state(db, db.get_agent(worker.id)) == ("working" if ends else "waiting")


def test_stale_wait_clock_and_alert_carry_over_for_a_task_still_running(db, tmp_path, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    monkeypatch.setattr(agents, "command_running", lambda *a, **k: False)
    _, boss, worker = _setup_workspace(db, tmp_path, now[0])

    def woken_then_stops(task_id, minutes):
        now[0] = 1_000_000.0 + minutes * 60
        agents.handle_hook(db, worker.id, "pre-tool", {"tool_name": "Read", "tool_input": {"file_path": "x"}})
        agents._stop_decision(db, db.get_agent(worker.id),
                              {"background_tasks": [{"id": task_id, "type": "shell"}]})

    woken_then_stops("b1", 0)
    woken_then_stops("b1", 30)
    now[0] = 1_000_000.0 + 61 * 60
    agents.check_wait_ceilings(db, now=now[0])
    assert "for 61 min" in db.pop_pending(boss.id).body
    woken_then_stops("b1", 62)
    agents.check_wait_ceilings(db, now=1_000_000.0 + 130 * 60)
    assert db.pop_pending(boss.id) is None   # told once about this task
    woken_then_stops("b2", 140)
    assert db.get_agent_wait(worker.id).since == now[0]
    # b1's whole wait is counted once, from its first Stop until b2 replaced it.
    metrics = db.get_wait_metrics(worker.id)
    assert (metrics.wait_spells, metrics.wait_seconds) == (1, 140 * 60)


@pytest.mark.variant("A paused worker's wait row still reads as waiting, though nothing runs")
def test_stale_wait_of_paused_worker_is_not_alerted(db, tmp_path):
    now = 1_000_000.0
    _, boss, worker = _setup_workspace(db, tmp_path, now)
    db.set_background_wait(worker.id, "suite", now=now)
    db.set_status(worker.id, "paused")
    assert agents.check_wait_ceilings(db, now=now + 61 * 60) == []
    assert db.pending_count(boss.id) == 0


@pytest.mark.parametrize("restart_boot", [
    pytest.param("upgrade", id="boot_waits_upgrade", marks=pytest.mark.variant(
        "A reboot during upgrade leaves existing waits without a previous boot marker")),
    pytest.param("local-boot", marks=pytest.mark.variant(
        "Windows cannot distinguish a reboot from a daemon restart")),
    pytest.param("first-boot-id", id="same-boot", marks=pytest.mark.variant(
        "A same-boot daemon restart must preserve elapsed wait time and allow an overdue alert")),
    pytest.param("second-boot-id", id="changed-boot",
                 marks=pytest.mark.variant("a confirmed reboot still resets the wait clock")),
])
def test_stale_wait_clock_after_daemon_restart(db, tmp_path, monkeypatch, restart_boot):
    from brindle.daemon import lifecycle

    now = [1_000_000.0]
    boot = ["first-boot-id"]
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    monkeypatch.setattr(lifecycle.spawn, "boot_id", lambda: boot[0])
    monkeypatch.setattr(agents, "command_running", lambda *a, **k: False)
    _, _, worker = _setup_workspace(db, tmp_path, now[0])
    if restart_boot != "upgrade":
        lifecycle._recover_jobs()
    started = now[0]
    autopilot.wait_on(db, worker.id, note="suite", path=str(tmp_path / "done"))
    db.set_background_wait(worker.id, "run", now=started)

    now[0] += 500 * 60
    boot[0] = restart_boot
    lifecycle._recover_jobs()
    expected_since = started if restart_boot == "first-boot-id" else now[0]
    assert db.get_agent_wait(worker.id).since == expected_since
    db.clear_agent_wait(worker.id, kind="background")
    assert db.get_agent_wait(worker.id).since == expected_since
    assert bool(agents.check_wait_ceilings(db, now=now[0] + 59 * 60)) == (
        restart_boot == "first-boot-id"
    )


@pytest.mark.parametrize("target, preserved", [
    pytest.param("missing_file", True, marks=pytest.mark.variant(
        "A pending file condition must survive relaunch without a deadline or PID")),
    pytest.param("future_time", True, marks=pytest.mark.variant(
        "A future deadline must survive even when no file condition was declared")),
    ("elapsed_time", False),
    pytest.param("pid", False, marks=pytest.mark.variant(
        "An apparently live PID must produce a notice even without a caller prompt")),
])
def test_declared_wait_on_relaunch(db, tmp_path, monkeypatch, target, preserved):
    now = [1_000_000.0]
    relaunched_at = now[0] + 500 * 60
    monkeypatch.setattr(agents.time, "time", lambda: now[0])
    monkeypatch.setattr("brindle.procs.alive", lambda pid: True)
    ws, _, worker = _setup_workspace(db, tmp_path, now[0])
    monkeypatch.setattr(agents, "_open_window", lambda *a, **k: "@9")
    artifact = tmp_path / "done"
    conditions = {
        "missing_file": {"path": str(artifact)},
        "future_time": {"until": relaunched_at + 60},
        "elapsed_time": {"until": relaunched_at},
        "pid": {"pid": 4242},
    }
    autopilot.wait_on(db, worker.id, note="artifact", **conditions[target])
    db.set_background_wait(worker.id, "suite", now=now[0])
    db.update_agent(worker.id, headless=1, status="paused", tmux_window="")
    now[0] = relaunched_at
    prompt = None if target == "pid" else "Continue the task."
    agents._launch(db, db.get_agent(worker.id), ws, prompt=prompt, resume="sid-1", watch_pane=False)

    assert db.get_agent_wait(worker.id, kind="background") is None
    wait = db.get_agent_wait(worker.id)
    delivered = db.pop_pending(worker.id).body
    if prompt is not None:
        assert prompt in delivered
    if preserved:
        assert wait is not None and wait.kind == "declared" and wait.since == relaunched_at
        for field, value in conditions[target].items():
            assert getattr(wait, field) == value
        assert delivered == prompt
    else:
        assert wait is None
        assert "artifact" in delivered
        assert str(next(iter(conditions[target].values()))) in delivered


@pytest.mark.parametrize("provider", [
    pytest.param("claude", marks=pytest.mark.variant("An AI worker still needs its notice after a failed launch")),
    pytest.param("shell", marks=pytest.mark.variant(
        "A shell executes every pasted line, so a relaunch notice would become an extra command")),
])
def test_pane_relaunch_delivers_wait_explanation_after_failed_open(db, tmp_path, monkeypatch, provider):
    now = 1_000_000.0
    monkeypatch.setattr(agents.time, "time", lambda: now)
    ws, _, worker = _setup_workspace(db, tmp_path, now)
    artifact = tmp_path / "done"
    autopilot.wait_on(db, worker.id, note="artifact", path=str(artifact))
    artifact.touch()
    db.update_agent(worker.id, status="paused", tmux_window="", provider=provider)
    commands = []
    monkeypatch.setattr(agents.tmux, "paste", lambda target, text: commands.extend(text.splitlines()))
    monkeypatch.setattr("brindle.prompt_answer.finish_launch", lambda *a: True)
    monkeypatch.setattr(agents, "_detach", lambda *a: None)
    monkeypatch.setattr(agents, "is_alive", lambda agent: False)

    def fail_open(*args, **kwargs):
        autopilot.usage_sweep(db, now=now)
        raise agents.tmux.TmuxError("pane could not open")

    def launch():
        agents._launch(db, db.get_agent(worker.id), ws, prompt="make check",
                       resume="sid-1", watch_pane=False)

    monkeypatch.setattr(agents, "_open_window", fail_open)
    with pytest.raises(agents.tmux.TmuxError):
        launch()
    assert db.pending_count(worker.id) == 0

    opened = []

    def open_window(db, agent, workspace, label, argv, watch_pane, **kwargs):
        opened.extend(argv)
        return "@9"

    monkeypatch.setattr(agents, "_open_window", open_window)
    launch()
    if provider == "shell":
        assert commands == ["make check"]
        assert db.mark(worker.id, agents.RELAUNCH_WAIT_NOTICE) is None
    else:
        assert any(str(artifact) in arg and "artifact" in arg for arg in opened)
    assert db.get_agent_wait(worker.id, kind="declared") is None


@pytest.mark.variant("An interrupted notice handoff must roll back the queued prompt")
def test_headless_relaunch_queues_wait_notice_once_after_interrupted_handoff(db, tmp_path, monkeypatch):
    import sqlite3

    now = 1_000_000.0
    monkeypatch.setattr(agents.time, "time", lambda: now)
    ws, _, worker = _setup_workspace(db, tmp_path, now)
    autopilot.wait_on(db, worker.id, note="build", pid=4242)
    db.update_agent(worker.id, headless=1, status="paused", tmux_window="")
    monkeypatch.setattr(agents, "_open_window", lambda *a, **k: "@9")

    def launch():
        agents._launch(db, db.get_agent(worker.id), ws, prompt="Continue the task.",
                       resume="sid-1", watch_pane=False)

    db.conn.execute("""
        CREATE TEMP TRIGGER interrupt_notice_handoff BEFORE DELETE ON agent_marks
        WHEN OLD.kind = 'relaunch-wait-notice'
        BEGIN SELECT RAISE(ABORT, 'interrupted handoff'); END
    """)
    with pytest.raises(sqlite3.IntegrityError):
        launch()
    assert db.pending_count(worker.id) == 0
    db.conn.execute("DROP TRIGGER interrupt_notice_handoff")

    launch()
    assert db.pending_count(worker.id) == 1
    assert "4242" in db.pop_pending(worker.id).body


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


def test_legacy_agent_waits_and_command_runs_migrate_with_referential_integrity_and_reopen_deletes(
    tmp_path, monkeypatch
):
    import sqlite3
    from brindle import jobs
    from brindle.db import DB, normalize_background_command

    # 1. Upgrade a 556d508c6-layout database (single-key agent_waits with legacy telemetry
    # columns and no job_id, plus legacy background_command_runs without max_progress_gap_seconds).
    db_file = tmp_path / "legacy_556d508c6.db"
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
            agent_id, kind, description, command, task_ids, task_types, output_path,
            pid, since, last_cpu, last_size, last_mtime, last_progress_at, last_output_at,
            checked_at, alerted_at
        ) VALUES (
            'w1', 'background', 'legacy pytest', 'pytest -q', '["t1"]', '["shell"]',
            '/var/log/pytest.out', 4321, 50.0, 1.25, 2048, 49.0, 48.0, 49.0, 49.5, 49.75
        );
        CREATE TABLE background_command_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_root TEXT NOT NULL,
            norm_command TEXT NOT NULL,
            raw_command TEXT NOT NULL,
            duration_seconds REAL NOT NULL,
            finished_at REAL NOT NULL
        );
        INSERT INTO background_command_runs (repo_root, norm_command, raw_command, duration_seconds, finished_at)
        VALUES ('/repo', 'pytest -q', 'uv run pytest tests/test_one.py -q', 12.0, 100.0);
        """
    )
    raw.commit()
    raw.close()

    now = time.time()
    migrated = DB(str(db_file))
    try:
        ws, _boss, worker = _setup_workspace(migrated, tmp_path, now)
        pks = [r["name"] for r in migrated.conn.execute("PRAGMA table_info(agent_waits)") if r["pk"]]
        assert pks == ["agent_id"]

        legacy_wait = migrated.get_agent_wait(worker.id)
        assert legacy_wait is not None
        assert legacy_wait.kind == "background" and legacy_wait.job_id is None
        assert legacy_wait.output_path == "/var/log/pytest.out" and legacy_wait.pid == 4321
        assert legacy_wait.last_cpu == 1.25 and legacy_wait.last_size == 2048 and legacy_wait.last_mtime == 49.0
        assert legacy_wait.last_progress_at == 48.0 and legacy_wait.last_output_at == 49.0
        assert legacy_wait.checked_at == 49.5 and legacy_wait.alerted_at == 49.75

        assert normalize_background_command("FOO=1 uv run pytest tests/test_one.py -k expr -q") == "pytest -q"
        migrated.record_background_command_run("/repo", "python -m pytest tests/test_two.py -q", 18.0, finished_at=now)
        assert migrated.background_command_durations("/repo", "pytest -q") == [18.0, 12.0]

        owned_key = "job:v1:sample_hash"
        migrated.record_background_command_run(
            "/repo",
            "pytest -q",
            45.0,
            finished_at=now - 100 * 86400,
            norm_command=owned_key,
            max_progress_gap_seconds=15.0,
        )
        migrated.record_background_command_run(
            "/repo",
            "pytest -q",
            60.0,
            finished_at=now,
            norm_command=owned_key,
            max_progress_gap_seconds=20.0,
        )
        assert len(jobs.list_owned_command_runs(migrated, "/repo", owned_key)) == 2
        assert migrated.prune_owned_command_runs(now - 90 * 86400, repo_root="/repo") == 1
        assert len(jobs.list_owned_command_runs(migrated, "/repo", owned_key, since=now - 86400)) == 1

        # Foreign key integrity on agent_waits.job_id REFERENCES jobs(id):
        # direct SQL insert with a dangling job_id is rejected by the FK constraint,
        # while set_background_wait validates ownership and drops unknown job_ids gracefully.
        with pytest.raises(sqlite3.IntegrityError):
            with migrated.tx() as c:
                c.execute(
                    "UPDATE agent_waits SET job_id='missing-job' WHERE agent_id=?",
                    (worker.id,),
                )
        unlinked_bg = migrated.set_background_wait(worker.id, "dangling", job_id="missing-job", now=now)
        assert unlinked_bg.job_id is None

        job1 = jobs.add_job(
            migrated,
            jobs.Job(
                id="job-mig-1",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root=str(tmp_path),
                request_key="req-mig-1",
                command_key="job:v1:m1",
                command_display="pytest tests/test_one.py -q",
                cwd=".",
                created_at=now,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
            ),
        )
        job2 = jobs.add_job(
            migrated,
            jobs.Job(
                id="job-mig-2",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root=str(tmp_path),
                request_key="req-mig-2",
                command_key="job:v1:m2",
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
        updated_j1 = jobs.update_job(migrated, job1.id, pgid=43210)
        assert updated_j1 is not None and updated_j1.pgid == 43210
        background_wait = migrated.get_agent_wait(worker.id)
        with pytest.raises(ValueError):
            jobs.wait_for_job(migrated, worker.id, job1.id, now=now)
        assert migrated.get_agent_wait(worker.id) == background_wait
        inc = jobs.add_job_incident(
            migrated,
            jobs.JobIncident(
                id=0,
                job_id=job1.id,
                generation=1,
                reasons='["stale"]',
                rung=jobs.IncidentRung.OWNER.value,
                opened_at=now + 90.0,
                due_at=now + 90.0,
                recipient_id=worker.id,
                delivery_keys='{"owner": "job-incident:job-mig-1:1:owner"}',
            ),
        )
        assert not inc.is_resolved and inc.reason_list == ("stale",)
        assert inc.delivery_key_map["owner"] == "job-incident:job-mig-1:1:owner"
        assert jobs.get_job_incident(migrated, job1.id, generation=1) == inc
        assert jobs.get_open_job_incident(migrated, job1.id) == inc
        assert [i.id for i in jobs.list_job_incidents(migrated, job_id=job1.id, open_only=True, due_before=now + 100.0)] == [inc.id]
        updated_inc = jobs.update_job_incident(migrated, inc.id, rung=jobs.IncidentRung.SUPERVISOR.value)
        assert updated_inc is not None and updated_inc.rung == "supervisor"
        assert jobs.delete_unreferenced_job(migrated, job2.id)

        linked_bg = migrated.set_background_wait(worker.id, "linked", job_id=job1.id, now=now)
        jobs.update_job(migrated, job1.id, lifecycle=jobs.JobLifecycle.SUCCEEDED.value, finished_at=now + 1)
        assert not jobs.resolve_job_wait(migrated, job1.id, now=now + 1)
        assert migrated.get_agent_wait(worker.id) == linked_bg
        assert not jobs.delete_unreferenced_job(migrated, job1.id)
        with pytest.raises(sqlite3.IntegrityError):
            with migrated.tx() as c:
                c.execute("DELETE FROM jobs WHERE id=?", (job1.id,))
    finally:
        migrated.conn.close()

    # Reopen after migration and verify agent and workspace deletes succeed cleanly
    # (triggers point to agent_waits, never agent_waits_old).
    reopened = DB(str(db_file))
    try:
        reopened.delete_agent("w1")
        assert reopened.get_agent("w1") is None
        assert reopened.get_job("job-mig-1") is None
        reopened.delete_workspace("ws")
        assert reopened.get_workspace("ws") is None
    finally:
        reopened.conn.close()

    # 2. Upgrade a composite-key (agent_id, kind) database that has both a declared
    # and a background wait for the same agent, preserving both waits.
    comp_file = tmp_path / "composite_waits.db"
    raw_comp = sqlite3.connect(comp_file)
    raw_comp.executescript(
        """
        CREATE TABLE agent_waits (
            agent_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            description TEXT NOT NULL,
            command TEXT,
            task_ids TEXT,
            task_types TEXT,
            pid INTEGER,
            until_ts REAL,
            path TEXT,
            since REAL NOT NULL,
            alerted_at REAL,
            job_id TEXT,
            PRIMARY KEY (agent_id, kind)
        );
        INSERT INTO agent_waits (agent_id, kind, description, path, since)
        VALUES ('w1', 'declared', 'wait file', '/tmp/artifact', 40.0);
        INSERT INTO agent_waits (agent_id, kind, description, command, since, job_id)
        VALUES ('w1', 'background', 'bg suite', 'pytest -q', 45.0, 'dangling-job-id');
        """
    )
    raw_comp.commit()
    raw_comp.close()

    comp_db = DB(str(comp_file))
    try:
        ws_c, boss_c, worker_c = _setup_workspace(comp_db, tmp_path, now)
        monkeypatch.setattr(agents, "snapshot_turn", lambda *a, **k: None)
        monkeypatch.setattr(tasks, "warn_predicted_conflicts", lambda *a, **k: None)
        assert [r["name"] for r in comp_db.conn.execute("PRAGMA table_info(agent_waits)") if r["pk"]] == ["agent_id"]
        bg_w = comp_db.get_agent_wait("w1")
        decl_w = comp_db.get_agent_wait("w1", kind="declared")
        assert bg_w is not None and bg_w.kind == "background" and bg_w.description == "bg suite" and bg_w.job_id is None
        assert decl_w is not None and decl_w.kind == "declared" and decl_w.path == "/tmp/artifact" and decl_w.job_id is None

        # Clearing the primary background row restores the outstanding declared wait with a null job link.
        cleared_bg = comp_db.clear_agent_wait("w1", kind="background", now=50.0)
        assert cleared_bg is not None and cleared_bg.kind == "background"
        restored_decl = comp_db.get_agent_wait("w1")
        assert restored_decl is not None and restored_decl.kind == "declared" and restored_decl.job_id is None
        comp_db.clear_agent_wait("w1", kind="declared", now=51.0)

        # Unknown and foreign-owner job_ids on Stop hooks must not fail or link another owner's job.
        boss_job = jobs.add_job(
            comp_db,
            jobs.Job(
                id="job-boss-only",
                owner_agent_id=boss_c.id,
                workspace_id=ws_c.id,
                repo_root=str(tmp_path),
                request_key="req-boss-only",
                command_key="job:v1:bossonly",
                command_display="pytest -q",
                cwd=".",
                created_at=now,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
            ),
        )
        worker_job = jobs.add_job(
            comp_db,
            jobs.Job(
                id="job-worker-owned",
                owner_agent_id=worker_c.id,
                workspace_id=ws_c.id,
                repo_root=str(tmp_path),
                request_key="req-worker-owned",
                command_key="job:v1:workerowned",
                command_display="pytest tests/test_worker.py -q",
                cwd=".",
                created_at=now,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
            ),
        )
        agents.handle_hook(
            comp_db,
            worker_c.id,
            "stop",
            {
                "background_tasks": [
                    {
                        "id": "bg-unknown",
                        "type": "shell",
                        "status": "running",
                        "command": "make check",
                        "job_id": "nonexistent-job-id",
                    }
                ]
            },
        )
        w_unknown = comp_db.get_agent_wait(worker_c.id)
        assert w_unknown is not None and w_unknown.kind == "background" and w_unknown.job_id is None

        agents.handle_hook(
            comp_db,
            worker_c.id,
            "stop",
            {
                "background_tasks": [
                    {
                        "id": "bg-foreign",
                        "type": "shell",
                        "status": "running",
                        "command": "make check",
                        "job_id": boss_job.id,
                    }
                ]
            },
        )
        w_foreign = comp_db.get_agent_wait(worker_c.id)
        assert w_foreign is not None and w_foreign.kind == "background" and w_foreign.job_id is None

        # A running-background Stop hook preserves an existing kind='job' wait atomically.
        with comp_db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO agent_waits "
                "(agent_id, kind, description, command, since, last_progress_at, last_output_at, job_id) "
                "VALUES (?, 'job', 'owned job wait', 'pytest tests/test_worker.py -q', ?, ?, ?, ?)",
                (worker_c.id, now, now, now, worker_job.id),
            )
        agents.handle_hook(
            comp_db,
            worker_c.id,
            "stop",
            {
                "background_tasks": [
                    {
                        "id": "bg-compete",
                        "type": "shell",
                        "status": "running",
                        "command": "make check",
                        "job_id": worker_job.id,
                    }
                ]
            },
        )
        preserved = comp_db.get_agent_wait(worker_c.id)
        assert preserved is not None and preserved.kind == "job" and preserved.job_id == worker_job.id
    finally:
        comp_db.conn.close()


def test_job_wait_links_and_resolves_independently_of_other_owned_jobs(db, tmp_path, monkeypatch):
    from brindle import jobs

    now = time.time()
    ws, boss, worker = _setup_workspace(db, tmp_path, now)
    monkeypatch.setattr(agents, "snapshot_turn", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "warn_predicted_conflicts", lambda *a, **k: None)

    done_job = jobs.add_job(
        db,
        jobs.Job(
            id="job-wait-done",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-wait-done",
            command_key="job:v1:wdone",
            command_display="pytest tests/test_done.py -q",
            cwd=".",
            created_at=now - 20.0,
            started_at=now - 19.0,
            finished_at=now - 5.0,
            exit_code=0,
            lifecycle=jobs.JobLifecycle.SUCCEEDED.value,
        ),
    )
    job1 = jobs.add_job(
        db,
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
            started_at=now,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
        ),
    )
    job2 = jobs.add_job(
        db,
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
            started_at=now + 1.0,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
        ),
    )

    # 1. Terminal-before-registration returns the terminal job immediately without inserting a wait.
    finished_job, finished_wait = jobs.wait_for_job(db, worker.id, done_job.id, now=now)
    assert finished_job.id == done_job.id and finished_job.is_terminal and finished_wait is None
    assert db.get_agent_wait(worker.id) is None
    with pytest.raises(ValueError):
        jobs.wait_for_job(db, boss.id, job1.id, now=now)
    assert db.get_agent_wait(boss.id) is None

    # 2. Registration-before-terminal inserts a kind='job' wait linked to job1 and reuses it on repeat.
    _, active_wait = jobs.wait_for_job(db, worker.id, job1.id, now=now)
    assert active_wait is not None and active_wait.kind == "job" and active_wait.job_id == job1.id
    _, reused_wait = jobs.wait_for_job(db, worker.id, job1.id, now=now + 1.0)
    assert reused_wait == active_wait
    assert agents.agent_state(db, db.get_agent(worker.id)) == "waiting"
    display = jobs.format_job_wait_display(db, active_wait, now=now + 60.0)
    assert display and job1.command_display in display
    assert autopilot.agent_wait_display(active_wait, now=now + 60.0) == display
    assert not jobs.resolve_job_wait(db, job1.id, now=now + 1.0)
    with pytest.raises(ValueError):
        jobs.wait_for_job(db, worker.id, job2.id, now=now + 1.0)

    artifact = tmp_path / "finished"
    artifact.touch()
    autopilot.wait_on(db, worker.id, path=str(artifact))
    assert db.get_agent_wait(worker.id, kind="declared") is None

    # 3. Completing the other owned job (job2) and receiving repeated Stop hooks (both with a running
    # background task and with an empty list) leave job1's linked kind='job' wait intact.
    jobs.update_job(
        db,
        job2.id,
        lifecycle=jobs.JobLifecycle.SUCCEEDED.value,
        exit_code=0,
        finished_at=now + 10.0,
    )
    assert not jobs.resolve_job_wait(db, job2.id, now=now + 10.0)
    assert jobs.wait_for_job(db, worker.id, job2.id, now=now + 10.0)[1] is None
    agents.handle_hook(
        db,
        worker.id,
        "stop",
        {
            "background_tasks": [
                {
                    "id": "bg-running-1",
                    "type": "shell",
                    "status": "running",
                    "command": "make test",
                    "job_id": job2.id,
                }
            ]
        },
    )
    still_waiting_running = db.get_agent_wait(worker.id)
    assert (
        still_waiting_running is not None
        and still_waiting_running.kind == "job"
        and still_waiting_running.job_id == job1.id
    )
    agents.handle_hook(db, worker.id, "stop", {"background_tasks": []})
    assert db.get_agent_wait(worker.id) == active_wait
    assert db.pending_count(worker.id) == 0
    assert db.get_agent(worker.id).status == "waiting"

    # 4. Losing the linked job resolves the wait, records metrics, and wakes the owner once.
    jobs.update_job(
        db,
        job1.id,
        lifecycle=jobs.JobLifecycle.LOST.value,
        finished_at=now + 30.0,
    )
    assert jobs.resolve_job_wait(db, job1.id, now=now + 30.0)
    assert not jobs.resolve_job_wait(db, job1.id, now=now + 31.0)
    assert db.get_agent_wait(worker.id) is None
    assert db.get_agent(worker.id).status == "idle"
    assert db.get_wait_metrics(worker.id).wait_spells == 1
    assert db.pending_count(worker.id) == 1

    # Register after Stop starts, then resolve as soon as its inbox read allows a write.
    racing_job = jobs.add_job(db, replace(job2, id="job-wait-race", request_key="req-wait-race"))
    assert db.pop_pending(worker.id) is not None
    db.set_status(worker.id, "processing")
    get_wait = db.get_agent_wait
    pending_count = db.pending_count
    registered = resolved = False

    def register_before_read(agent_id, kind=None):
        nonlocal registered
        if agent_id == worker.id and kind is None and not registered:
            registered = True
            jobs.wait_for_job(db, agent_id, racing_job.id, now=now + 40)
        return get_wait(agent_id, kind=kind)

    def finish_racing_job():
        nonlocal resolved
        jobs.update_job(db, racing_job.id, lifecycle=jobs.JobLifecycle.SUCCEEDED.value, finished_at=now + 41)
        assert jobs.resolve_job_wait(db, racing_job.id, now=now + 41)
        resolved = True

    def finish_after_inbox_read(agent_id):
        count = pending_count(agent_id)
        if agent_id == worker.id and registered and not resolved and not db.conn.in_transaction:
            finish_racing_job()
        return count

    monkeypatch.setattr(db, "get_agent_wait", register_before_read)
    monkeypatch.setattr(db, "pending_count", finish_after_inbox_read)
    agents.handle_hook(db, worker.id, "stop", {"background_tasks": [], "stop_hook_active": True})
    assert registered
    if not resolved:
        finish_racing_job()
    assert get_wait(worker.id) is None
    assert db.get_agent(worker.id).status == "idle"
    assert pending_count(worker.id) == 1
