from __future__ import annotations

import time

import pytest

from brindle import jobs
from brindle.daemon import routes_jobs
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 2")
def test_reserve_acknowledge_and_deduplicate_job_through_mcp(db, tmp_path):
    now = time.time()
    ws = Workspace("ws-mcp", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-mcp", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    db.add_agent(worker)

    seeded = jobs.add_job(
        db,
        jobs.Job(
            id="job-mcp-seed",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="seed-key",
            command_key="job:v1:seed",
            command_display="pytest -q",
            cwd=".",
            created_at=now,
        ),
    )
    assert jobs.get_job(db, seeded.id) == seeded
    assert jobs.get_job_by_request_key(db, worker.id, "seed-key") == seeded
    assert routes_jobs.PREFIX == "/v1/jobs"

    digest = jobs.compute_request_digest(["pytest", "-q"], cwd=".", expected_duration=300.0, progress_window=90.0)
    assert digest
    pending, created = jobs.reserve_job(
        db,
        worker.id,
        ["pytest", "-q"],
        request_key="cancelled-call",
        cwd=".",
        now=now,
    )
    assert created
    abandoned = jobs.abandon_job_reservation(db, pending.id, now=now + 1.0)
    assert abandoned is not None and abandoned.lifecycle == jobs.JobLifecycle.ABANDONED.value

    accepted, created2 = jobs.reserve_job(
        db,
        worker.id,
        ["pytest", "-q"],
        request_key="acked-call",
        cwd=".",
        now=now + 2.0,
    )
    assert created2
    acked = jobs.acknowledge_job_receipt(db, accepted.id, owner_agent_id=worker.id, now=now + 3.0)
    started = jobs.start_reserved_job(db, acked.id, now=now + 4.0)
    duplicate, created_dup = jobs.reserve_job(
        db,
        worker.id,
        ["pytest", "-q"],
        request_key="acked-call",
        cwd=".",
        now=now + 5.0,
    )
    assert not created_dup and duplicate.id == started.id
    status = jobs.get_job_status(db, worker.id, started.id)
    assert status["job_id"] == started.id
