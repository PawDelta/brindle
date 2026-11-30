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


def verify_job_caller(request: Request, db: DB, owner_agent_id: str) -> Agent:
    """Bind a Unix-socket job request to the live calling agent by verified peer PID and session ancestry."""
    raise NotImplementedError("task 2: verify_job_caller")


async def reserve_job_route(request: Request) -> JSONResponse:
    """Handle ``POST /v1/jobs/reserve``: authenticate caller and create or reuse a pending job receipt."""
    raise NotImplementedError("task 2: reserve_job_route")


async def settle_job_receipt_route(request: Request) -> JSONResponse:
    """Handle ``POST /v1/jobs/{job_id}/receipt``: release launch on MCP write confirmation or abandon on cancel."""
    raise NotImplementedError("task 2: settle_job_receipt_route")


async def job_status_route(request: Request) -> JSONResponse:
    """Handle ``GET /v1/jobs/{job_id}``: return job status and bounded plain-text output tail."""
    raise NotImplementedError("task 2: job_status_route")


# === Task 6 region: One-step kill and recovery ===


async def kill_job_route(request: Request) -> JSONResponse:
    """Handle ``POST /v1/jobs/{job_id}/kill``: authorize caller and perform one-step group termination."""
    raise NotImplementedError("task 6: kill_job_route")


ROUTES: list[Route] = [
    Route(f"{PREFIX}/reserve", reserve_job_route, methods=["POST"]),
    Route(f"{PREFIX}/{{job_id}}/receipt", settle_job_receipt_route, methods=["POST"]),
    Route(f"{PREFIX}/{{job_id}}", job_status_route, methods=["GET"]),
    Route(f"{PREFIX}/{{job_id}}/kill", kill_job_route, methods=["POST"]),
]
