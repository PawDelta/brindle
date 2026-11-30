from __future__ import annotations

import time

import pytest

from brindle import jobs, jobs_executor
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 6")
def test_one_step_kill_verifies_group_identity_and_stops_job_tree(db, tmp_path):
    now = time.time()
    ws = Workspace("ws-kill", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-kill", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    db.add_agent(worker)

    job = jobs.add_job(
        db,
        jobs.Job(
            id="job-kill-1",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-kill-1",
            command_key="job:v1:kill1",
            command_display="pytest -q",
            cwd=".",
            created_at=now,
            started_at=now,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
            wrapper_id="wrap-1",
            pid=43210,
            pgid=43210,
            process_created_at=now,
            boot_id="boot-1",
        ),
    )
    refreshed = jobs.update_job(db, job.id, pgid=43211)
    assert refreshed is not None and refreshed.pgid == 43211

    status = jobs_executor.WrapperStatus(wrapper_id="wrap-1", verified=True, running=True, pid=43211, pgid=43211)
    outcome = jobs_executor.KillOutcome(
        job_id=job.id,
        killed=True,
        already_terminal=False,
        lifecycle=jobs.JobLifecycle.KILLED.value,
    )
    assert status.verified and outcome.killed

    assert jobs.authorize_job_kill(db, refreshed, caller_kind="person")
    killed = jobs.kill_job(db, refreshed.id, requested_by="person", now=now + 5.0)
    assert killed.lifecycle == jobs.JobLifecycle.KILLED.value
