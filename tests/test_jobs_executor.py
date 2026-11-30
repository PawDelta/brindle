from __future__ import annotations

import time

import pytest

from brindle import jobs, jobs_executor
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 1")
def test_authorize_and_confine_job_launch(db, tmp_path):
    now = time.time()
    ws = Workspace("ws-exec", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-exec", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    db.add_agent(worker)

    sub = tmp_path / "subdir"
    sub.mkdir()
    job = jobs.add_job(
        db,
        jobs.Job(
            id="job-exec-1",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-exec-1",
            command_key="job:v1:exec1",
            command_display="python -m pytest -q",
            cwd="subdir",
            created_at=now,
            lifecycle=jobs.JobLifecycle.STARTING.value,
            health_reasons='["stale"]',
        ),
    )
    assert jobs.JobLifecycle.STARTING.is_live and jobs.JobLifecycle.STARTING.is_active
    assert not jobs.JobLifecycle.STARTING.is_terminal
    assert job.is_live and job.is_active and not job.is_terminal
    assert job.reasons == ("stale",)

    resolved_cwd = jobs_executor.resolve_job_cwd(str(tmp_path), "subdir")
    assert resolved_cwd == str(sub.resolve())
    env = jobs_executor.build_job_environment(db, worker, ws, ["python", "-m", "pytest", "-q"], cwd="subdir")
    sandbox = jobs_executor.derive_sandbox_policy(db, worker, ws, env)
    assert sandbox.enforceable
    admission = jobs_executor.authorize_job_launch(db, worker, ws, ["python", "-m", "pytest", "-q"], cwd="subdir")
    assert admission.allowed
    launched = jobs_executor.launch_confined_job(db, job, admission)
    assert launched.pid > 0 and launched.pgid > 0
