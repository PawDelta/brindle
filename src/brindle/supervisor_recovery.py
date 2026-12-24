"""Supervisor recovery tools. Import each operation only after checking the session."""

import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from brindle.db import DB, Agent
from brindle.service.errors import ServiceError


def _supervisor(db: DB) -> Agent:
    from brindle.mcp_server import _caller, _root_id

    caller, _ = _caller(db)
    if caller is None or caller.parent_id or caller.mode != "interactive" or caller.id != _root_id(db, caller):
        raise ToolError("Only the session's supervisor can recover work.")
    return caller


def complete_plan_card(plan_id: str, worker_id: str, version: int, summary: str) -> str:
    """Record work you completed directly on a card of your building plan version. Commit your changes first."""
    from brindle.mcp_server import _own_plan

    db = DB()
    caller = _supervisor(db)
    try:
        _own_plan(db, plan_id)
        from brindle.plan_completion import complete_plan_card as complete

        return json.dumps(complete(db, caller, plan_id, worker_id, version, summary))
    except ServiceError as e:
        raise ToolError(e.message) from e


def resolve_orphan_assignment(task_id: str, blocker_id: str) -> str:
    """Supervisors: release your pending task's automatic wait on an abandoned cross-session task."""
    db = DB()
    caller = _supervisor(db)
    from brindle.orphan_assignments import resolve_orphan_assignment as resolve

    try:
        return json.dumps(resolve(db, caller, task_id, blocker_id))
    except ServiceError as e:
        raise ToolError(e.message) from e


def recover_plan_delivery(plan_id: str | None = None) -> str:
    """Supervisors: deliver pending plan messages. Omit plan_id for plan-first decisions."""
    from brindle.mcp_server import _own_plan

    db = DB()
    caller = _supervisor(db)
    try:
        if plan_id is not None:
            _own_plan(db, plan_id)
        from brindle.plan_recovery import recover_plan_delivery as recover

        return json.dumps(recover(db, caller, plan_id))
    except ServiceError as e:
        raise ToolError(e.message) from e


def register(mcp: MCPServer) -> None:
    mcp.tool()(complete_plan_card)
    mcp.tool()(resolve_orphan_assignment)
    mcp.tool()(recover_plan_delivery)
