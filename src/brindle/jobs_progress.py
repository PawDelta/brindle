"""Incremental output progress parsing and owned-job duration/gap history estimation.

Task 3 implements this module (`tests/test_jobs_progress.py` and `tests/test_jobs_history.py`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from brindle.db import OWNED_JOB_KEY_PREFIX, OWNED_JOB_KEY_VERSION, DB
from brindle.jobs import Job

DEFAULT_PROGRESS_WINDOW_SECONDS = 90.0
DEFAULT_EXPECTED_DURATION_SECONDS = 1200.0
MIN_EXPECTED_DURATION_SECONDS = 60.0
HEADROOM_FACTOR = 1.25
HISTORY_SAMPLE_MIN = 5
HISTORY_SAMPLE_LIMIT = 20
HISTORY_RETENTION_DAYS = 90
MAX_LINE_FINGERPRINTS = 4096

PARSER_KINDS: tuple[str, ...] = ("pytest", "js", "cargo", "install", "generic")


@dataclass(frozen=True)
class ProgressUpdate:
    """Result of scanning new output bytes for an active job."""

    advanced: bool
    last_progress_at: float | None
    max_progress_gap_seconds: float
    health: str
    reasons: tuple[str, ...]
    cursor: int
    truncated: bool = False


@dataclass(frozen=True)
class DurationEstimate:
    """Expected duration and progress window derived from overrides, owned history, or fallback settings."""

    expected_duration_seconds: float
    progress_window_seconds: float
    source: str
    sample_count: int
    command_key: str
    command_display: str


class ProgressParser:
    """Incremental command-specific output parser with bounded generic fallback."""

    def __init__(
        self,
        kind: str = "generic",
        *,
        started_at: float = 0.0,
        last_progress_at: float | None = None,
        max_fingerprints: int = MAX_LINE_FINGERPRINTS,
    ) -> None:
        self.kind = kind
        self.started_at = started_at
        self.last_progress_at = last_progress_at
        self.max_fingerprints = max_fingerprints

    def feed(self, chunk: str | bytes, now: float) -> bool:
        """Feed an incremental output chunk at timestamp ``now`` and return True if progress advanced."""
        raise NotImplementedError("task 3: ProgressParser.feed")

    def evaluate_health(
        self,
        now: float,
        *,
        started_at: float | None = None,
        progress_window_seconds: float = DEFAULT_PROGRESS_WINDOW_SECONDS,
        expected_duration_seconds: float = DEFAULT_EXPECTED_DURATION_SECONDS,
    ) -> tuple[str, tuple[str, ...]]:
        """Return ``(health_state, breach_reasons)`` for the job at timestamp ``now``."""
        raise NotImplementedError("task 3: ProgressParser.evaluate_health")

    def to_dict(self) -> dict[str, Any]:
        """Serialize incremental parser state for persistence in ``jobs.parser_state``."""
        raise NotImplementedError("task 3: ProgressParser.to_dict")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProgressParser:
        """Restore a ``ProgressParser`` from serialized ``jobs.parser_state`` data."""
        raise NotImplementedError("task 3: ProgressParser.from_dict")


def select_parser_kind(argv: Sequence[str]) -> str:
    """Select the command-specific progress parser kind (`pytest`, `js`, `cargo`, `install`, `generic`) from ``argv``."""
    raise NotImplementedError("task 3: select_parser_kind")


def build_owned_command_key(
    repo_root: str,
    argv: Sequence[str],
    *,
    relative_cwd: str = "",
    platform_tag: str | None = None,
    toolchain_group: str | None = None,
    env_settings: Mapping[str, str] | None = None,
    secret_key: bytes | None = None,
) -> tuple[str, str]:
    """Return ``(versioned_command_key, redacted_command_display)`` for an owned job launch."""
    raise NotImplementedError("task 3: build_owned_command_key")


def estimate_job_timing(
    db: DB,
    repo_root: str,
    command_key: str,
    *,
    command_display: str = "",
    expected_duration_override: float | None = None,
    progress_window_override: float | None = None,
    wait_budget_minutes: float | None = None,
    now: float | None = None,
) -> DurationEstimate:
    """Compute expected duration and progress window from overrides, the last 20 owned runs, or fallback budget."""
    raise NotImplementedError("task 3: estimate_job_timing")


def record_owned_job_history(
    db: DB,
    job: Job,
    *,
    now: float | None = None,
) -> bool:
    """Record a completed successful owned job's duration and max progress gap, and age out samples older than 90 days."""
    raise NotImplementedError("task 3: record_owned_job_history")


__all__ = [
    "DEFAULT_EXPECTED_DURATION_SECONDS",
    "DEFAULT_PROGRESS_WINDOW_SECONDS",
    "DurationEstimate",
    "HEADROOM_FACTOR",
    "HISTORY_RETENTION_DAYS",
    "HISTORY_SAMPLE_LIMIT",
    "HISTORY_SAMPLE_MIN",
    "MAX_LINE_FINGERPRINTS",
    "MIN_EXPECTED_DURATION_SECONDS",
    "OWNED_JOB_KEY_PREFIX",
    "OWNED_JOB_KEY_VERSION",
    "PARSER_KINDS",
    "ProgressParser",
    "ProgressUpdate",
    "build_owned_command_key",
    "estimate_job_timing",
    "record_owned_job_history",
    "select_parser_kind",
]
