# Jobs Build-Task Interfaces and File Regions

This document maps each of the six parallel build tasks from `docs/design/jobs.md` to its functions, test files, and non-overlapping `file:line` regions in every shared file.

## Shared Data Model and Trivial DB Accessors (Frozen Skeleton)

These regions define the schema, migrations, enums, dataclasses, and working SQLite CRUD accessors. Workers should call them rather than editing them:

- `src/brindle/db.py:1575-1735` — SQLite schema for `jobs`, `job_incidents`, `agent_waits` (`agent_id` primary key, `kind` in `'background' | 'declared' | 'job'`, legacy telemetry columns, and `job_id REFERENCES jobs(id)`), `background_command_runs` (with nullable `max_progress_gap_seconds`), and before-delete cleanup triggers.
- `src/brindle/db.py:1827-1930` — `WAIT_KINDS`, `DECLARED_WAIT_MARK`, `OWNED_JOB_KEY_VERSION`, `OWNED_JOB_KEY_PREFIX`, `AgentWait`, `AgentWaitMetrics`, `BackgroundCommandRun`, and `normalize_background_command`.
- `src/brindle/db.py:2419-2550` — `DB._migrate_agent_waits` and `DB._migrate` steps for legacy `agent_waits` and `background_command_runs`.
- `src/brindle/jobs.py:1-305` — `JobLifecycle`, `JobHealth`, `IncidentRung`, `Job`, `JobIncident`, and shared trivial DB accessors (`add_job`, `get_job`, `get_job_by_request_key`, `list_jobs`, `list_active_jobs`, `update_job`, `delete_unreferenced_job`, `add_job_incident`, `get_job_incident`, `get_open_job_incident`, `list_job_incidents`, `update_job_incident`, `list_owned_command_runs`).

---

## Task 1 — Authorize and confine one launch

- **Owned regions:**
  - `src/brindle/jobs_executor.py:16-125`
  - `src/brindle/spawn.py` (exclusive to Task 1)
  - `src/brindle/providers.py` (exclusive to Task 1)
  - `src/brindle/permissions.py` (exclusive to Task 1)
  - `src/brindle/guardrails.py` (exclusive to Task 1)
- **Dataclasses & functions to implement (`src/brindle/jobs_executor.py:16-125`):**
  - `JobEnvironment`, `SandboxPolicy`, `AdmissionResult`, `LaunchedProcess`
  - `resolve_job_cwd(workspace_path, relative_cwd=None) -> str`
  - `build_job_environment(db, agent, workspace, argv, cwd=None) -> JobEnvironment`
  - `derive_sandbox_policy(db, agent, workspace, environment) -> SandboxPolicy`
  - `authorize_job_launch(db, agent, workspace, argv, cwd=None, *, approval_id=None) -> AdmissionResult`
  - `launch_confined_job(db, job, admission, *, spool_dir=None) -> LaunchedProcess`
- **Verification test:** `tests/test_jobs_executor.py` (`test_authorize_and_confine_job_launch`)

---

## Task 2 — Reserve and launch through MCP

- **Owned regions:**
  - `src/brindle/jobs.py:307-381`
  - `src/brindle/daemon/routes_jobs.py:18-39`
  - `src/brindle/db.py:5119-5298` (job reservation/receipt DB helpers if extended beyond trivial CRUD)
  - `src/brindle/mcp_server.py` (exclusive to Task 2)
  - `src/brindle/mcp_stdio.py` (exclusive to Task 2)
  - `src/brindle/daemon/auth.py` (exclusive to Task 2)
- **Functions to implement:**
  - In `src/brindle/jobs.py:307-381`:
    - `compute_request_digest(argv, cwd=None, expected_duration=None, progress_window=None) -> str`
    - `reserve_job(db, owner_agent_id, argv, *, request_key, cwd=None, expected_duration=None, progress_window=None, now=None) -> tuple[Job, bool]`
    - `acknowledge_job_receipt(db, job_id, *, owner_agent_id=None, now=None) -> Job`
    - `abandon_job_reservation(db, job_id, *, reason="cancelled_before_ack", now=None) -> Job | None`
    - `expire_stale_reservations(db, *, now=None) -> list[Job]`
    - `start_reserved_job(db, job_id, *, now=None) -> Job`
    - `get_job_status(db, caller_agent_id, job_id, *, tail_lines=40, max_bytes=8192) -> dict[str, Any]`
  - In `src/brindle/daemon/routes_jobs.py:18-39`:
    - `verify_job_caller(request, db, owner_agent_id) -> Agent`
    - `reserve_job_route(request) -> JSONResponse`
    - `settle_job_receipt_route(request) -> JSONResponse`
    - `job_status_route(request) -> JSONResponse`
- **Verification test:** `tests/test_jobs_mcp.py` (`test_reserve_acknowledge_and_deduplicate_job_through_mcp`)

---

## Task 3 — Capture progress and extend duration history

- **Owned regions:**
  - `src/brindle/jobs_progress.py:1-156` (entire module exclusive to Task 3)
  - `src/brindle/jobs.py:383-405`
  - `src/brindle/db.py:5040-5116` (`background_command_runs` history methods)
- **Classes & functions to implement:**
  - In `src/brindle/jobs_progress.py:1-156`:
    - `ProgressUpdate`, `DurationEstimate`, `ProgressParser` (`feed`, `evaluate_health`, `to_dict`, `from_dict`)
    - `select_parser_kind(argv) -> str`
    - `build_owned_command_key(repo_root, argv, *, relative_cwd="", platform_tag=None, toolchain_group=None, env_settings=None, secret_key=None) -> tuple[str, str]`
    - `estimate_job_timing(db, repo_root, command_key, *, command_display="", expected_duration_override=None, progress_window_override=None, wait_budget_minutes=None, now=None) -> DurationEstimate`
    - `record_owned_job_history(db, job, *, now=None) -> bool`
  - In `src/brindle/jobs.py:383-405`:
    - `scan_job_output(db, job, *, max_bytes=POLL_MAX_BYTES_PER_JOB, now=None) -> ProgressUpdate`
    - `record_job_completion_history(db, job, *, now=None) -> bool`
- **Verification tests:**
  - `tests/test_jobs_progress.py` (`test_incremental_progress_parser_and_overdue_health`)
  - `tests/test_jobs_history.py` (`test_migrate_legacy_command_runs_and_estimate_owned_job_timing`)

---

## Task 4 — Link a job to the waiting-state layer

- **Owned regions:**
  - `src/brindle/jobs.py:407-443`
  - `src/brindle/db.py:4599-4948` (`agent_waits` methods)
  - `src/brindle/agents.py:6921-6970` (`_stop_decision` background-wait handling) and `src/brindle/agents.py:7793-7882` (`agent_state`, `counts_as_load`, `_record_background_wait_from_stop`)
  - `src/brindle/autopilot.py:1651-1707` (`agent_wait_display`, `wait_ended`, exclusive to Task 4)
- **Functions to implement (`src/brindle/jobs.py:407-443`):**
  - `wait_for_job(db, agent_id, job_id, *, now=None) -> tuple[Job, AgentWait | None]`
  - `resolve_job_wait(db, job_id, *, now=None) -> bool`
  - `format_job_wait_display(db, wait, *, now=None) -> str | None`
- **Verification test:** `tests/test_agent_waiting.py:746-865` (`test_job_wait_links_and_resolves_independently_of_other_owned_jobs`)

---

## Task 5 — Monitor jobs and escalate

- **Owned regions:**
  - `src/brindle/jobs.py:445-491`
  - `src/brindle/agents.py:7884-7938` (`_alert_parent_wait`, `check_wait_ceiling`, `check_wait_ceilings`)
  - `src/brindle/daemon/lifecycle.py` (30s daemon cadence wiring, exclusive to Task 5)
  - `src/brindle/service/inbox.py` (person-facing job incident inbox items, exclusive to Task 5)
- **Functions to implement (`src/brindle/jobs.py:445-491`):**
  - `open_or_advance_incident(db, job, reasons, *, now=None) -> JobIncident | None`
  - `resolve_job_incident(db, job_id, *, reason, now=None) -> JobIncident | None`
  - `acknowledge_job_incident(db, job_id, *, generation=None, actor=None, now=None) -> JobIncident | None`
  - `monitor_active_jobs(db, *, now=None, max_bytes_per_job=POLL_MAX_BYTES_PER_JOB, max_bytes_per_tick=POLL_MAX_BYTES_PER_TICK) -> list[JobIncident]`
- **Verification test:** `tests/test_jobs_waits.py` (`test_monitor_jobs_and_escalate_owner_supervisor_person`)

---

## Task 6 — One-step kill and recovery

- **Owned regions:**
  - `src/brindle/jobs.py:493-538`
  - `src/brindle/jobs_executor.py:127-183`
  - `src/brindle/daemon/routes_jobs.py:41-54`
  - `src/brindle/agents.py:4310-4360` and `src/brindle/agents.py:4750-4810` (agent stop/kill wait cleanup)
  - `app/src/screens/Session/SessionScreen.tsx` (exclusive to Task 6)
  - `app/src/screens/Inbox/rowActions.tsx` (exclusive to Task 6)
- **Dataclasses & functions to implement:**
  - In `src/brindle/jobs.py:493-538`:
    - `authorize_job_kill(db, job, *, caller_kind, caller_agent_id=None) -> bool`
    - `kill_job(db, job_id, *, requested_by="person", caller_agent_id=None, now=None) -> Job`
    - `kill_agent_wait(db, agent_id, *, requested_by="person", caller_agent_id=None, now=None) -> Job | bool`
    - `recover_jobs_on_startup(db, *, now=None) -> list[Job]`
  - In `src/brindle/jobs_executor.py:127-183`:
    - `WrapperStatus`, `KillOutcome`
    - `probe_wrapper_status(job) -> WrapperStatus`
    - `reconcile_job_after_restart(db, job, *, now=None) -> Job`
    - `terminate_job_group(db, job, *, requested_by, now=None) -> KillOutcome`
  - In `src/brindle/daemon/routes_jobs.py:41-54`:
    - `kill_job_route(request) -> JSONResponse`
- **Verification test:** `tests/test_jobs_kill.py` (`test_one_step_kill_verifies_group_identity_and_stops_job_tree`)
