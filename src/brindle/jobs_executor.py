"""Job admission, environment construction, OS sandbox confinement, and wrapper control.

Task 1 owns the admission and launch region (lines 16-125).
Task 6 owns the wrapper probe, restart reconciliation, and one-step group termination region (lines 127-183).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from brindle.db import Agent, DB, Workspace
from brindle.jobs import Job


# === Task 1 region: Authorize and confine one launch ===


@dataclass(frozen=True)
class JobEnvironment:
    """Resolved working directory, executable, argv, and sanitized environment for a job launch."""

    cwd: str
    relative_cwd: str
    executable: str
    argv: tuple[str, ...]
    env: Mapping[str, str]
    toolchain_group: str
    policy_digest: str
    redacted_display: str


@dataclass(frozen=True)
class SandboxPolicy:
    """Effective OS boundary required to launch a job on behalf of a worker."""

    provider: str
    platform: str
    worktree_root: str
    write_roots: tuple[str, ...] = ()
    write_scope_globs: tuple[str, ...] = ()
    cache_roots: tuple[str, ...] = ()
    read_denies: tuple[str, ...] = ()
    allow_network: bool = False
    enforceable: bool = True
    refusal_reason: str | None = None


@dataclass(frozen=True)
class AdmissionResult:
    """Outcome of evaluating a job launch request against command and sandbox policies."""

    allowed: bool
    reason: str | None = None
    policy_digest: str = ""
    environment: JobEnvironment | None = None
    sandbox: SandboxPolicy | None = None
    approval_request_id: str | None = None
    missing_dependencies: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class LaunchedProcess:
    """Verified process group, wrapper, and private log identifiers produced at job start."""

    wrapper_id: str
    wrapper_state_path: str
    pid: int
    pgid: int
    process_created_at: float
    boot_id: str
    log_path: str
    log_inode: int
    started_at: float


def resolve_job_cwd(workspace_path: str, relative_cwd: str | None = None) -> str:
    """Resolve and confine ``relative_cwd`` inside the canonical ``workspace_path``."""
    raise NotImplementedError("task 1: resolve_job_cwd")


def build_job_environment(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    argv: Sequence[str],
    cwd: str | None = None,
) -> JobEnvironment:
    """Build a clean job environment from trusted workspace launch data and resolve the executable on PATH."""
    raise NotImplementedError("task 1: build_job_environment")


def derive_sandbox_policy(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    environment: JobEnvironment,
) -> SandboxPolicy:
    """Derive an OS-enforceable sandbox policy from the worker's effective permissions and write_scope."""
    raise NotImplementedError("task 1: derive_sandbox_policy")


def authorize_job_launch(
    db: DB,
    agent: Agent,
    workspace: Workspace,
    argv: Sequence[str],
    cwd: str | None = None,
    *,
    approval_id: str | None = None,
) -> AdmissionResult:
    """Authorize ``argv`` and ``cwd`` against org, person, repo, and profile command policies plus sandbox confinement."""
    raise NotImplementedError("task 1: authorize_job_launch")


def launch_confined_job(
    db: DB,
    job: Job,
    admission: AdmissionResult,
    *,
    spool_dir: str | None = None,
) -> LaunchedProcess:
    """Re-verify policy at launch and start ``job`` in a dedicated process group inside the OS sandbox boundary."""
    raise NotImplementedError("task 1: launch_confined_job")


# === Task 6 region: One-step kill and recovery ===


@dataclass(frozen=True)
class WrapperStatus:
    """Verified state reported by the job wrapper's control record."""

    wrapper_id: str
    verified: bool
    running: bool
    pid: int | None = None
    pgid: int | None = None
    process_created_at: float | None = None
    boot_id: str | None = None
    exit_code: int | None = None
    term_signal: int | None = None
    finished_at: float | None = None
    reason: str | None = None


@dataclass(frozen=True)
class KillOutcome:
    """Result of a one-step group termination request against an owned job."""

    job_id: str
    killed: bool
    already_terminal: bool
    lifecycle: str
    exit_code: int | None = None
    term_signal: int | None = None
    reason: str | None = None


def probe_wrapper_status(job: Job) -> WrapperStatus:
    """Inspect ``job``'s trusted wrapper record and verify boot, process creation, and group identity."""
    raise NotImplementedError("task 6: probe_wrapper_status")


def reconcile_job_after_restart(
    db: DB,
    job: Job,
    *,
    now: float | None = None,
) -> Job:
    """Resume or finalize ``job`` from verified wrapper and log identity after daemon restart, or mark it ``lost``."""
    raise NotImplementedError("task 6: reconcile_job_after_restart")


def terminate_job_group(
    db: DB,
    job: Job,
    *,
    requested_by: str,
    now: float | None = None,
) -> KillOutcome:
    """Perform one group-wide termination operation via the verified wrapper after rechecking live identity."""
    raise NotImplementedError("task 6: terminate_job_group")
