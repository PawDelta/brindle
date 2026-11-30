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
    kill_claim_id: str | None = None
    wrapper_birth: str | None = None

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

import hashlib  # noqa: E402
import math  # noqa: E402
from pathlib import Path  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import shlex  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

RESERVATION_TTL_SECONDS = 30.0

_pending_argv_lock = threading.RLock()
_pending_argv: dict[str, tuple[str, ...]] = {}
_pending_receipts: dict[str, int] = {}

_SECRET_FLAG_RE = re.compile(
    r"^(--?(?:token|api[-_]?key|secret|password|passwd|auth|bearer|credential)s?)(?:=(.*))?$",
    re.IGNORECASE,
)
_SECRET_ENV_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL)[A-Za-z0-9_]*)=(.*)$",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(r"^(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _normalize_argv(argv: Sequence[str]) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence) or len(argv) == 0:
        raise ValueError("argv must be a non-empty sequence of command arguments")
    items: list[str] = []
    for idx, item in enumerate(argv):
        if not isinstance(item, str):
            raise ValueError(f"argv[{idx}] must be a string")
        if idx == 0 and not item.strip():
            raise ValueError("argv[0] must be a non-empty executable name")
        items.append(item)
    return tuple(items)


def _normalize_cwd(cwd: str | None) -> str:
    if cwd is None:
        return "."
    if not isinstance(cwd, str):
        raise ValueError("cwd must be a string")
    cleaned = cwd.strip()
    return cleaned if cleaned else "."


def _validate_positive_optional(value: float | None, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive number")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be a positive finite number")
    return fval


def _confine_job_cwd(workspace_path: str, relative_cwd: str) -> str:
    from brindle import jobs_executor

    try:
        return jobs_executor.resolve_job_cwd(workspace_path, relative_cwd)
    except NotImplementedError:
        root = Path(workspace_path).resolve()
        candidate = Path(relative_cwd)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (root / candidate).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Working directory {relative_cwd!r} escapes the workspace root") from None
        return str(resolved)


def _redact_command_display(argv: Sequence[str]) -> str:
    redacted: list[str] = []
    redact_next = False
    for token in argv:
        if redact_next:
            redacted.append("<redacted>")
            redact_next = False
            continue
        flag_match = _SECRET_FLAG_RE.match(token)
        if flag_match:
            flag_name, inline_val = flag_match.group(1), flag_match.group(2)
            if inline_val is not None:
                redacted.append(f"{flag_name}=<redacted>")
            else:
                redacted.append(flag_name)
                redact_next = True
            continue
        env_match = _SECRET_ENV_RE.match(token)
        if env_match:
            redacted.append(f"{env_match.group(1)}=<redacted>")
            continue
        if _SECRET_VALUE_RE.match(token):
            redacted.append("<redacted>")
            continue
        redacted.append(token)
    return " ".join(shlex.quote(t) if any(ch.isspace() for ch in t) or not t else t for t in redacted)


def _fallback_parser_kind(argv: Sequence[str]) -> str:
    tokens = [Path(t).name.lower() for t in argv]
    if any(t in ("pytest", "py.test") for t in tokens):
        return "pytest"
    if any(t in ("vitest", "jest") for t in tokens):
        return "js"
    if tokens and tokens[0] == "cargo" and "test" in tokens[1:]:
        return "cargo"
    if any(t in ("npm", "pnpm", "yarn") for t in tokens) and any(
        t in ("install", "i", "ci", "add") for t in tokens
    ):
        return "install"
    return "generic"


def _notify_owner_job_failure(db: DB, owner_agent_id: str, job: Job) -> None:
    reason = job.failure_reason or job.lifecycle
    body = f"Job {job.id} ({job.command_display}) {job.lifecycle}: {reason}"
    try:
        from brindle import agents

        agents.send_message(db, owner_agent_id, body, sender_id=None)
    except Exception:  # noqa: BLE001
        try:
            db.enqueue(owner_agent_id, body, None)
        except Exception:  # noqa: BLE001
            pass


def compute_request_digest(
    argv: Sequence[str],
    cwd: str | None = None,
    expected_duration: float | None = None,
    progress_window: float | None = None,
) -> str:
    """Compute a deterministic digest of a ``run_job`` request payload for idempotency checks."""
    norm_argv = _normalize_argv(argv)
    norm_cwd = _normalize_cwd(cwd)
    norm_expected = _validate_positive_optional(expected_duration, "expected_duration")
    norm_window = _validate_positive_optional(progress_window, "progress_window")
    payload = json.dumps(
        {
            "argv": list(norm_argv),
            "cwd": norm_cwd,
            "expected_duration": norm_expected,
            "progress_window": norm_window,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
    ts = time.time() if now is None else float(now)
    if not isinstance(owner_agent_id, str) or not owner_agent_id.strip():
        raise ValueError("owner_agent_id is required")
    agent = db.get_agent(owner_agent_id)
    if agent is None:
        raise ValueError(f"Unknown owner agent: {owner_agent_id}")
    ws = db.get_workspace(agent.workspace_id)
    if ws is None:
        raise ValueError(f"Unknown workspace for agent {owner_agent_id}")
    if not isinstance(request_key, str) or not request_key.strip():
        raise ValueError("request_key is required")
    clean_key = request_key.strip()

    norm_argv = _normalize_argv(argv)
    norm_cwd = _normalize_cwd(cwd)
    norm_expected = _validate_positive_optional(expected_duration, "expected_duration")
    norm_window = _validate_positive_optional(progress_window, "progress_window")
    _confine_job_cwd(ws.path, norm_cwd)
    digest = compute_request_digest(
        norm_argv,
        cwd=norm_cwd,
        expected_duration=norm_expected,
        progress_window=norm_window,
    )

    from brindle import jobs_progress

    try:
        command_key, command_display = jobs_progress.build_owned_command_key(
            ws.repo_root,
            norm_argv,
            relative_cwd=norm_cwd,
        )
    except NotImplementedError:
        command_display = _redact_command_display(norm_argv)
        raw_key = json.dumps(
            {"repo_root": ws.repo_root, "cwd": norm_cwd, "argv": list(norm_argv)},
            sort_keys=True,
            separators=(",", ":"),
        )
        command_key = f"{OWNED_JOB_KEY_PREFIX}{hashlib.sha256(raw_key.encode('utf-8')).hexdigest()[:16]}"

    try:
        parser_kind = jobs_progress.select_parser_kind(norm_argv)
    except NotImplementedError:
        parser_kind = _fallback_parser_kind(norm_argv)

    try:
        est = jobs_progress.estimate_job_timing(
            db,
            ws.repo_root,
            command_key,
            command_display=command_display,
            expected_duration_override=norm_expected,
            progress_window_override=norm_window,
            now=ts,
        )
        exp_dur = est.expected_duration_seconds
        prog_win = est.progress_window_seconds
        est_source = est.source
    except NotImplementedError:
        exp_dur = norm_expected if norm_expected is not None else 1200.0
        prog_win = norm_window if norm_window is not None else 90.0
        est_source = "override" if (norm_expected is not None or norm_window is not None) else "default"

    job_id = f"job-{secrets.token_hex(6)}"
    candidate = Job(
        id=job_id,
        owner_agent_id=agent.id,
        workspace_id=ws.id,
        repo_root=ws.repo_root,
        source="owned",
        request_key=clean_key,
        request_digest=digest,
        command_key=command_key,
        command_display=command_display,
        parser_kind=parser_kind,
        cwd=norm_cwd,
        created_at=ts,
        expected_duration_seconds=exp_dur,
        progress_window_seconds=prog_win,
        estimate_source=est_source,
        lifecycle=JobLifecycle.RESERVED.value,
        health=JobHealth.STARTING.value,
        receipt_state="reserved",
        reservation_expires_at=ts + RESERVATION_TTL_SECONDS,
    )
    with _pending_argv_lock:
        expire_stale_reservations(db, now=ts)
        persisted, created = db.reserve_or_get_job(candidate)
        if created:
            _pending_argv[persisted.id] = norm_argv
            _pending_receipts[persisted.id] = 1
            return persisted, True
        if persisted.request_digest and persisted.request_digest != digest:
            raise ValueError(f"Conflicting payload for request_key {clean_key!r}")
        if persisted.lifecycle == JobLifecycle.ABANDONED.value or persisted.receipt_state == "abandoned":
            raise ValueError(f"Reservation for request_key {clean_key!r} was abandoned")
        if persisted.lifecycle == JobLifecycle.RESERVED.value and persisted.receipt_state == "reserved":
            _pending_argv.setdefault(persisted.id, norm_argv)
            _pending_receipts[persisted.id] = max(1, _pending_receipts.get(persisted.id, 1)) + 1
        return persisted, False


def _commit_job_receipt_ack(
    db: DB,
    job_id: str,
    *,
    owner_agent_id: str | None = None,
    now: float | None = None,
) -> tuple[Job, bool]:
    ts = time.time() if now is None else float(now)
    with _pending_argv_lock:
        job = db.get_job(job_id)
        if job is None:
            raise ValueError(f"Unknown job: {job_id}")
        if owner_agent_id is not None and job.owner_agent_id != owner_agent_id:
            raise PermissionError(f"Agent {owner_agent_id} does not own job {job_id}")
        if job.receipt_state == "acknowledged":
            _pending_receipts.pop(job_id, None)
            return job, False
        if job.lifecycle == JobLifecycle.ABANDONED.value or job.receipt_state == "abandoned":
            raise ValueError(f"Job {job_id} reservation was abandoned")
        if job.reservation_expires_at is not None and ts >= job.reservation_expires_at:
            abandon_job_reservation(db, job_id, reason="reservation_expired", now=ts)
            raise ValueError(f"Job {job_id} reservation expired before acknowledgement")

        acked, transitioned = db.acknowledge_job_receipt_row(job_id, ts)
        if acked is None:
            raise ValueError(f"Unknown job: {job_id}")
        if transitioned or acked.receipt_state == "acknowledged":
            _pending_receipts.pop(job_id, None)
        if not transitioned:
            if acked.receipt_state == "acknowledged":
                return acked, False
            raise ValueError(f"Job {job_id} reservation could not be acknowledged")
        return acked, True


def acknowledge_job_receipt(
    db: DB,
    job_id: str,
    *,
    owner_agent_id: str | None = None,
    now: float | None = None,
) -> Job:
    """Record that the MCP transport confirmed writing the receipt and release launch off the reply path."""
    ts = time.time() if now is None else float(now)
    acked, transitioned = _commit_job_receipt_ack(
        db,
        job_id,
        owner_agent_id=owner_agent_id,
        now=ts,
    )
    if not transitioned:
        return acked
    return start_reserved_job(db, job_id, now=ts)


def abandon_job_reservation(
    db: DB,
    job_id: str,
    *,
    reason: str = "cancelled_before_ack",
    now: float | None = None,
) -> Job | None:
    """Abandon an unacknowledged pending reservation on client disconnect, cancellation, or expiry."""
    ts = time.time() if now is None else float(now)
    with _pending_argv_lock:
        job = db.get_job(job_id)
        if job is None:
            _pending_argv.pop(job_id, None)
            _pending_receipts.pop(job_id, None)
            return None
        if job.lifecycle != JobLifecycle.RESERVED.value or job.receipt_state == "acknowledged":
            _pending_receipts.pop(job_id, None)
            return job
        if reason != "reservation_expired":
            remaining = _pending_receipts.get(job_id, 0)
            if remaining > 1:
                _pending_receipts[job_id] = remaining - 1
                return job
        abandoned, transitioned = db.abandon_job_reservation_row(job_id, reason or "cancelled_before_ack", ts)
        if abandoned is None or transitioned or abandoned.lifecycle == JobLifecycle.ABANDONED.value:
            _pending_argv.pop(job_id, None)
            _pending_receipts.pop(job_id, None)
        return abandoned


def expire_stale_reservations(db: DB, *, now: float | None = None) -> list[Job]:
    """Abandon pending reservations whose bounded acknowledgement lifetime has expired."""
    ts = time.time() if now is None else float(now)
    with _pending_argv_lock:
        expired = db.list_expired_job_reservations(ts)
        abandoned: list[Job] = []
        for job in expired:
            updated = abandon_job_reservation(db, job.id, reason="reservation_expired", now=ts)
            if updated is not None and updated.lifecycle == JobLifecycle.ABANDONED.value:
                abandoned.append(updated)
        return abandoned


def start_reserved_job(db: DB, job_id: str, *, now: float | None = None) -> Job:
    """Authorize, launch, and transition an acknowledged reservation to active or terminal state."""
    ts = time.time() if now is None else float(now)
    with _pending_argv_lock:
        job = db.get_job(job_id)
        if job is None:
            raise ValueError(f"Unknown job: {job_id}")
        if job.lifecycle == JobLifecycle.ABANDONED.value or job.receipt_state == "abandoned":
            raise ValueError(f"Job {job_id} reservation was abandoned")
        if job.lifecycle != JobLifecycle.RESERVED.value:
            return job
        if job.receipt_state != "acknowledged":
            if job.reservation_expires_at is not None and ts >= job.reservation_expires_at:
                abandon_job_reservation(db, job_id, reason="reservation_expired", now=ts)
                raise ValueError(f"Job {job_id} reservation expired before launch")
            raise ValueError(f"Job {job_id} receipt has not been acknowledged")

        claimed_job, claimed = db.claim_job_launch(job_id)
        if claimed_job is None:
            raise ValueError(f"Unknown job: {job_id}")
        if not claimed:
            return claimed_job

        _pending_receipts.pop(job_id, None)
        argv = _pending_argv.pop(job_id, None)
    if argv is None:
        failed = db.update_job(
            job_id,
            lifecycle=JobLifecycle.FAILED.value,
            finished_at=ts,
            failure_reason="launch_argv_unavailable",
        )
        _notify_owner_job_failure(db, claimed_job.owner_agent_id, failed or claimed_job)
        return failed or claimed_job

    agent = db.get_agent(claimed_job.owner_agent_id)
    ws = db.get_workspace(claimed_job.workspace_id)
    if agent is None or ws is None:
        failed = db.update_job(
            job_id,
            lifecycle=JobLifecycle.FAILED.value,
            finished_at=ts,
            failure_reason="owner_or_workspace_missing",
        )
        _notify_owner_job_failure(db, claimed_job.owner_agent_id, failed or claimed_job)
        return failed or claimed_job

    from brindle import jobs_executor

    try:
        admission = jobs_executor.authorize_job_launch(db, agent, ws, argv, cwd=claimed_job.cwd)
    except Exception as exc:  # noqa: BLE001
        refused = db.update_job(
            job_id,
            lifecycle=JobLifecycle.REFUSED.value,
            finished_at=ts,
            failure_reason=str(exc) or type(exc).__name__,
        )
        _notify_owner_job_failure(db, agent.id, refused or claimed_job)
        return refused or claimed_job

    if not admission.allowed:
        refused = db.update_job(
            job_id,
            lifecycle=JobLifecycle.REFUSED.value,
            finished_at=ts,
            failure_reason=admission.reason or "admission_refused",
            policy_digest=admission.policy_digest or claimed_job.policy_digest,
        )
        _notify_owner_job_failure(db, agent.id, refused or claimed_job)
        return refused or claimed_job

    policy_digest = admission.policy_digest or (
        admission.environment.policy_digest if admission.environment else claimed_job.policy_digest
    )
    try:
        launched = jobs_executor.launch_confined_job(db, claimed_job, admission)
    except Exception as exc:  # noqa: BLE001
        term_lifecycle = JobLifecycle.REFUSED.value if isinstance(exc, PermissionError) else JobLifecycle.FAILED.value
        with db.tx():
            current = db.get_job(job_id)
            if current is not None and current.is_terminal and current.lifecycle != JobLifecycle.REFUSED.value:
                return current
            failed = db.update_job(
                job_id,
                lifecycle=term_lifecycle,
                policy_digest=policy_digest,
                finished_at=ts,
                failure_reason=str(exc) or type(exc).__name__,
            )
        _notify_owner_job_failure(db, agent.id, failed or claimed_job)
        return failed or claimed_job

    started_at = float(launched.started_at) if launched.started_at is not None else ts
    due_at = started_at + min(claimed_job.progress_window_seconds, claimed_job.expected_duration_seconds)
    with db.tx():
        live = db.get_job(job_id)
        if live is None or live.is_terminal:
            return live or claimed_job
        running = db.update_job(
            job_id,
            lifecycle=JobLifecycle.RUNNING.value,
            health=JobHealth.STARTING.value,
            policy_digest=policy_digest,
            wrapper_id=launched.wrapper_id,
            wrapper_state_path=launched.wrapper_state_path,
            pid=launched.pid,
            pgid=launched.pgid,
            process_created_at=launched.process_created_at,
            boot_id=launched.boot_id,
            log_path=launched.log_path,
            log_inode=launched.log_inode,
            started_at=started_at,
            due_at=due_at,
        )
    return running or claimed_job


def _can_read_job(db: DB, caller_agent_id: str, job: Job) -> bool:
    if not isinstance(caller_agent_id, str) or not caller_agent_id.strip():
        return False
    if caller_agent_id == job.owner_agent_id:
        return True
    seen: set[str] = set()
    cur = db.get_agent(job.owner_agent_id)
    while cur is not None and cur.parent_id and cur.parent_id not in seen:
        if cur.parent_id == caller_agent_id:
            return True
        seen.add(cur.parent_id)
        cur = db.get_agent(cur.parent_id)
    return False


def _read_plain_output_tail(log_path: str | None, *, tail_lines: int, max_bytes: int) -> tuple[str, bool]:
    if not log_path:
        return "", False
    path = Path(log_path)
    try:
        if not path.is_file():
            return "", False
        size = path.stat().st_size
        bounded_bytes = max(0, min(int(max_bytes), 65536))
        bounded_lines = max(0, min(int(tail_lines), 500))
        if bounded_bytes == 0 or bounded_lines == 0 or size == 0:
            return "", size > 0 and (bounded_bytes == 0 or bounded_lines == 0)
        offset = max(0, size - bounded_bytes)
        with path.open("rb") as f:
            if offset > 0:
                f.seek(offset)
            raw = f.read(bounded_bytes)
    except OSError:
        return "", False

    text = raw.decode("utf-8", errors="replace")
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(ch for ch in text if ch in ("\n", "\t") or (ord(ch) >= 32 and ord(ch) != 127))
    lines = cleaned.splitlines()
    if offset > 0 and lines:
        lines = lines[1:] if len(lines) > bounded_lines else lines
    truncated = offset > 0 or len(lines) > bounded_lines
    tail = "\n".join(lines[-bounded_lines:]) if lines else ""
    return tail, truncated


def get_job_status(
    db: DB,
    caller_agent_id: str,
    job_id: str,
    *,
    tail_lines: int = 40,
    max_bytes: int = 8192,
) -> dict[str, Any]:
    """Return structured job status and a bounded plain-text output tail for an authorized caller."""
    job = db.get_job(job_id)
    if job is None:
        raise ValueError(f"Unknown job: {job_id}")
    if not _can_read_job(db, caller_agent_id, job):
        raise PermissionError(f"Agent {caller_agent_id!r} is not authorized to read job {job_id}")
    output_tail, tail_truncated = _read_plain_output_tail(
        job.log_path,
        tail_lines=tail_lines,
        max_bytes=max_bytes,
    )
    return {
        "job_id": job.id,
        "id": job.id,
        "owner_agent_id": job.owner_agent_id,
        "workspace_id": job.workspace_id,
        "request_key": job.request_key,
        "command_display": job.command_display,
        "cwd": job.cwd,
        "lifecycle": job.lifecycle,
        "health": job.health,
        "health_reasons": list(job.reasons),
        "receipt_state": job.receipt_state,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "last_progress_at": job.last_progress_at,
        "last_output_at": job.last_output_at,
        "finished_at": job.finished_at,
        "expected_duration_seconds": job.expected_duration_seconds,
        "progress_window_seconds": job.progress_window_seconds,
        "estimate_source": job.estimate_source,
        "exit_code": job.exit_code,
        "term_signal": job.term_signal,
        "failure_reason": job.failure_reason,
        "output_tail": output_tail,
        "tail": output_tail,
        "log_truncated": bool(job.log_truncated) or tail_truncated,
    }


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

    from brindle.jobs_progress import ProgressUpdate

    job = db.get_job(job.id) or job
    now = time.time() if now is None else now
    progress, values = _observe_job_output(job, max_bytes, now)
    with db.tx() as conn:
        written = _write_job_output(conn, values)
    if not written:
        current = db.get_job(job.id)
        if current is not None:
            return ProgressUpdate(
                False, current.last_progress_at, current.max_progress_gap_seconds or 0.0,
                current.health, current.reasons, current.log_cursor, bool(current.log_truncated),
            )
    return progress


def _observe_job_output(
    job: Job, max_bytes: int, now: float, *, defer_staleness: bool = False,
) -> tuple[ProgressUpdate, tuple[Any, ...]]:
    """Read and parse output outside the write transaction."""
    from brindle.jobs_progress import ProgressParser, ProgressUpdate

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
    log_size = None
    chunk = b""
    if job.log_path and not state.get("history_recorded"):
        chunk, observed_inode, log_size, incomplete = _read_job_log(job, max_bytes)
        truncated |= incomplete
        if observed_inode is not None:
            inode = observed_inode
            cursor += len(chunk)
            at_end = log_size is not None and cursor >= log_size
            observed = at_end or bool(chunk)
            advanced = parser.feed(chunk, now, final=job.is_terminal and at_end)

    if advanced or at_end:
        state.pop("stale_observation_end", None)
    health, reasons = parser.evaluate_health(
        now,
        progress_window_seconds=job.progress_window_seconds,
        expected_duration_seconds=job.expected_duration_seconds,
    )
    if job.is_terminal:
        health, reasons = job.health, job.reasons
    elif defer_staleness and "stale" in reasons and log_size is not None and cursor < log_size:
        # Check the bytes present at the first stale observation. Continued
        # appends cannot move that boundary, and the deadline still applies.
        if cursor < state.setdefault("stale_observation_end", log_size):
            health, reasons = parser.evaluate_health(
                now,
                progress_window_seconds=float("inf"),
                expected_duration_seconds=job.expected_duration_seconds,
            )
    gap = parser.max_progress_gap_seconds
    stored_gap = gap if observed else job.max_progress_gap_seconds
    if job.is_terminal and not state.get("history_recorded"):
        # A partial terminal scan retains the parser's gap for the next scan,
        # but it cannot yield a history sample until the capture reaches EOF.
        stored_gap = gap if observed and at_end else None

    if chunk or (job.is_terminal and observed and at_end):
        state.update(parser.to_dict())
    values = (
        cursor, inode, truncated, json.dumps(state) if state else None,
        parser.last_progress_at, now if chunk else job.last_output_at, stored_gap, now,
        health, json.dumps(reasons), job.id, job.lifecycle, job.log_cursor, job.parser_state, job.checked_at,
        job.log_path, job.log_inode, job.log_truncated,
    )
    return ProgressUpdate(advanced, parser.last_progress_at, gap, health, reasons, cursor, truncated), values


def _write_job_output(conn, values: tuple[Any, ...]) -> bool:
    """Persist the observation if its source row and cursor still match."""
    return bool(conn.execute(
        "UPDATE jobs SET log_cursor=?, log_inode=?, log_truncated=?, parser_state=?, "
        "last_progress_at=?, last_output_at=?, max_progress_gap_seconds=?, checked_at=?, "
        "health=?, health_reasons=? WHERE id=? AND lifecycle=? AND log_cursor=? "
        "AND parser_state IS ? AND checked_at IS ? AND log_path IS ? "
        "AND log_inode IS ? AND log_truncated=?",
        values,
    ).rowcount)


def _read_job_log(job: Job, max_bytes: int) -> tuple[bytes, int | None, int | None, bool]:
    """Read a bounded append-only log and report its size or a broken cursor."""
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
                return b"", None, None, True
            log.seek(job.log_cursor)
            chunk = log.read(max(0, max_bytes))
            return chunk, info.st_ino, info.st_size, False
    except OSError:
        return b"", None, None, False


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

JOB_MONITOR_INTERVAL = 30.0
_NEXT_RUNG = {
    IncidentRung.OWNER: IncidentRung.SUPERVISOR,
    IncidentRung.SUPERVISOR: IncidentRung.PERSON,
}
_RUNG_DELAY = {
    IncidentRung.OWNER: OWNER_TO_SUPERVISOR_SECONDS,
    IncidentRung.SUPERVISOR: SUPERVISOR_TO_PERSON_SECONDS,
    IncidentRung.PERSON: 0.0,
}


def _close_job_incident(db: DB, incident: JobIncident, reason: str, now: float) -> None:
    db.conn.execute(
        "UPDATE job_incidents SET resolved_at=?, resolution_reason=? WHERE id=?",
        (now, reason, incident.id),
    )
    if reason == "progress" and incident.reason_list == ("stale",):
        db.conn.execute("UPDATE jobs SET stale_recovered=1 WHERE id=?", (incident.job_id,))


def open_or_advance_incident(
    db: DB,
    job: Job,
    reasons: Sequence[str],
    *,
    now: float | None = None,
) -> JobIncident | None:
    """Settle at most one due rung, atomically with its durable inbox wake."""
    import time

    from brindle import bus

    now = time.time() if now is None else now
    recipient = None
    message_id = None
    moved = False
    closed = False
    with db.tx() as conn:
        current = db.get_job(job.id)
        if current is None or current.source != "owned" or not current.is_active:
            return None
        if current.checked_at != job.checked_at:
            reasons = current.reasons
        incident = db.get_job_incident(job.id)
        if incident is None or incident.is_resolved:
            if not reasons or (incident is not None and not current.stale_recovered):
                return None
            generation = 1 if incident is None else incident.generation + 1
            conn.execute(
                "INSERT INTO job_incidents (job_id, generation, reasons, rung, opened_at, due_at) "
                "VALUES (?,?,?,?,?,?)",
                (job.id, generation, json.dumps(list(reasons)), IncidentRung.OWNER, now, now),
            )
            conn.execute(
                "UPDATE jobs SET incident_generation=?, stale_recovered=0 WHERE id=?",
                (generation, job.id),
            )
            incident = db.get_job_incident(job.id, generation)
            assert incident is not None
        else:
            # Preserve the observed breaches for this generation, even if
            # fresh progress now clears staleness or the clock moves back.
            observed = tuple(dict.fromkeys((*incident.reason_list, *reasons)))
            if observed != incident.reason_list:
                incident.reasons = json.dumps(observed)
                conn.execute("UPDATE job_incidents SET reasons=? WHERE id=?", (incident.reasons, incident.id))
            closed = current.last_progress_at is not None and current.last_progress_at > incident.opened_at

        if closed:
            _close_job_incident(db, incident, "progress", now)
            notify_person = incident.person_delivered_at is not None
        else:
            if not reasons or now < incident.due_at:
                return None
            rung = IncidentRung(incident.rung)
            if incident.rung_state != "pending":
                rung = _NEXT_RUNG.get(rung)
            if rung is None:
                return None
            recipient, message_id, moved = _settle_job_rung(db, current, incident, rung, now)
            notify_person = rung == IncidentRung.PERSON
    if notify_person:
        bus.publish(db, "inbox.changed")
    if recipient is not None:
        if message_id is not None:
            bus.publish_agent(db, "message.queued", recipient, message_id=message_id, sender_id=None)
        if moved:
            bus.publish_agent(db, "agent.status", recipient, status="idle")
    return db.get_job_incident(job.id, incident.generation)


def _settle_job_rung(
    db: DB, job: Job, incident: JobIncident, rung: IncidentRung, now: float,
) -> tuple[str | None, int | None, bool]:
    from brindle import agents, identity_lock
    from brindle.redact import mask

    owner = db.get_agent(job.owner_agent_id)
    recipient_id = {
        IncidentRung.OWNER: job.owner_agent_id,
        IncidentRung.SUPERVISOR: owner.parent_id if owner else None,
        IncidentRung.PERSON: "person",
    }[rung]
    unavailable = json.loads(incident.unavailable_reasons)
    keys = incident.delivery_key_map
    message_id = None
    moved = False
    if rung != IncidentRung.PERSON:
        target = db.get_agent(recipient_id) if recipient_id else None
        if target is None:
            unavailable[rung.value] = "missing_recipient"
        elif (target.dismissed_at is not None or target.status in ("done", "failed", "paused", "rewound")
              or not agents.runs_process(target) or (not target.headless and not agents.is_alive(target))
              or identity_lock.locked_by(target.id)):
            unavailable[rung.value] = "recipient_unavailable"
        else:
            reasons = ", ".join(incident.reason_list)
            message = f"[brindle] Job {job.id} ({job.command_display}) is {reasons}. Check job_status for its progress."
            if rung == IncidentRung.SUPERVISOR:
                message += f" To stop it now, call kill_job with job_id {job.id}."
            message_id = db.conn.execute(
                "INSERT INTO inbox (agent_id, sender_id, body, created_at) VALUES (?,NULL,?,?)",
                (target.id, mask(message), now),
            ).lastrowid
            # Keep the wait linked while making the wake eligible for idle delivery.
            moved = bool(db.conn.execute(
                "UPDATE agents SET status='idle', status_since=? WHERE id=? AND status='waiting' "
                "AND EXISTS (SELECT 1 FROM agent_waits WHERE agent_id=agents.id AND job_id=?) "
                "AND NOT EXISTS (SELECT 1 FROM permission_requests WHERE agent_id=agents.id "
                "AND channel IN ('hook', 'supervisor'))",
                (now, target.id, job.id),
            ).rowcount)
    delivered = rung.value not in unavailable
    if delivered:
        keys[rung.value] = f"job-incident:{job.id}:{incident.generation}:{rung.value}:{recipient_id}"
    db.conn.execute(
        "UPDATE job_incidents SET rung=?, recipient_id=?, rung_state=?, due_at=?, delivered_at=?, "
        f"{rung.value}_delivered_at=?, {rung.value}_delivery_key=?, unavailable_reasons=?, delivery_keys=? "
        "WHERE id=?",
        (rung, recipient_id, "delivered" if delivered else "unavailable", now + _RUNG_DELAY[rung],
         now if delivered else None, now if delivered else None, keys.get(rung.value),
         json.dumps(unavailable), json.dumps(keys), incident.id),
    )
    return recipient_id, message_id, moved


def resolve_job_incident(
    db: DB,
    job_id: str,
    *,
    reason: str,
    now: float | None = None,
) -> JobIncident | None:
    """Resolve an open incident and cancel future escalations."""
    import time
    from contextlib import nullcontext

    from brindle import bus

    now = time.time() if now is None else now
    with (nullcontext() if db.conn.in_transaction else db.tx()):
        incident = db.get_open_job_incident(job_id)
        if incident is None:
            return None
        _close_job_incident(db, incident, reason, now)
    if incident.person_delivered_at is not None:
        bus.publish(db, "inbox.changed")
    return db.get_job_incident(job_id, incident.generation)


def acknowledge_job_incident(
    db: DB,
    job_id: str,
    *,
    generation: int | None = None,
    actor: str | None = None,
    now: float | None = None,
) -> JobIncident | None:
    """Record recipient acknowledgement on an open incident without resolving it."""
    import time

    now = time.time() if now is None else now
    with db.tx() as conn:
        incident = db.get_open_job_incident(job_id)
        if (incident is None or incident.rung_state != "delivered"
                or (generation is not None and generation != incident.generation)
                or (actor is not None and actor != incident.recipient_id)):
            return None
        conn.execute(
            "UPDATE job_incidents SET acknowledged_at=COALESCE(acknowledged_at, ?) WHERE id=?",
            (now, incident.id),
        )
        return db.get_job_incident(job_id, incident.generation)


def monitor_active_jobs(
    db: DB,
    *,
    now: float | None = None,
    max_bytes_per_job: int = POLL_MAX_BYTES_PER_JOB,
    max_bytes_per_tick: int = POLL_MAX_BYTES_PER_TICK,
) -> list[JobIncident]:
    """Observe owned job output and advance or resolve health incidents."""
    import time

    now = time.time() if now is None else now
    changed = []
    for incident in db.list_job_incidents(open_only=True):
        job = db.get_job(incident.job_id)
        if job is not None and job.is_terminal:
            if closed := resolve_job_incident(db, job.id, reason="terminal", now=now):
                changed.append(closed)
    remaining = max(0, max_bytes_per_tick)
    # Allocate bytes first to jobs whose output was least recently read.
    active = sorted(db.list_active_jobs(), key=lambda job: (
        job.last_output_at is not None, job.last_output_at,
    ))
    observations = []
    for job in active:
        if job.source != "owned":
            continue
        progress, values = _observe_job_output(
            job, max(0, min(max_bytes_per_job, remaining)), now, defer_staleness=True,
        )
        remaining -= progress.cursor - job.log_cursor
        observations.append((job.id, values))
    if not observations:
        return changed
    with db.tx() as conn:
        observed_ids = [job_id for job_id, values in observations if _write_job_output(conn, values)]
    for job_id in observed_ids:
        current = db.get_job(job_id)
        if current is None:
            continue
        if not current.reasons and db.get_open_job_incident(job_id) is None:
            continue
        if incident := open_or_advance_incident(db, current, current.reasons, now=now):
            changed.append(incident)
    return changed


# === Task 6 region: One-step kill and recovery ===


def authorize_job_kill(
    db: DB,
    job: Job,
    *,
    caller_kind: str,
    caller_agent_id: str | None = None,
) -> bool:
    """Check whether the caller (`person`, `owner`, or `supervisor`) is authorized to kill ``job``."""
    from brindle import identity_lock

    owner = db.get_agent(job.owner_agent_id)
    if owner is None or owner.workspace_id != job.workspace_id or identity_lock.locked_by(owner.id):
        return False
    if caller_kind == "person":
        incident = db.get_job_incident(job.id)
        return bool(
            caller_agent_id is None and incident is not None
            and incident.rung == IncidentRung.PERSON and incident.person_delivered_at is not None
            and (not incident.is_resolved or (job.is_terminal and incident.resolution_reason == "terminal"))
        )
    if caller_kind not in {"agent", "owner", "supervisor"} or not caller_agent_id:
        return False
    caller = db.get_agent(caller_agent_id)
    if (caller is None or caller.status in {"done", "failed", "paused", "rewound"}
            or caller.dismissed_at is not None or identity_lock.locked_by(caller.id)):
        return False
    if caller.id == owner.id:
        return caller_kind in {"agent", "owner"}
    if caller_kind == "owner":
        return False
    seen = {owner.id}
    while owner.parent_id and owner.parent_id not in seen:
        if owner.parent_id == caller.id:
            return True
        seen.add(owner.parent_id)
        owner = db.get_agent(owner.parent_id)
        if owner is None:
            break
    return False


def kill_job(
    db: DB,
    job_id: str,
    *,
    requested_by: str = "person",
    caller_agent_id: str | None = None,
    now: float | None = None,
) -> Job:
    """Execute one-step group termination on ``job_id`` after rechecking live ownership and group identity."""
    from brindle import jobs_executor

    job = db.get_job(job_id)
    if job is None:
        raise LookupError(job_id)
    jobs_executor.terminate_job_group(
        db, job, requested_by=requested_by, caller_agent_id=caller_agent_id, now=now,
    )
    return db.get_job(job_id)


def kill_agent_wait(
    db: DB,
    agent_id: str,
    *,
    requested_by: str = "person",
    caller_agent_id: str | None = None,
    now: float | None = None,
) -> Job | bool:
    """Terminate an agent's active wait, routing linked job waits exclusively through ``kill_job`` without legacy PID fallback."""
    wait = db.get_agent_wait(agent_id)
    if wait is None:
        return False
    if wait.kind != "job" or not wait.job_id:
        raise RuntimeError("The wait has no verified job identity")
    return kill_job(db, wait.job_id, requested_by=requested_by, caller_agent_id=caller_agent_id, now=now)


def recover_jobs_on_startup(
    db: DB,
    *,
    now: float | None = None,
) -> list[Job]:
    """Reconcile non-terminal jobs on daemon startup from verified wrapper records or mark them ``lost``."""
    from brindle import jobs_executor

    expire_stale_reservations(db, now=now)
    return jobs_executor.reconcile_completed_wrappers(db, now=now, startup=True)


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
