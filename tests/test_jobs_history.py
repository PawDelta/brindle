from __future__ import annotations

import sqlite3
import time

import pytest

from brindle import jobs, jobs_progress
from brindle.db import DB, normalize_background_command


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
        VALUES ('/repo', 'pytest -q', 'uv run pytest tests/test_one.py -q', 12.0, 100.0);
        """
    )
    raw.commit()
    raw.close()

    now = time.time()
    migrated = DB(str(db_file))
    try:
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

        key_q, display_q = jobs_progress.build_owned_command_key("/repo", ["pytest", "-q"])
        key_vv, _ = jobs_progress.build_owned_command_key("/repo", ["pytest", "-vv"])
        key_filtered, _ = jobs_progress.build_owned_command_key("/repo", ["pytest", "-q", "-k", "api"])
        assert key_q == key_vv and key_q != key_filtered
        estimate = jobs_progress.estimate_job_timing(
            migrated,
            "/repo",
            key_q,
            command_display=display_q,
            now=now,
        )
        assert estimate.expected_duration_seconds >= 60.0
    finally:
        migrated.conn.close()
