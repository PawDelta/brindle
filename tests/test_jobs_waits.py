from __future__ import annotations

import time

import pytest

from brindle import jobs
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 5")
def test_monitor_jobs_and_escalate_owner_supervisor_person(db, tmp_path):
    now = time.time()
    ws = Workspace("ws-mon", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    boss = Agent("boss-mon", ws.id, "supervisor", "claude", None, "interactive", "idle", "%0", None, now)
    worker = Agent("w-mon", ws.id, "developer", "claude", boss.id, "assign", "processing", "%1", None, now)
    db.add_agent(boss)
    db.add_agent(worker)

    job = jobs.add_job(
        db,
        jobs.Job(
            id="job-mon-1",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-mon-1",
            command_key="job:v1:mon1",
            command_display="pytest -q",
            cwd=".",
            created_at=now,
            started_at=now,
            due_at=now + 30.0,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
        ),
    )
    assert [j.id for j in jobs.list_active_jobs(db, due_before=now + 60.0)] == [job.id]

    inc = jobs.add_job_incident(
        db,
        jobs.JobIncident(
            id=0,
            job_id=job.id,
            generation=1,
            reasons='["stale"]',
            rung=jobs.IncidentRung.OWNER.value,
            opened_at=now + 90.0,
            due_at=now + 90.0,
            recipient_id=worker.id,
            delivery_keys='{"owner": "job-incident:job-mon-1:1:owner"}',
        ),
    )
    assert not inc.is_resolved and inc.reason_list == ("stale",)
    assert inc.delivery_key_map["owner"] == "job-incident:job-mon-1:1:owner"
    assert jobs.get_job_incident(db, job.id, generation=1) == inc
    assert jobs.get_open_job_incident(db, job.id) == inc
    assert [i.id for i in jobs.list_job_incidents(db, job_id=job.id, open_only=True, due_before=now + 100.0)] == [inc.id]
    updated_inc = jobs.update_job_incident(db, inc.id, rung=jobs.IncidentRung.SUPERVISOR.value)
    assert updated_inc is not None and updated_inc.rung == "supervisor"

    incidents = jobs.monitor_active_jobs(db, now=now + 100.0)
    assert incidents
    advanced = jobs.open_or_advance_incident(db, job, ("stale",), now=now + 220.0)
    assert advanced is not None and advanced.rung == jobs.IncidentRung.SUPERVISOR.value
    resolved = jobs.resolve_job_incident(db, job.id, reason="recovered", now=now + 230.0)
    assert resolved is not None and resolved.is_resolved
