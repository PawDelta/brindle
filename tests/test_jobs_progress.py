from __future__ import annotations

import time

import pytest

from brindle import jobs, jobs_progress
from brindle.db import Agent, Workspace


@pytest.mark.xfail(strict=True, reason="task 3")
def test_incremental_progress_parser_and_overdue_health(db, tmp_path):
    assert jobs_progress.select_parser_kind(["python", "-m", "pytest", "-q"]) == "pytest"
    assert jobs_progress.select_parser_kind(["npx", "vitest", "run"]) == "js"
    assert jobs_progress.select_parser_kind(["cargo", "test", "--offline"]) == "cargo"
    assert jobs_progress.select_parser_kind(["pnpm", "install"]) == "install"
    assert jobs_progress.select_parser_kind(["make", "build"]) == "generic"

    # 1. Split output across chunks and same-file JavaScript test name differentiation.
    js_parser = jobs_progress.ProgressParser("js", started_at=0.0)
    assert not js_parser.feed("PASS test/api.test.js", 5.0)
    assert js_parser.feed("\n  ✓ returns 404 (3 ms)\n", 10.0)
    assert js_parser.feed("  ✓ returns 403 (2 ms)\n", 20.0)
    assert not js_parser.feed("  ✓ returns 404 (4 ms)\n", 30.0)
    assert js_parser.feed(" ✓ src/api.test.ts > routes > returns 404 1ms\n", 40.0)
    assert js_parser.feed(" ✓ src/api.test.ts > routes > returns 403 1ms\n", 50.0)
    assert not js_parser.feed(" ✓ src/api.test.ts > routes > returns 404 2ms\n", 60.0)

    # 2. A repeating two-line loop stops advancing progress and becomes stale past the 90s window.
    loop = jobs_progress.ProgressParser("generic", started_at=0.0)
    assert loop.feed("connecting\n", 10.0)
    assert loop.feed("connection closed\n", 20.0)
    assert not loop.feed("connecting\n", 30.0)
    assert not loop.feed("connection closed\n", 40.0)
    health, reasons = loop.evaluate_health(
        120.0,
        started_at=0.0,
        progress_window_seconds=90.0,
        expected_duration_seconds=900.0,
    )
    assert health == jobs.JobHealth.STALE.value and reasons == ("stale",)

    # 3. An advancing marker right before the deadline still becomes overdue at expected_duration.
    install_parser = jobs_progress.ProgressParser("install", started_at=0.0)
    assert install_parser.feed("Progress: resolved 8, reused 1, downloaded 2, added 3\r", 899.0)
    overdue_health, overdue_reasons = install_parser.evaluate_health(
        900.0,
        started_at=0.0,
        progress_window_seconds=90.0,
        expected_duration_seconds=900.0,
    )
    assert overdue_health == jobs.JobHealth.OVERDUE.value and overdue_reasons == ("overdue",)

    # 4. Log scan advances cursor and updates persisted parser state.
    now = time.time()
    ws = Workspace("ws-prog", str(tmp_path), "work", "main", "main", "main", str(tmp_path), None, "", now)
    db.add_workspace(ws)
    worker = Agent("w-prog", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
    db.add_agent(worker)
    log_file = tmp_path / "job.log"
    log_file.write_text(".. [ 50%]\n.... [100%]\n", encoding="utf-8")
    job = jobs.add_job(
        db,
        jobs.Job(
            id="job-prog-1",
            owner_agent_id=worker.id,
            workspace_id=ws.id,
            repo_root=str(tmp_path),
            request_key="req-prog-1",
            command_key="job:v1:prog1",
            command_display="pytest -q",
            parser_kind="pytest",
            cwd=".",
            log_path=str(log_file),
            created_at=now,
            started_at=now,
            lifecycle=jobs.JobLifecycle.RUNNING.value,
        ),
    )
    update = jobs.scan_job_output(db, job, now=now + 15.0)
    assert update.advanced and update.cursor == log_file.stat().st_size
