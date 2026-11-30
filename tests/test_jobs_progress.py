from __future__ import annotations

import time

from brindle import jobs, jobs_progress
from brindle.db import Agent, Workspace


def test_incremental_progress_parser_and_overdue_health(db, tmp_path):
    assert jobs_progress.select_parser_kind(["python", "-m", "pytest", "-q"]) == "pytest"
    assert jobs_progress.select_parser_kind(["npx", "vitest", "run"]) == "js"
    assert jobs_progress.select_parser_kind(["cargo", "test", "--offline"]) == "cargo"
    assert jobs_progress.select_parser_kind(["pnpm", "install"]) == "install"
    assert jobs_progress.select_parser_kind(["make", "build"]) == "generic"

    # 1. Split output across chunks and same-file JavaScript test name differentiation.
    js_parser = jobs_progress.ProgressParser("js", started_at=0.0)
    assert not js_parser.feed(b"\x1b[32mPASS test/api.test.js\x1b[0m", 5.0)
    assert js_parser.feed(b"\n  \xe2", 10.0)
    js_parser = jobs_progress.ProgressParser.from_dict(js_parser.to_dict())
    assert js_parser.feed(b"\x9c\x93 returns 404 (3 ms)\n", 15.0)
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
    assert loop.evaluate_health(900.0, expected_duration_seconds=900.0) == (
        jobs.JobHealth.STALE_AND_OVERDUE.value, ("stale", "overdue"),
    )

    # 3. An advancing marker right before the deadline still becomes overdue at expected_duration.
    install_parser = jobs_progress.ProgressParser("install", started_at=0.0, max_fingerprints=1)
    assert install_parser.feed("Installing dependencies\n", 10.0)
    assert not install_parser.feed("Another generic line\n", 20.0)
    oversized = "9" * 4301
    assert not install_parser.feed(f"Progress: resolved 999, reused 0, downloaded 0, added {oversized}\n", 30.0)
    assert install_parser.feed("Progress: resolved 8, reused 0, downloaded 0, added 0\r", 899.0)
    assert not install_parser.feed("Progress: resolved 7, reused 0, downloaded 0, added 0\n", 899.5)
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
    first = jobs.scan_job_output(db, job, max_bytes=1, now=now + 5.0)
    assert first.advanced and first.cursor == 1
    update = jobs.scan_job_output(db, job, now=now + 15.0)
    assert update.advanced and update.cursor == log_file.stat().st_size
    checked = jobs.get_job(db, job.id)
    assert checked.log_cursor == update.cursor
    assert checked.max_progress_gap_seconds == 10.0
    assert checked.last_progress_at == now + 15.0
    assert not jobs.scan_job_output(db, job, now=now + 30.0).advanced

    # A cargo binary header scopes duplicate test names without allowing its
    # earlier results to advance when the entire header and test are replayed.
    cargo = jobs_progress.ProgressParser("cargo")
    for binary, at in (("one", 10.0), ("two", 20.0)):
        assert cargo.feed(f"Running unittests ({binary})\n", at)
        assert cargo.feed("test api::round_trip ... ok\n", at)
    assert not cargo.feed("Running unittests (one)\ntest api::round_trip ... ok\n", 30.0)
