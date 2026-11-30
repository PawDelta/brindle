from __future__ import annotations

import os
import time

import pytest

from brindle import agents, jobs
from brindle.db import Agent, DB, Workspace
from brindle.service import inbox as service_inbox


@pytest.mark.xfail(strict=True, reason="task 5")
def test_monitor_jobs_and_escalate_owner_supervisor_person(tmp_path, monkeypatch):
    db_file = tmp_path / "jobs_waits.db"
    db = DB(str(db_file))
    now = time.time()
    signaled: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signaled.append((pid, sig)))
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signaled.append((pgid, sig)))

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
        db.set_background_wait(worker.id, "pytest linked", job_id=job_linked.id, now=now)
        assert [j.id for j in jobs.list_active_jobs(db, due_before=now + 60.0)] == [
            job_linked.id,
            job_recover.id,
        ]

        # 1. First stale observation at t = now + 95s opens generation-1 incidents and wakes owner once.
        jobs.monitor_active_jobs(db, now=now + 95.0)

        # 2. The legacy ceiling monitor skips linked job waits so only one monitor escalates.
        assert agents.check_wait_ceilings(db, now=now + 7200.0) == []
        assert db.pending_count(boss.id) == 0
        inc_linked = jobs.get_open_job_incident(db, job_linked.id)
        inc_recover = jobs.get_open_job_incident(db, job_recover.id)
        assert inc_linked is not None and inc_linked.generation == 1
        assert inc_linked.rung == jobs.IncidentRung.OWNER.value and inc_linked.owner_delivered_at == now + 95.0
        assert inc_linked.reason_list == ("stale",) and "owner" in inc_linked.delivery_key_map
        assert inc_recover is not None and inc_recover.rung == jobs.IncidentRung.OWNER.value

        owner_msgs_after_first = db.pending_count(worker.id)
        assert owner_msgs_after_first >= 1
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
        jobs.monitor_active_jobs(
            reopened,
            now=now + 95.0 + jobs.OWNER_TO_SUPERVISOR_SECONDS + jobs.SUPERVISOR_TO_PERSON_SECONDS + 2.0,
        )
        inc_person = jobs.get_open_job_incident(reopened, job_linked.id)
        assert inc_person is not None and inc_person.rung == jobs.IncidentRung.PERSON.value
        assert inc_person.person_delivered_at is not None and "person" in inc_person.delivery_key_map
        person_inbox = service_inbox.items(reopened, str(tmp_path))
        assert any(job_linked.id in str(item) for item in person_inbox)

        assert jobs.get_open_job_incident(reopened, job_recover.id) is None
        recover_gen1 = jobs.get_job_incident(reopened, job_recover.id, generation=1)
        assert recover_gen1 is not None and recover_gen1.is_resolved
        assert recover_gen1.supervisor_delivered_at is None and recover_gen1.person_delivered_at is None
        assert signaled == []
    finally:
        reopened.conn.close()
