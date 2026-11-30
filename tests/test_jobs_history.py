from __future__ import annotations

import sqlite3
import time

import pytest

from brindle import jobs, jobs_progress
from brindle.db import Agent, DB, Workspace


def test_migrate_legacy_command_runs_and_estimate_owned_job_timing(tmp_path, monkeypatch):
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
        assert key_q == jobs_progress.build_owned_command_key(
            "/repo", ["pytest", str(tmp_path / "tests/test_api.py"), "-q"],
            worktree_root=str(tmp_path), toolchain_group="python", secret_key=secret,
        )[0]
        _, display = jobs_progress.build_owned_command_key(
            "/repo", ["npm", "install", "--token", "password-in-argv"], secret_key=secret,
        )
        assert "password-in-argv" not in display
        argv = ["pytest", "tests/test_api.py"]
        monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "home"))
        local_key, _ = jobs_progress.build_owned_command_key("/repo", argv)
        assert local_key == jobs_progress.build_owned_command_key("/repo", argv)[0]
        monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "other-home"))
        assert local_key != jobs_progress.build_owned_command_key("/repo", argv)[0]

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
        migrated.record_background_command_run(
            "/repo", display_q, 2000.0, finished_at=now - 10.0, norm_command=key_q,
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
            assert not jobs.record_job_completion_history(migrated, done, now=now)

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
        assert len(migrated.list_owned_command_runs("/repo", key_q)) == 6
        assert migrated.background_command_durations("/repo", "pytest -q") == [3600.0]

        # The two most recent outliers sit above nearest-rank p90. Older
        # outliers and the earlier six samples sit outside the 20-run window.
        for index, duration in enumerate([800, 900, *range(101, 119), 500, 600], 1):
            migrated.record_background_command_run(
                "/repo", display_q, duration, finished_at=now + index,
                norm_command=key_q, max_progress_gap_seconds=0.0,
            )
        limited = jobs_progress.estimate_job_timing(migrated, "/repo", key_q, now=now + 22.0)
        assert limited.sample_count == 20
        assert limited.expected_duration_seconds == pytest.approx(118.0 * 1.25)

        # A completed job's entirely silent log contributes its full duration.
        # Missing capture for the same command must contribute no sample.
        private_key, private_display = jobs_progress.build_owned_command_key(
            "/repo",
            ["npm", "install", "--passwd=short", "--auth", "--passwd", "quick", "--pwd", "tiny"],
            secret_key=secret,
        )
        silent_log = tmp_path / "silent.log"
        silent_log.touch()
        for name, path in (("silent", silent_log), ("unobserved", tmp_path / "missing.log")):
            done = jobs.add_job(
                migrated,
                jobs.Job(
                    id=name,
                    owner_agent_id=worker.id,
                    workspace_id=ws.id,
                    repo_root="/repo",
                    request_key=name,
                    command_key=private_key,
                    command_display=private_display,
                    cwd=".",
                    log_path=str(path),
                    created_at=now,
                    started_at=now,
                    finished_at=now + 125.0,
                    exit_code=0,
                    lifecycle=jobs.JobLifecycle.SUCCEEDED.value,
                ),
            )
            assert jobs.record_job_completion_history(migrated, done, now=now + 128.0) == path.exists()
        sample, = migrated.list_owned_command_runs("/repo", private_key)
        assert sample.max_progress_gap_seconds == 125.0
        assert all(value not in sample.raw_command for value in ("short", "quick", "tiny"))
    finally:
        migrated.conn.close()


def test_owned_history_keys_preserve_opaque_arguments(tmp_path):
    def command_key(*argv):
        return jobs_progress.build_owned_command_key(str(tmp_path), argv, secret_key=b"history-test")[0]

    assert command_key("printf", "./report") != command_key("printf", "report")
    assert command_key("pytest", "-k", "./report") != command_key("pytest", "-k", "report")
    assert command_key("pytest", "--plugin-option", "./report") != command_key(
        "pytest", "--plugin-option", "report",
    )
    assert command_key("pytest", "--pyargs", "pkg.tests::test_case[a/b]") != command_key(
        "pytest", "--pyargs", "./pkg.tests::test_case[a/b]",
    )
    assert command_key("pytest", "./-x", "report") != command_key("pytest", "-x", "report")
    assert command_key("cargo", "test", "--", "--manifest-path=./Cargo.toml") != command_key(
        "cargo", "test", "--", f"--manifest-path={tmp_path / 'Cargo.toml'}",
    )
    assert command_key("cargo", "extension", "--manifest-path=./Cargo.toml") != command_key(
        "cargo", "extension", f"--manifest-path={tmp_path / 'Cargo.toml'}",
    )
    assert command_key("pytest", "--rootdir=./tests", "./tests/test_api.py") == command_key(
        "pytest", f"--rootdir={tmp_path / 'tests'}", str(tmp_path / "tests/test_api.py"),
    )


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (["pytest", "--lf", "-q"], ["pytest", "--lf", "-vv"]),
        (["cargo", "test", "--manifest-path=./Cargo.toml"],
         ["cargo", "test", "--manifest-path={root}/Cargo.toml"]),
        (["npx", "vitest", "run", "--config", "./vitest.config.ts"],
         ["npx", "vitest", "run", "--config", "{root}/vitest.config.ts"]),
        (["pytest", "--pyargs", "pkg.tests", "./tests/test_jobs_progress.py", "./test_root.py"],
         ["pytest", "--pyargs", "pkg.tests", "{root}/tests/test_jobs_progress.py", "{root}/test_root.py"]),
    ],
    ids=["pytest-built-in-flag", "cargo-manifest-path", "wrapped-vitest-config", "pytest-pyargs-paths"],
)
def test_owned_history_keys_share_equivalent_options(tmp_path, left, right):
    def command_key(argv):
        argv = [arg.format(root=tmp_path) for arg in argv]
        return jobs_progress.build_owned_command_key(str(tmp_path), argv, secret_key=b"history-test")[0]

    assert command_key(left) == command_key(right)
