from __future__ import annotations

import pytest

from brindle import jobs, jobs_progress


@pytest.mark.xfail(strict=True, reason="task 3")
def test_incremental_progress_parser_and_overdue_health():
    update = jobs_progress.ProgressUpdate(
        advanced=True,
        last_progress_at=10.0,
        max_progress_gap_seconds=10.0,
        health=jobs.JobHealth.HEALTHY.value,
        reasons=(),
        cursor=32,
    )
    assert update.advanced and update.health == "healthy"

    parser = jobs_progress.ProgressParser("js", started_at=0.0)
    assert not parser.feed("PASS test/api.test.js", 5.0)
    assert parser.feed("\n  ✓ returns 404 (3 ms)\n", 10.0)
    assert parser.feed("  ✓ returns 403 (2 ms)\n", 20.0)
    assert not parser.feed("  ✓ returns 404 (4 ms)\n", 30.0)

    loop = jobs_progress.ProgressParser("generic", started_at=0.0)
    assert loop.feed("connecting\n", 10.0)
    assert loop.feed("closed\n", 20.0)
    assert not loop.feed("connecting\n", 30.0)
    health, reasons = loop.evaluate_health(
        120.0,
        started_at=0.0,
        progress_window_seconds=90.0,
        expected_duration_seconds=900.0,
    )
    assert health == jobs.JobHealth.STALE.value and "stale" in reasons

    assert loop.feed("fresh progress before deadline\n", 899.0)
    overdue_health, overdue_reasons = loop.evaluate_health(
        900.0,
        started_at=0.0,
        progress_window_seconds=90.0,
        expected_duration_seconds=900.0,
    )
    assert overdue_health == jobs.JobHealth.OVERDUE.value and "overdue" in overdue_reasons
