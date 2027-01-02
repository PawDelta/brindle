"""Daemon routes for job reservation, after-reply launch release, status/tail, and one-step kill.

Task 2 owns the Unix-socket agent reservation, receipt settlement, and status routes (lines 18-39).
Task 6 owns the one-step kill route (lines 41-54).
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from brindle.db import Agent, DB

PREFIX = "/v1/jobs"


# === Task 2 region: Reserve and launch through MCP ===

import asyncio  # noqa: E402
from dataclasses import asdict  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from typing import Any  # noqa: E402

from brindle import jobs, sweep_timing  # noqa: E402
from brindle.daemon import peer  # noqa: E402

_launches_lock = threading.Lock()
_launching_jobs: set[str] = set()
_launch_threads: set[threading.Thread] = set()


def _open_launch_db() -> DB:
    return DB()


def _new_launch_thread(target) -> threading.Thread:
    return threading.Thread(target=target, name="brindle-daemon-job-launch", daemon=True)


def _fail_unlaunched_job(
    existing_db: DB | None,
    job_id: str,
    owner_agent_id: str,
    exc: BaseException,
) -> jobs.Job | None:
    db_conn = existing_db
    opened = False
    try:
        if db_conn is None:
            db_conn = _open_launch_db()
            opened = True
        current = db_conn.get_job(job_id)
        if current is None:
            with jobs._pending_argv_lock:
                jobs._pending_argv.pop(job_id, None)
                jobs._pending_receipts.pop(job_id, None)
            return None
        if current.is_terminal or current.lifecycle == jobs.JobLifecycle.RUNNING.value:
            with jobs._pending_argv_lock:
                jobs._pending_argv.pop(job_id, None)
                jobs._pending_receipts.pop(job_id, None)
            return current
        detail = str(exc) or type(exc).__name__
        reason = f"launch_dispatch_failed: {detail}"
        failed = db_conn.update_job(
            job_id,
            lifecycle=jobs.JobLifecycle.FAILED.value,
            finished_at=time.time(),
            failure_reason=reason,
        )
        with jobs._pending_argv_lock:
            jobs._pending_argv.pop(job_id, None)
            jobs._pending_receipts.pop(job_id, None)
        target_owner = current.owner_agent_id or owner_agent_id
        if target_owner:
            jobs._notify_owner_job_failure(db_conn, target_owner, failed or current)
        return failed or current
    except Exception:  # noqa: BLE001
        return None
    finally:
        if opened and db_conn is not None:
            try:
                db_conn.conn.close()
            except Exception:  # noqa: BLE001
                pass


def _spawn_daemon_launch(db: DB, job: jobs.Job, owner_agent_id: str) -> jobs.Job:
    job_id = job.id
    with _launches_lock:
        if job_id in _launching_jobs:
            return job
        _launching_jobs.add(job_id)

    holder: list[threading.Thread] = []

    def _run_launch() -> None:
        launch_db: DB | None = None
        try:
            launch_db = _open_launch_db()
            jobs.start_reserved_job(launch_db, job_id)
        except Exception as exc:  # noqa: BLE001
            _fail_unlaunched_job(launch_db, job_id, owner_agent_id, exc)
        finally:
            if launch_db is not None:
                try:
                    launch_db.conn.close()
                except Exception:  # noqa: BLE001
                    pass
            with _launches_lock:
                _launching_jobs.discard(job_id)
                if holder:
                    _launch_threads.discard(holder[0])

    thread: threading.Thread | None = None
    try:
        thread = _new_launch_thread(sweep_timing.timed("job_launch")(_run_launch))
        holder.append(thread)
        with _launches_lock:
            _launch_threads.add(thread)
        thread.start()
    except BaseException as exc:
        try:
            failed = _fail_unlaunched_job(db, job_id, owner_agent_id, exc)
            return failed or job
        finally:
            with _launches_lock:
                _launching_jobs.discard(job_id)
                if thread is not None:
                    _launch_threads.discard(thread)
    return job


def drain_daemon_launches(limit_seconds: float = 10.0) -> None:
    """Wait up to ``limit_seconds`` for background daemon job launch threads to finish."""
    deadline = time.monotonic() + limit_seconds
    while True:
        with _launches_lock:
            active = [t for t in _launch_threads if t.is_alive()]
            if not active:
                _launch_threads.clear()
                return
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0.0:
            return
        active[0].join(min(0.05, remaining))


async def _json_body(request: Request) -> dict[str, Any] | None:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _serialize_job(job: jobs.Job) -> dict[str, Any]:
    data = asdict(job)
    data["job_id"] = job.id
    data["health_reasons"] = list(job.reasons)
    return data


def _serialize_receipt(job: jobs.Job) -> dict[str, Any]:
    return {
        "job_id": job.id,
        "request_key": job.request_key,
        "command_display": job.command_display,
        "cwd": job.cwd,
        "expected_duration_seconds": job.expected_duration_seconds,
        "progress_window_seconds": job.progress_window_seconds,
        "estimate_source": job.estimate_source,
    }


def verify_job_caller(request: Request, db: DB, owner_agent_id: str) -> Agent:
    """Bind a Unix-socket job request to the live calling agent by verified peer PID and session ancestry."""
    if "origin" in request.headers:
        raise PermissionError("browser Origin header is not allowed on job socket routes")
    if not isinstance(owner_agent_id, str) or not owner_agent_id.strip():
        raise PermissionError("owner_agent_id is required")
    clean_owner = owner_agent_id.strip()
    pid = request.scope.get(peer.PEER_PID)
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise PermissionError("verified Unix-socket peer PID is required")
    callers = set(peer.caller_agents(pid) or ())
    if clean_owner not in callers:
        raise PermissionError(f"peer process {pid} does not run under agent {clean_owner}")
    agent = db.get_agent(clean_owner)
    if agent is None or agent.status in ("done", "paused") or getattr(agent, "dismissed_at", None) is not None:
        raise PermissionError(f"agent {clean_owner} is not active")
    ws = db.get_workspace(agent.workspace_id)
    if ws is None or not agent.profile:
        raise PermissionError(f"agent {clean_owner} has no valid workspace or profile")
    return agent


def _resolve_caller_agent(request: Request, db: DB, claimed_agent_id: str | None = None) -> Agent:
    if isinstance(claimed_agent_id, str) and claimed_agent_id.strip():
        return verify_job_caller(request, db, claimed_agent_id.strip())
    pid = request.scope.get(peer.PEER_PID)
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise PermissionError("verified Unix-socket peer PID is required")
    callers = sorted(set(peer.caller_agents(pid) or ()))
    if len(callers) != 1:
        raise PermissionError("ambiguous or unverified Unix-socket agent caller")
    return verify_job_caller(request, db, callers[0])


async def reserve_job_route(request: Request) -> JSONResponse:
    """Handle ``POST /v1/jobs/reserve``: authenticate caller and create or reuse a pending job receipt."""
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": {"code": "invalid", "message": "invalid JSON object"}}, status_code=400)
    owner_agent_id = body.get("owner_agent_id") or body.get("agent_id")
    if owner_agent_id is not None and not isinstance(owner_agent_id, str):
        return JSONResponse({"error": {"code": "invalid", "message": "owner_agent_id must be a string"}}, status_code=400)
    argv = body.get("argv")
    request_key = body.get("request_key")
    cwd = body.get("cwd")
    expected_duration = body.get("expected_duration")
    progress_window = body.get("progress_window")

    def _run() -> dict[str, Any]:
        db = DB()
        try:
            agent = _resolve_caller_agent(request, db, owner_agent_id)
            job, created = jobs.reserve_job(
                db,
                agent.id,
                argv,
                request_key=request_key,
                cwd=cwd,
                expected_duration=expected_duration,
                progress_window=progress_window,
            )
            if (
                not created
                and job.lifecycle == jobs.JobLifecycle.RESERVED.value
                and job.receipt_state == "acknowledged"
            ):
                job = _spawn_daemon_launch(db, job, agent.id)
            needs_settlement = (
                job.lifecycle == jobs.JobLifecycle.RESERVED.value and job.receipt_state == "reserved"
            )
            return {
                "job_id": job.id,
                "created": created,
                "needs_settlement": needs_settlement,
                "receipt": _serialize_receipt(job),
                "job": _serialize_job(job),
            }
        finally:
            db.conn.close()

    try:
        out = await asyncio.to_thread(_run)
    except PermissionError as exc:
        return JSONResponse({"error": {"code": "forbidden", "message": str(exc)}}, status_code=403)
    except ValueError as exc:
        msg = str(exc)
        conflict = "Conflicting" in msg or "abandoned" in msg
        return JSONResponse(
            {"error": {"code": "conflict" if conflict else "invalid", "message": msg}},
            status_code=409 if conflict else 400,
        )
    return JSONResponse(out)


async def settle_job_receipt_route(request: Request) -> JSONResponse:
    """Handle ``POST /v1/jobs/{job_id}/receipt``: release launch on MCP write confirmation or abandon on cancel."""
    job_id = request.path_params.get("job_id") or ""
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": {"code": "invalid", "message": "invalid JSON object"}}, status_code=400)
    if "written" in body and isinstance(body["written"], bool):
        written = body["written"]
    elif "acknowledged" in body and isinstance(body["acknowledged"], bool):
        written = body["acknowledged"]
    elif body.get("action") in ("acknowledge", "ack"):
        written = True
    elif body.get("action") in ("abandon", "cancel"):
        written = False
    else:
        return JSONResponse(
            {"error": {"code": "invalid", "message": "written boolean or action is required"}},
            status_code=400,
        )
    owner_agent_id = body.get("owner_agent_id") or body.get("agent_id")
    if owner_agent_id is not None and not isinstance(owner_agent_id, str):
        return JSONResponse({"error": {"code": "invalid", "message": "owner_agent_id must be a string"}}, status_code=400)
    reason = body.get("reason")

    def _run() -> dict[str, Any]:
        db = DB()
        try:
            agent = _resolve_caller_agent(request, db, owner_agent_id)
            job = jobs.get_job(db, job_id)
            if job is None:
                raise LookupError(f"Unknown job: {job_id}")
            if agent.id != job.owner_agent_id:
                raise PermissionError(f"agent {agent.id} does not own job {job_id}")
            if written:
                updated, transitioned = jobs._commit_job_receipt_ack(db, job_id, owner_agent_id=agent.id)
                if transitioned or (
                    updated.lifecycle == jobs.JobLifecycle.RESERVED.value
                    and updated.receipt_state == "acknowledged"
                ):
                    updated = _spawn_daemon_launch(db, updated, agent.id)
            else:
                clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "cancelled_before_ack"
                updated = jobs.abandon_job_reservation(db, job_id, reason=clean_reason)
            return {
                "job_id": job_id,
                "written": written,
                "lifecycle": updated.lifecycle if updated else None,
                "receipt_state": updated.receipt_state if updated else None,
                "job": _serialize_job(updated) if updated else None,
            }
        finally:
            db.conn.close()

    try:
        out = await asyncio.to_thread(_run)
    except PermissionError as exc:
        return JSONResponse({"error": {"code": "forbidden", "message": str(exc)}}, status_code=403)
    except LookupError as exc:
        return JSONResponse({"error": {"code": "not_found", "message": str(exc)}}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": {"code": "conflict", "message": str(exc)}}, status_code=409)
    return JSONResponse(out)


async def job_status_route(request: Request) -> JSONResponse:
    """Handle ``GET /v1/jobs/{job_id}``: return job status and bounded plain-text output tail."""
    job_id = request.path_params.get("job_id") or ""
    caller_param = (
        request.query_params.get("caller_agent_id")
        or request.query_params.get("owner_agent_id")
        or request.query_params.get("agent_id")
    )
    try:
        tail_lines = int(request.query_params.get("tail_lines", "40"))
        max_bytes = int(request.query_params.get("max_bytes", "8192"))
    except ValueError:
        return JSONResponse(
            {"error": {"code": "invalid", "message": "tail_lines and max_bytes must be integers"}},
            status_code=400,
        )

    def _run() -> dict[str, Any]:
        db = DB()
        try:
            caller = _resolve_caller_agent(request, db, caller_param)
            job = jobs.get_job(db, job_id)
            if job is None:
                raise LookupError(f"Unknown job: {job_id}")
            return jobs.get_job_status(
                db,
                caller.id,
                job_id,
                tail_lines=tail_lines,
                max_bytes=max_bytes,
            )
        finally:
            db.conn.close()

    try:
        out = await asyncio.to_thread(_run)
    except PermissionError as exc:
        return JSONResponse({"error": {"code": "forbidden", "message": str(exc)}}, status_code=403)
    except LookupError as exc:
        return JSONResponse({"error": {"code": "not_found", "message": str(exc)}}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": {"code": "invalid", "message": str(exc)}}, status_code=400)
    return JSONResponse(out)


# === Task 6 region: One-step kill and recovery ===


async def kill_job_route(request: Request) -> JSONResponse:
    """Handle ``POST /v1/jobs/{job_id}/kill``: authorize caller and perform one-step group termination."""
    from brindle.daemon.auth import JOB_KILL_CALLER

    agent_id = request.scope.get(JOB_KILL_CALLER)
    if agent_id is None:
        return JSONResponse({"error": {"code": "forbidden"}}, status_code=403)
    job_id = request.path_params["job_id"]

    def _run() -> jobs.Job:
        db = DB()
        try:
            return jobs.kill_job(db, job_id, requested_by="agent", caller_agent_id=agent_id)
        finally:
            db.conn.close()

    try:
        job = await asyncio.to_thread(_run)
    except PermissionError as exc:
        return JSONResponse({"error": {"code": "forbidden", "message": str(exc)}}, status_code=403)
    except LookupError:
        return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
    except RuntimeError as exc:
        return JSONResponse({"error": {"code": "conflict", "message": str(exc)}}, status_code=409)
    return JSONResponse(_serialize_job(job), status_code=200 if job.is_terminal else 202)


ROUTES: list[Route] = [
    Route(f"{PREFIX}/reserve", reserve_job_route, methods=["POST"]),
    Route(f"{PREFIX}/{{job_id}}/receipt", settle_job_receipt_route, methods=["POST"]),
    Route(f"{PREFIX}/{{job_id}}", job_status_route, methods=["GET"]),
    Route(f"{PREFIX}/{{job_id}}/kill", kill_job_route, methods=["POST"]),
]
