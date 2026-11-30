from __future__ import annotations

import sqlite3
import time

import pytest

from brindle import jobs, jobs_progress
from brindle.db import Agent, DB, Workspace


@pytest.mark.xfail(strict=True, reason="task 3")
def test_migrate_legacy_command_runs_and_estimate_owned_job_timing(tmp_path):
    db_file = tmp_path / "legacy_runs.db"
    raw = sqlite3.connect(db_file)
    raw.executescript(
        """
        CREATE TABLE background_command_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo_root TEXT NOT NULL,
            norm_command TEXT NOT NULL,
            raw_command TEXT NOT NULL,
            duration_seconds REAL NOT NULL,
            finished_at REAL NOT NULL
        );
        INSERT INTO background_command_runs (repo_root, norm_command, raw_command, duration_seconds, finished_at)
        VALUES ('/repo', 'pytest -q', 'uv run pytest tests/test_one.py -q', 3600.0, 100.0);
        """
    )
    raw.commit()
    raw.close()

    now = time.time()
    migrated = DB(str(db_file))
    try:
        ws = Workspace("ws-hist", "/repo", "work", "main", "main", "main", str(tmp_path), None, "", now)
        migrated.add_workspace(ws)
        worker = Agent("w-hist", ws.id, "developer", "claude", None, "assign", "processing", "%1", None, now)
        migrated.add_agent(worker)

        secret = b"local-history-secret-key-for-test"
        key_q, display_q = jobs_progress.build_owned_command_key(
            "/repo",
            ["pytest", "tests/test_api.py", "-q"],
            relative_cwd=".",
            toolchain_group="python",
            secret_key=secret,
        )
        key_vv, _ = jobs_progress.build_owned_command_key(
            "/repo",
            ["python", "-m", "pytest", "tests/test_api.py", "-vv"],
            relative_cwd=".",
            toolchain_group="python",
            secret_key=secret,
        )
        key_filtered, _ = jobs_progress.build_owned_command_key(
            "/repo",
            ["pytest", "tests/test_api.py", "-q", "-k", "auth"],
            relative_cwd=".",
            toolchain_group="python",
            secret_key=secret,
        )
        key_other_cwd, _ = jobs_progress.build_owned_command_key(
            "/repo",
            ["pytest", "tests/test_api.py", "-q"],
            relative_cwd="packages/sub",
            toolchain_group="python",
            secret_key=secret,
        )
        assert key_q.startswith(jobs.OWNED_JOB_KEY_PREFIX)
        assert key_q == key_vv
        assert key_q != key_filtered and key_q != key_other_cwd

        # Seed samples that must NOT influence key_q's estimate:
        # 1) Legacy row (3600s) already in DB;
        # 2) Changed selector (1800s) and different cwd (1800s);
        # 3) Expired >90-day sample for key_q (2000s);
        # 4) Failed owned job for key_q (2400s).
        migrated.record_background_command_run(
            "/repo",
            "pytest -k auth",
            1800.0,
            finished_at=now - 60.0,
            norm_command=key_filtered,
            max_progress_gap_seconds=600.0,
        )
        migrated.record_background_command_run(
            "/repo",
            "pytest (expired)",
            2000.0,
            finished_at=now - 95 * 86400,
            norm_command=key_q,
            max_progress_gap_seconds=500.0,
        )
        failed_job = jobs.add_job(
            migrated,
            jobs.Job(
                id="job-hist-failed",
                owner_agent_id=worker.id,
                workspace_id=ws.id,
                repo_root="/repo",
                request_key="req-hist-failed",
                command_key=key_q,
                command_display=display_q,
                cwd=".",
                created_at=now - 3000.0,
                started_at=now - 2400.0,
                finished_at=now - 10.0,
                max_progress_gap_seconds=700.0,
                exit_code=1,
                lifecycle=jobs.JobLifecycle.FAILED.value,
            ),
        )
        assert not jobs_progress.record_owned_job_history(migrated, failed_job, now=now - 10.0)

        # Record 4 successful samples (< 5 threshold): estimate must still use wait_budget fallback (15 min = 900s).
        samples = [
            (100.0, 80.0, key_q),
            (110.0, 90.0, key_vv),
            (120.0, 100.0, key_q),
            (130.0, 110.0, key_vv),
            (140.0, 120.0, key_q),
            (160.0, 120.0, key_vv),
        ]
        for idx, (dur, gap, sample_key) in enumerate(samples[:4], start=1):
            done = jobs.add_job(
                migrated,
                jobs.Job(
                    id=f"job-hist-{idx}",
                    owner_agent_id=worker.id,
                    workspace_id=ws.id,
                    repo_root="/repo",
                    request_key=f"req-hist-{idx}",
                    command_key=sample_key,
                    command_display=display_q,
                    cwd=".",
                    created_at=now - 500.0 + idx,
                    started_at=now - dur,
                    finished_at=now,
                    max_progress_gap_seconds=gap,
                    exit_code=0,
                    lifecycle=jobs.JobLifecycle.SUCCEEDED.value,
                ),
            )
            assert jobs_progress.record_owned_job_history(migrated, done, now=now)

        fallback_est = jobs_progress.estimate_job_timing(
            migrated,
            "/repo",
            key_q,
            command_display=display_q,
            wait_budget_minutes=15.0,
            now=now,
        )
        assert fallback_est.source == "wait_budget"
        assert fallback_est.sample_count == 4
        assert fallback_est.expected_duration_seconds == pytest.approx(900.0)
        assert fallback_est.progress_window_seconds == pytest.approx(90.0)

        # Add 5th and 6th successful samples across equivalent -q and -vv keys:
        # nearest-rank p90 of 6 durations [100, 110, 120, 130, 140, 160] is 160 -> * 1.25 = 200.0s;
        # nearest-rank p90 of 6 gaps [80, 90, 100, 110, 120, 120] is 120 -> * 1.25 = 150.0s.
        for idx, (dur, gap, sample_key) in enumerate(samples[4:], start=5):
            done = jobs.add_job(
                migrated,
                jobs.Job(
                    id=f"job-hist-{idx}",
                    owner_agent_id=worker.id,
                    workspace_id=ws.id,
                    repo_root="/repo",
                    request_key=f"req-hist-{idx}",
                    command_key=sample_key,
                    command_display=display_q,
                    cwd=".",
                    created_at=now - 500.0 + idx,
                    started_at=now - dur,
                    finished_at=now,
                    max_progress_gap_seconds=gap,
                    exit_code=0,
                    lifecycle=jobs.JobLifecycle.SUCCEEDED.value,
                ),
            )
            assert jobs.record_job_completion_history(migrated, done, now=now)

        learned_est = jobs_progress.estimate_job_timing(
            migrated,
            "/repo",
            key_q,
            command_display=display_q,
            wait_budget_minutes=15.0,
            now=now,
        )
        assert learned_est.source == "history"
        assert learned_est.sample_count == 6
        assert learned_est.expected_duration_seconds == pytest.approx(200.0)
        assert learned_est.progress_window_seconds == pytest.approx(150.0)
    finally:
        migrated.conn.close()
