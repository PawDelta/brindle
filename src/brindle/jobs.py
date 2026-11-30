"""Daemon-owned and adopted jobs: data model, DB accessors, and task entry points.

See ``docs/design/jobs.md`` and ``docs/design/jobs-interfaces.md`` for the six
parallel build tasks that fill in the non-trivial functions below.
"""

from __future__ import annotations

import enum
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from brindle.db import (
    OWNED_JOB_KEY_PREFIX,
    OWNED_JOB_KEY_VERSION,
    WAIT_KINDS,
    AgentWait,
    BackgroundCommandRun,
    DB,
)

if TYPE_CHECKING:
    from brindle.jobs_progress import ProgressUpdate


class JobLifecycle(str, enum.Enum):
    """Process lifecycle state of a job, tracked separately from health."""

    RESERVED = "reserved"
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    KILLED = "killed"
    LOST = "lost"
    ABANDONED = "abandoned"
    REFUSED = "refused"

    @property
    def is_live(self) -> bool:
        return self.value in LIVE_LIFECYCLES

    @property
    def is_active(self) -> bool:
        return self.value in ACTIVE_LIFECYCLES

    @property
    def is_terminal(self) -> bool:
        return self.value in TERMINAL_LIFECYCLES


class JobHealth(str, enum.Enum):
    """Health state of an active job, evaluated from progress and deadline windows."""

    STARTING = "starting"
    HEALTHY = "healthy"
    STALE = "stale"
    OVERDUE = "overdue"
    STALE_AND_OVERDUE = "stale_and_overdue"


class IncidentRung(str, enum.Enum):
    """Escalation recipient rung for an unresolved health incident."""

    OWNER = "owner"
    SUPERVISOR = "supervisor"
    PERSON = "person"


LIVE_LIFECYCLES: frozenset[str] = frozenset({
    JobLifecycle.RESERVED.value,
    JobLifecycle.STARTING.value,
    JobLifecycle.RUNNING.value,
})
ACTIVE_LIFECYCLES: frozenset[str] = frozenset({
    JobLifecycle.STARTING.value,
    JobLifecycle.RUNNING.value,
})
TERMINAL_LIFECYCLES: frozenset[str] = frozenset({
    JobLifecycle.SUCCEEDED.value,
    JobLifecycle.FAILED.value,
    JobLifecycle.KILLED.value,
    JobLifecycle.LOST.value,
    JobLifecycle.ABANDONED.value,
    JobLifecycle.REFUSED.value,
})

OWNER_TO_SUPERVISOR_SECONDS = 120.0
SUPERVISOR_TO_PERSON_SECONDS = 300.0
POLL_MAX_BYTES_PER_JOB = 4096
POLL_MAX_BYTES_PER_TICK = 262144


@dataclass
class Job:
    """Persisted record of a job in the ``jobs`` table."""

    id: str
    owner_agent_id: str
    workspace_id: str
    request_key: str
    command_key: str
    command_display: str
    cwd: str
    created_at: float
    expected_duration_seconds: float = 1200.0
    progress_window_seconds: float = 90.0
    lifecycle: str = JobLifecycle.RESERVED.value
    health: str = JobHealth.STARTING.value
    repo_root: str = ""
    source: str = "owned"
    request_digest: str = ""
    parser_kind: str = "generic"
    policy_digest: str = ""
    receipt_state: str = "reserved"
    reservation_expires_at: float | None = None
    receipt_acked_at: float | None = None
    wrapper_id: str | None = None
    wrapper_state_path: str | None = None
    pid: int | None = None
    pgid: int | None = None
    process_created_at: float | None = None
    boot_id: str | None = None
    log_path: str | None = None
    log_inode: int | None = None
    log_cursor: int = 0
    log_truncated: int = 0
    parser_state: str | None = None
    max_progress_gap_seconds: float | None = None
    started_at: float | None = None
    last_progress_at: float | None = None
    last_output_at: float | None = None
    checked_at: float | None = None
    estimate_source: str = "default"
    due_at: float | None = None
    health_reasons: str = "[]"
    incident_generation: int = 0
    stale_recovered: int = 0
    finished_at: float | None = None
    exit_code: int | None = None
    term_signal: int | None = None
    failure_reason: str | None = None
    kill_requested_at: float | None = None
    kill_requested_by: str | None = None

    @property
    def is_live(self) -> bool:
        return self.lifecycle in LIVE_LIFECYCLES

    @property
    def is_active(self) -> bool:
        return self.lifecycle in ACTIVE_LIFECYCLES

    @property
    def is_terminal(self) -> bool:
        return self.lifecycle in TERMINAL_LIFECYCLES

    @property
    def reasons(self) -> tuple[str, ...]:
        try:
            items = json.loads(self.health_reasons) if self.health_reasons else []
        except (ValueError, TypeError):
            return ()
        return tuple(str(x) for x in items) if isinstance(items, list) else ()


@dataclass
class JobIncident:
    """Persisted health incident and escalation state in ``job_incidents``."""

    id: int
    job_id: str
    generation: int
    reasons: str
    rung: str
    opened_at: float
    due_at: float
    recipient_id: str | None = None
    rung_state: str = "pending"
    unavailable_reasons: str = "{}"
    owner_delivered_at: float | None = None
    supervisor_delivered_at: float | None = None
    person_delivered_at: float | None = None
    delivered_at: float | None = None
    acknowledged_at: float | None = None
    resolved_at: float | None = None
    resolution_reason: str | None = None
    delivery_keys: str = "{}"
    owner_delivery_key: str | None = None
    supervisor_delivery_key: str | None = None
    person_delivery_key: str | None = None

    @property
    def is_resolved(self) -> bool:
        return self.resolved_at is not None

    @property
    def reason_list(self) -> tuple[str, ...]:
        try:
            items = json.loads(self.reasons) if self.reasons else []
        except (ValueError, TypeError):
            return ()
        return tuple(str(x) for x in items) if isinstance(items, list) else ()

    @property
    def delivery_key_map(self) -> dict[str, str]:
        try:
            data = json.loads(self.delivery_keys) if self.delivery_keys else {}
        except (ValueError, TypeError):
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


# === Shared trivial DB accessors ===


def add_job(db: DB, job: Job) -> Job:
    """Insert ``job`` into ``jobs`` and return the persisted row."""
    return db.add_job(job)


def get_job(db: DB, job_id: str) -> Job | None:
    """Fetch ``job_id`` from ``jobs``, or None if absent."""
    return db.get_job(job_id)


def get_job_by_request_key(db: DB, owner_agent_id: str, request_key: str) -> Job | None:
    """Fetch ``owner_agent_id``'s job for ``request_key``, or None."""
    return db.get_job_by_request_key(owner_agent_id, request_key)


def list_jobs(
    db: DB,
    *,
    owner_agent_id: str | None = None,
    workspace_id: str | None = None,
    lifecycles: Sequence[str] | None = None,
) -> list[Job]:
    """List jobs matching optional owner, workspace, and lifecycle filters."""
    return db.list_jobs(
        owner_agent_id=owner_agent_id,
        workspace_id=workspace_id,
        lifecycles=tuple(lifecycles) if lifecycles is not None else None,
    )


def list_active_jobs(db: DB, *, due_before: float | None = None) -> list[Job]:
    """List active (`starting` or `running`) jobs, optionally due by ``due_before``."""
    return db.list_active_jobs(due_before=due_before)


def update_job(db: DB, job_id: str, **updates: object) -> Job | None:
    """Update fields on ``job_id`` and return the refreshed ``Job``."""
    return db.update_job(job_id, **updates)


def delete_unreferenced_job(db: DB, job_id: str) -> bool:
    """Delete ``job_id`` only when no ``agent_waits`` row references it."""
    return db.delete_unreferenced_job(job_id)


def add_job_incident(db: DB, incident: JobIncident) -> JobIncident:
    """Insert ``incident`` into ``job_incidents`` and return the persisted row."""
    return db.add_job_incident(incident)


def get_job_incident(db: DB, job_id: str, generation: int | None = None) -> JobIncident | None:
    """Fetch a specific ``(job_id, generation)`` incident or the latest for ``job_id``."""
    return db.get_job_incident(job_id, generation=generation)


def get_open_job_incident(db: DB, job_id: str) -> JobIncident | None:
    """Fetch the unresolved incident for ``job_id``, if any."""
    return db.get_open_job_incident(job_id)


def list_job_incidents(
    db: DB,
    *,
    job_id: str | None = None,
    open_only: bool = False,
    due_before: float | None = None,
) -> list[JobIncident]:
    """List ``JobIncident`` rows matching optional job, open-state, and due-time filters."""
    return db.list_job_incidents(job_id=job_id, open_only=open_only, due_before=due_before)


def update_job_incident(db: DB, incident_id: int, **updates: object) -> JobIncident | None:
    """Update fields on ``job_incidents.id == incident_id`` and return the refreshed row."""
    return db.update_job_incident(incident_id, **updates)


def list_owned_command_runs(
    db: DB,
    repo_root: str,
    command_key: str,
    *,
    since: float | None = None,
    limit: int = 20,
) -> list[BackgroundCommandRun]:
    """Return up to ``limit`` versioned owned-job duration samples for ``(repo_root, command_key)``."""
    return db.list_owned_command_runs(repo_root, command_key, since=since, limit=limit)


# === Task 2 region: Reserve and launch through MCP ===


def compute_request_digest(
    argv: Sequence[str],
    cwd: str | None = None,
    expected_duration: float | None = None,
    progress_window: float | None = None,
) -> str:
    """Compute a deterministic digest of a ``run_job`` request payload for idempotency checks."""
    raise NotImplementedError("task 2: compute_request_digest")


def reserve_job(
    db: DB,
    owner_agent_id: str,
    argv: Sequence[str],
    *,
    request_key: str,
    cwd: str | None = None,
    expected_duration: float | None = None,
    progress_window: float | None = None,
    now: float | None = None,
) -> tuple[Job, bool]:
    """Create or reuse a bounded pending job reservation for ``(owner_agent_id, request_key)``.

    Returns ``(job, created)``. Reuses the existing receipt when the payload
    digest matches and rejects conflicting payloads for the same request key.
    """
    raise NotImplementedError("task 2: reserve_job")


def acknowledge_job_receipt(
    db: DB,
    job_id: str,
    *,
    owner_agent_id: str | None = None,
    now: float | None = None,
) -> Job:
    """Record that the MCP transport confirmed writing the receipt and release launch off the reply path."""
    raise NotImplementedError("task 2: acknowledge_job_receipt")


def abandon_job_reservation(
    db: DB,
    job_id: str,
    *,
    reason: str = "cancelled_before_ack",
    now: float | None = None,
) -> Job | None:
    """Abandon an unacknowledged pending reservation on client disconnect, cancellation, or expiry."""
    raise NotImplementedError("task 2: abandon_job_reservation")


def expire_stale_reservations(db: DB, *, now: float | None = None) -> list[Job]:
    """Abandon pending reservations whose bounded acknowledgement lifetime has expired."""
    raise NotImplementedError("task 2: expire_stale_reservations")


def start_reserved_job(db: DB, job_id: str, *, now: float | None = None) -> Job:
    """Authorize, launch, and transition an acknowledged reservation to active or terminal state."""
    raise NotImplementedError("task 2: start_reserved_job")


def get_job_status(
    db: DB,
    caller_agent_id: str,
    job_id: str,
    *,
    tail_lines: int = 40,
    max_bytes: int = 8192,
) -> dict[str, Any]:
    """Return structured job status and a bounded plain-text output tail for an authorized caller."""
    raise NotImplementedError("task 2: get_job_status")


# === Task 3 region: Capture progress and extend duration history ===


def scan_job_output(
    db: DB,
    job: Job,
    *,
    max_bytes: int = POLL_MAX_BYTES_PER_JOB,
    now: float | None = None,
) -> ProgressUpdate:
    """Read up to ``max_bytes`` from ``job.log_path`` at ``job.log_cursor``, advance parser state, and evaluate health."""
    import time

    from brindle.jobs_progress import ProgressParser, ProgressUpdate

    job = db.get_job(job.id) or job
    now = time.time() if now is None else now
    if job.finished_at is not None:
        now = min(now, job.finished_at)
    start = now if job.started_at is None else job.started_at
    state = json.loads(job.parser_state or "{}")
    parser = (
        ProgressParser.from_dict(state) if "kind" in state else
        ProgressParser(job.parser_kind, started_at=start, last_progress_at=job.last_progress_at)
    )
    parser.started_at = start
    if job.max_progress_gap_seconds is not None:
        parser.max_progress_gap_seconds = job.max_progress_gap_seconds

    cursor, inode = job.log_cursor, job.log_inode
    truncated = bool(job.log_truncated)
    observed = at_end = advanced = False
    chunk = b""
    if job.log_path and not state.get("history_recorded"):
        chunk, observed_inode, at_end, incomplete = _read_job_log(job, max_bytes)
        truncated |= incomplete
        if observed_inode is not None:
            inode = observed_inode
            cursor += len(chunk)
            observed = at_end or bool(chunk)
            advanced = parser.feed(chunk, now, final=job.is_terminal and at_end)

    health, reasons = parser.evaluate_health(
        now,
        progress_window_seconds=job.progress_window_seconds,
        expected_duration_seconds=job.expected_duration_seconds,
    )
    if job.is_terminal:
        health, reasons = job.health, job.reasons
    gap = parser.max_progress_gap_seconds
    stored_gap = gap if observed else job.max_progress_gap_seconds
    if job.is_terminal and not state.get("history_recorded"):
        # A partial terminal scan retains the parser's gap for the next scan,
        # but it cannot yield a history sample until the capture reaches EOF.
        stored_gap = gap if observed and at_end else None

    if chunk or (job.is_terminal and observed and at_end):
        state.update(parser.to_dict())
    reasons_json = json.dumps(reasons)
    with db.tx() as conn:
        saved = conn.execute(
            "UPDATE jobs SET log_cursor=?, log_inode=?, log_truncated=?, parser_state=?, "
            "last_progress_at=?, last_output_at=?, max_progress_gap_seconds=?, checked_at=?, "
            "health=?, health_reasons=? WHERE id=? AND lifecycle=? AND log_cursor=? "
            "AND parser_state IS ? AND checked_at IS ? AND log_path IS ? "
            "AND log_inode IS ? AND log_truncated=?",
            (
                cursor, inode, truncated, json.dumps(state) if state else None,
                parser.last_progress_at, now if chunk else job.last_output_at, stored_gap, now,
                health, reasons_json, job.id, job.lifecycle, job.log_cursor, job.parser_state, job.checked_at,
                job.log_path, job.log_inode, job.log_truncated,
            ),
        )
        written = bool(saved.rowcount)
    if not written:
        current = db.get_job(job.id)
        if current is not None:
            return ProgressUpdate(
                False, current.last_progress_at, current.max_progress_gap_seconds or 0.0,
                current.health, current.reasons, current.log_cursor, bool(current.log_truncated),
            )
    return ProgressUpdate(advanced, parser.last_progress_at, gap, health, reasons, cursor, truncated)


def _read_job_log(job: Job, max_bytes: int) -> tuple[bytes, int | None, bool, bool]:
    """Read a bounded append-only log and report EOF or a broken cursor."""
    import os
    import stat

    try:
        fd = os.open(job.log_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb", buffering=0) as log:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode) or info.st_size < job.log_cursor
                or (job.log_inode is not None and info.st_ino != job.log_inode)
            ):
                return b"", None, False, True
            log.seek(job.log_cursor)
            chunk = log.read(max(0, max_bytes))
            at_end = job.log_cursor + len(chunk) >= info.st_size
            return chunk, info.st_ino, at_end, False
    except OSError:
        return b"", None, False, False


def record_job_completion_history(
    db: DB,
    job: Job,
    *,
    now: float | None = None,
) -> bool:
    """Record a completed successful owned job's duration and max progress gap into ``background_command_runs``."""
    from brindle.jobs_progress import record_owned_job_history

    current = db.get_job(job.id) or job
    if current.log_path and current.lifecycle == JobLifecycle.SUCCEEDED.value:
        # Finalize a partial record at EOF. The monitor supplies the byte
        # budget and must scan the log before it attempts to record history.
        scan_job_output(db, current, max_bytes=0, now=now)
        current = db.get_job(job.id) or current
    return record_owned_job_history(db, current, now=now)


# === Task 4 region: Link a job to the waiting-state layer ===


def wait_for_job(
    db: DB,
    agent_id: str,
    job_id: str,
    *,
    now: float | None = None,
) -> tuple[Job, AgentWait | None]:
    """Atomically verify ownership and terminal state, registering or reusing a ``kind='job'`` wait in ``agent_waits``.

    If ``job_id`` is already terminal, returns ``(job, None)`` immediately without
    inserting a wait. If a different wait is active on ``agent_id``, raises a conflict.
    """
    return db.register_job_wait(agent_id, job_id, now=now)


def resolve_job_wait(
    db: DB,
    job_id: str,
    *,
    now: float | None = None,
) -> bool:
    """Transactionally resolve an active ``kind='job'`` wait linked to ``job_id`` when the job reaches a terminal state."""
    from brindle.autopilot import WAIT_ENDED_HEAD

    return db.finish_job_wait(job_id, WAIT_ENDED_HEAD, now=now)


def format_job_wait_display(
    db: DB,
    wait: AgentWait,
    *,
    now: float | None = None,
) -> str | None:
    """Format a linked ``kind='job'`` wait for ``autopilot.agent_wait_display`` and status views."""
    from brindle.autopilot import agent_wait_display

    if wait.kind != "job" or wait.job_id is None:
        return None
    job = db.get_job(wait.job_id)
    if job is None or job.owner_agent_id != wait.agent_id:
        return None
    return agent_wait_display(wait, now=now)


# === Task 5 region: Monitor jobs and escalate ===


def open_or_advance_incident(
    db: DB,
    job: Job,
    reasons: Sequence[str],
    *,
    now: float | None = None,
) -> JobIncident | None:
    """Open a health incident on first stale/overdue observation or advance due owner -> supervisor -> person rungs."""
    raise NotImplementedError("task 5: open_or_advance_incident")


def resolve_job_incident(
    db: DB,
    job_id: str,
    *,
    reason: str,
    now: float | None = None,
) -> JobIncident | None:
    """Resolve an open incident on stale-only recovery or terminal completion and cancel future escalation messages."""
    raise NotImplementedError("task 5: resolve_job_incident")


def acknowledge_job_incident(
    db: DB,
    job_id: str,
    *,
    generation: int | None = None,
    actor: str | None = None,
    now: float | None = None,
) -> JobIncident | None:
    """Record recipient acknowledgement on an open incident without resolving it."""
    raise NotImplementedError("task 5: acknowledge_job_incident")


def monitor_active_jobs(
    db: DB,
    *,
    now: float | None = None,
    max_bytes_per_job: int = POLL_MAX_BYTES_PER_JOB,
    max_bytes_per_tick: int = POLL_MAX_BYTES_PER_TICK,
) -> list[JobIncident]:
    """Poll active owned jobs on the 30s cadence, batch SQLite cursor/health updates, and drive escalations."""
    raise NotImplementedError("task 5: monitor_active_jobs")


# === Task 6 region: One-step kill and recovery ===


def authorize_job_kill(
    db: DB,
    job: Job,
    *,
    caller_kind: str,
    caller_agent_id: str | None = None,
) -> bool:
    """Check whether the caller (`person`, `owner`, or `supervisor`) is authorized to kill ``job``."""
    raise NotImplementedError("task 6: authorize_job_kill")


def kill_job(
    db: DB,
    job_id: str,
    *,
    requested_by: str = "person",
    caller_agent_id: str | None = None,
    now: float | None = None,
) -> Job:
    """Execute one-step group termination on ``job_id`` after rechecking live ownership and group identity."""
    raise NotImplementedError("task 6: kill_job")


def kill_agent_wait(
    db: DB,
    agent_id: str,
    *,
    requested_by: str = "person",
    caller_agent_id: str | None = None,
    now: float | None = None,
) -> Job | bool:
    """Terminate an agent's active wait, routing linked job waits exclusively through ``kill_job`` without legacy PID fallback."""
    raise NotImplementedError("task 6: kill_agent_wait")


def recover_jobs_on_startup(
    db: DB,
    *,
    now: float | None = None,
) -> list[Job]:
    """Reconcile non-terminal jobs on daemon startup from verified wrapper records or mark them ``lost``."""
    raise NotImplementedError("task 6: recover_jobs_on_startup")


__all__ = [
    "ACTIVE_LIFECYCLES",
    "BackgroundCommandRun",
    "IncidentRung",
    "Job",
    "JobHealth",
    "JobIncident",
    "JobLifecycle",
    "LIVE_LIFECYCLES",
    "OWNED_JOB_KEY_PREFIX",
    "OWNED_JOB_KEY_VERSION",
    "OWNER_TO_SUPERVISOR_SECONDS",
    "POLL_MAX_BYTES_PER_JOB",
    "POLL_MAX_BYTES_PER_TICK",
    "SUPERVISOR_TO_PERSON_SECONDS",
    "TERMINAL_LIFECYCLES",
    "WAIT_KINDS",
    "abandon_job_reservation",
    "acknowledge_job_incident",
    "acknowledge_job_receipt",
    "add_job",
    "add_job_incident",
    "authorize_job_kill",
    "compute_request_digest",
    "delete_unreferenced_job",
    "expire_stale_reservations",
    "format_job_wait_display",
    "get_job",
    "get_job_by_request_key",
    "get_job_incident",
    "get_job_status",
    "get_open_job_incident",
    "kill_agent_wait",
    "kill_job",
    "list_active_jobs",
    "list_job_incidents",
    "list_jobs",
    "list_owned_command_runs",
    "monitor_active_jobs",
    "open_or_advance_incident",
    "record_job_completion_history",
    "recover_jobs_on_startup",
    "reserve_job",
    "resolve_job_incident",
    "resolve_job_wait",
    "scan_job_output",
    "start_reserved_job",
    "update_job",
    "update_job_incident",
    "wait_for_job",
]
