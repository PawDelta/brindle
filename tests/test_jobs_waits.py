from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from brindle import agents, jobs, tmux, upgrade
from brindle.daemon import lifecycle, session_review
from brindle.db import Agent, DB, Workspace
from brindle.service import inbox as service_inbox


@pytest.fixture(scope="module")
def source_changed_before_the_test():
    """brindle's source folder as a merge in the checkout leaves it while the suite runs:
    its install stamp no longer what the worker read on importing brindle. Module scope,
    so it is in place before the test's own (function) fixtures read the install."""
    stamp = upgrade._stamp()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(upgrade, "_stamp", lambda: (*stamp, "moved"))
        yield


@pytest.mark.parametrize("linked", [True, pytest.param(False, marks=pytest.mark.variant(
    "An owned job without a wait must still escalate to every recipient"))])
def test_monitor_jobs_and_escalate_owner_supervisor_person(tmp_path, monkeypatch, linked):
    db_file = tmp_path / "jobs_waits.db"
    db = DB(str(db_file))
    now = 1_000.0
    signaled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signaled.append((pid, sig)))
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signaled.append((pgid, sig)), raising=False)     # Windows has none
    monkeypatch.setattr(tmux, "window_alive", lambda *_args, **_kwargs: True)

    try:
        ws = Workspace("ws-mon", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
        db.add_workspace(ws)
        boss = Agent("boss-mon", ws.id, "supervisor", "claude", None, "interactive", "idle", "%0", None, now)
        worker = Agent("w-mon", ws.id, "developer", "claude", boss.id, "assign", "waiting", "%1", None, now)
        db.add_agent(boss)
        db.add_agent(worker)

        log_linked = tmp_path / "linked.log"
        log_linked.write_text("", encoding="utf-8")
        log_recover = tmp_path / "recover.log"
        log_recover.write_text("", encoding="utf-8")

        job_linked = jobs.add_job(
            db,
            jobs.Job(
                id="job-mon-linked",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root=str(tmp_path),
                request_key="req-mon-linked",
                command_key="job:v1:mon-linked",
                command_display="pytest tests/test_linked.py -q",
                cwd=".",
                log_path=str(log_linked),
                created_at=now,
                started_at=now,
                due_at=now + 30.0,
                progress_window_seconds=90.0,
                expected_duration_seconds=900.0,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
                pid=12345,
                pgid=12345,
            ),
        )
        job_recover = jobs.add_job(
            db,
            jobs.Job(
                id="job-mon-recover",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root=str(tmp_path),
                request_key="req-mon-recover",
                command_key="job:v1:mon-recover",
                command_display="pytest tests/test_recover.py -q",
                cwd=".",
                log_path=str(log_recover),
                created_at=now,
                started_at=now,
                due_at=now + 30.0,
                progress_window_seconds=90.0,
                expected_duration_seconds=900.0,
                lifecycle=jobs.JobLifecycle.RUNNING.value,
            ),
        )
        if linked:
            before_link = db.set_background_wait(worker.id, "pytest linked", now=now)
            db.set_background_wait(worker.id, "pytest linked", job_id=job_linked.id, now=now)
            assert db.get_agent_wait(worker.id).job_id == job_linked.id
            assert agents.agent_state(db, worker, now=now) == "waiting"
            assert agents.check_wait_ceilings(db, now=now + 7200.0) == []
            assert agents.check_wait_ceiling(db, worker, before_link, now=now + 7200.0) is None
            assert db.get_agent_wait(worker.id).alerted_at is None
        assert [j.id for j in jobs.list_active_jobs(db, due_before=now + 60.0)] == [
            job_linked.id,
            job_recover.id,
        ]

        # 1. First stale observation at t = now + 95s opens generation-1 incidents and wakes owner once.
        jobs.monitor_active_jobs(db, now=now + 95.0)

        assert db.pending_count(boss.id) == 0
        inc_linked = jobs.get_open_job_incident(db, job_linked.id)
        inc_recover = jobs.get_open_job_incident(db, job_recover.id)
        assert inc_linked is not None and inc_linked.generation == 1
        assert inc_linked.rung == jobs.IncidentRung.OWNER.value and inc_linked.owner_delivered_at == now + 95.0
        assert inc_linked.reason_list == ("stale",) and "owner" in inc_linked.delivery_key_map
        assert inc_recover is not None and inc_recover.rung == jobs.IncidentRung.OWNER.value

        owner_msgs_after_first = db.pending_count(worker.id)
        assert owner_msgs_after_first == 2
        jobs.monitor_active_jobs(db, now=now + 105.0)
        assert db.pending_count(worker.id) == owner_msgs_after_first

        # 3. Fresh progress on job_recover resolves its stale-only incident and suppresses supervisor/person wakes.
        log_recover.write_text("tests/test_recover.py::test_step_1 PASSED [20%]\n", encoding="utf-8")
        jobs.monitor_active_jobs(db, now=now + 130.0)
        assert jobs.get_open_job_incident(db, job_recover.id) is None
        closed_recover = jobs.get_job_incident(db, job_recover.id, generation=1)
        assert closed_recover is not None and closed_recover.is_resolved
    finally:
        db.conn.close()

    # 4. Across a daemon restart (reopened DB), job_linked escalates to supervisor at +120s
    # and to the person inbox at +300s after supervisor wake, while job_recover keeps advancing
    # inside its 90s progress window and never escalates to supervisor or person.
    reopened = DB(str(db_file))
    try:
        boss_before = reopened.pending_count(boss.id)
        with log_recover.open("a", encoding="utf-8") as f:
            f.write("tests/test_recover.py::test_step_2 PASSED [40%]\n")
        jobs.monitor_active_jobs(reopened, now=now + 95.0 + jobs.OWNER_TO_SUPERVISOR_SECONDS + 1.0)
        inc_sup = jobs.get_open_job_incident(reopened, job_linked.id)
        assert inc_sup is not None and inc_sup.rung == jobs.IncidentRung.SUPERVISOR.value
        assert inc_sup.supervisor_delivered_at is not None and "supervisor" in inc_sup.delivery_key_map
        assert reopened.pending_count(boss.id) == boss_before + 1
        assert jobs.get_open_job_incident(reopened, job_recover.id) is None

        ack = jobs.acknowledge_job_incident(reopened, job_linked.id, generation=1, actor=boss.id, now=now + 230.0)
        assert ack is not None and ack.acknowledged_at == now + 230.0 and not ack.is_resolved

        for step_pct, tick_offset in ((60, 290.0), (80, 370.0), (95, 450.0)):
            with log_recover.open("a", encoding="utf-8") as f:
                f.write(f"tests/test_recover.py::test_step_{step_pct} PASSED [{step_pct}%]\n")
            jobs.monitor_active_jobs(reopened, now=now + tick_offset)

        with log_recover.open("a", encoding="utf-8") as f:
            f.write("tests/test_recover.py::test_step_100 PASSED [100%]\n")
        person_due = inc_sup.supervisor_delivered_at + jobs.SUPERVISOR_TO_PERSON_SECONDS
        jobs.monitor_active_jobs(reopened, now=person_due - 1)
        assert jobs.get_open_job_incident(reopened, job_linked.id).person_delivered_at is None
        jobs.monitor_active_jobs(reopened, now=person_due)
        inc_person = jobs.get_open_job_incident(reopened, job_linked.id)
        assert inc_person is not None and inc_person.rung == jobs.IncidentRung.PERSON.value
        assert inc_person.person_delivered_at is not None and "person" in inc_person.delivery_key_map
        person_inbox = service_inbox.items(reopened, str(tmp_path))
        assert [item.request_id for item in person_inbox if item.kind == "job_incident"] == [
            inc_person.person_delivery_key,
        ]
        jobs.monitor_active_jobs(reopened, now=person_due + 1)
        assert reopened.pending_count(boss.id) == boss_before + 1
        assert jobs.get_open_job_incident(reopened, job_linked.id).person_delivered_at == person_due

        assert jobs.get_open_job_incident(reopened, job_recover.id) is None
        recover_gen1 = jobs.get_job_incident(reopened, job_recover.id, generation=1)
        assert recover_gen1 is not None and recover_gen1.is_resolved
        assert recover_gen1.supervisor_delivered_at is None and recover_gen1.person_delivered_at is None

        reopened.update_job(job_linked.id, lifecycle=jobs.JobLifecycle.SUCCEEDED.value)
        jobs.monitor_active_jobs(reopened, now=person_due + 30)
        assert jobs.get_open_job_incident(reopened, job_linked.id) is None
        assert not any(item.kind == "job_incident" for item in service_inbox.items(reopened, str(tmp_path)))

        jobs.monitor_active_jobs(reopened, now=person_due + 90)
        second_stall = jobs.get_open_job_incident(reopened, job_recover.id)
        assert second_stall.generation == recover_gen1.generation + 1
        assert second_stall.owner_delivery_key != recover_gen1.owner_delivery_key
        assert signaled == []
    finally:
        reopened.conn.close()


def test_daemon_escalates_overdue_job_past_unavailable_recipients(db, tmp_path, monkeypatch,
                                                                   source_changed_before_the_test):
    now = 1_000.0
    ws = Workspace("ws-overdue", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    owner = Agent("owner-overdue", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, now)
    db.add_agent(owner)
    log = tmp_path / "overdue.log"
    log.write_text("started\n", encoding="utf-8")
    job = jobs.add_job(db, jobs.Job(
        id="job-overdue", owner_agent_id=owner.id, workspace_id=ws.id, request_key="req-overdue",
        command_key="job:v1:overdue", command_display="build", cwd=".", created_at=now, started_at=now,
        log_path=str(log), expected_duration_seconds=5.0, progress_window_seconds=900.0,
        lifecycle=jobs.JobLifecycle.RUNNING.value,
    ))

    elapsed = 0.0
    server = SimpleNamespace(should_exit=False)

    async def elapse(seconds):
        nonlocal elapsed
        assert jobs.get_open_job_incident(db, job.id) is None
        elapsed += seconds
        server.should_exit = elapsed >= 30

    monkeypatch.setattr(lifecycle.time, "time", lambda: now + elapsed)
    monkeypatch.setattr(tmux, "window_alive", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep_safely", lambda self: None)
    for name in ("_purge_typed_words", "_provider_switch_sweep", "_sync_shared_docs", "_send_share_invites"):
        monkeypatch.setattr(lifecycle, name, lambda: None)
    monkeypatch.setattr(lifecycle, "_provider_update_sweep", lambda refresh: None)
    asyncio.run(lifecycle._watch(server, None, False, wait=elapse, clock=lambda: elapsed))
    owner_rung = jobs.get_open_job_incident(db, job.id)
    assert owner_rung is not None
    assert owner_rung.reason_list == ("overdue",)
    assert owner_rung.owner_delivered_at is None
    assert owner_rung.owner_delivery_key is None
    assert db.pending_count(owner.id) == 0
    (supervisor_rung,) = jobs.monitor_active_jobs(db, now=owner_rung.due_at)
    assert supervisor_rung.supervisor_delivered_at is None
    assert set(json.loads(supervisor_rung.unavailable_reasons)) == {"owner", "supervisor"}
    (person_rung,) = jobs.monitor_active_jobs(db, now=supervisor_rung.due_at)
    assert person_rung.person_delivered_at is not None

    with log.open("a", encoding="utf-8") as output:
        output.write("built target\n")
    (closed,) = jobs.monitor_active_jobs(db, now=person_rung.person_delivered_at + 30)
    assert closed.is_resolved
    assert jobs.monitor_active_jobs(db, now=closed.resolved_at + 30) == []
    assert jobs.get_open_job_incident(db, job.id) is None


def test_exhausted_output_budget_preserves_due_health_checks(db, tmp_path):
    now = 1_000.0
    ws = Workspace("ws-budget", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    boss = Agent("boss-budget", ws.id, "supervisor", "claude", None, "interactive",
                 "idle", "", None, now, headless=True)
    worker = Agent("worker-budget", ws.id, "developer", "claude", boss.id, "assign",
                   "idle", "", None, now, headless=True)
    db.add_agent(boss)
    db.add_agent(worker)

    def add_job(name, created_at, *, duration=900.0, window=90.0):
        log = tmp_path / f"{name}.log"
        log.write_text("", encoding="utf-8")
        return jobs.add_job(db, jobs.Job(
            id=name, owner_agent_id=worker.id, workspace_id=ws.id, request_key=name,
            command_key=f"job:v1:{name}", command_display="build", cwd=".", created_at=created_at,
            started_at=now, log_path=str(log), expected_duration_seconds=duration,
            progress_window_seconds=window, lifecycle=jobs.JobLifecycle.RUNNING.value,
        )), log

    _, busy_log = add_job("busy", now - 1, window=900.0)
    empty, _ = add_job("empty", now)
    deferred, deferred_log = add_job("deferred", now + 1)
    overdue, overdue_log = add_job("overdue", now + 2, duration=180.0, window=180.0)
    jobs.monitor_active_jobs(db, now=now + 90)
    stalled = jobs.get_open_job_incident(db, deferred.id)
    assert stalled.owner_delivered_at is not None

    busy_log.write_text("output\nmore output\n", encoding="utf-8")
    deferred_log.write_text("new progress\n", encoding="utf-8")
    overdue_log.write_text("unread output\n", encoding="utf-8")
    jobs.monitor_active_jobs(db, now=stalled.due_at, max_bytes_per_job=7, max_bytes_per_tick=7)
    assert jobs.get_open_job_incident(db, empty.id).supervisor_delivered_at == stalled.due_at
    assert jobs.get_open_job_incident(db, deferred.id).supervisor_delivered_at is None
    assert jobs.get_open_job_incident(db, overdue.id).reason_list == ("overdue",)
    assert db.get_job(deferred.id).log_cursor == 0
    assert db.get_job(overdue.id).log_cursor == 0

    jobs.monitor_active_jobs(db, now=stalled.due_at + 30, max_bytes_per_tick=len("new progress\n"))
    assert jobs.get_open_job_incident(db, deferred.id) is None
    assert db.pending_count(boss.id) == 1


def test_repeated_output_ahead_of_cursor_still_escalates_staleness(db, tmp_path):
    now = 1_000.0
    ws = Workspace("ws-repeat", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    boss = Agent("boss-repeat", ws.id, "supervisor", "claude", None, "interactive",
                 "idle", "", None, now, headless=True)
    worker = Agent("worker-repeat", ws.id, "developer", "claude", boss.id, "assign",
                   "idle", "", None, now, headless=True)
    db.add_agent(boss)
    db.add_agent(worker)
    log = tmp_path / "repeat.log"
    line = b"working\n"
    log.write_bytes(line)
    job = jobs.add_job(db, jobs.Job(
        id="repeat", owner_agent_id=worker.id, workspace_id=ws.id, request_key="repeat",
        command_key="job:v1:repeat", command_display="build", cwd=".", created_at=now, started_at=now,
        log_path=str(log), progress_window_seconds=60.0, expected_duration_seconds=900.0,
        lifecycle=jobs.JobLifecycle.RUNNING.value,
    ))
    jobs.monitor_active_jobs(db, now=now)

    for elapsed in range(30, 241, 30):
        with log.open("ab") as output:
            output.write(line * 2)
        jobs.monitor_active_jobs(db, now=now + elapsed, max_bytes_per_job=len(line))
        assert db.get_job(job.id).log_cursor < log.stat().st_size
        if elapsed < 120:
            assert jobs.get_open_job_incident(db, job.id) is None

    incident = jobs.get_open_job_incident(db, job.id)
    assert incident is not None and incident.reason_list == ("stale",)
    assert incident.owner_delivered_at == now + 120
    assert incident.supervisor_delivered_at == now + 240
    assert db.pending_count(worker.id) == db.pending_count(boss.id) == 1
