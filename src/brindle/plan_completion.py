"""Record work a supervisor did directly on a building plan."""

import time

from brindle import git, plan_docs, plan_ownership, plans, redact
from brindle.db import DB, Agent
from brindle.service.errors import ServiceError


def _landed_commit(db: DB, caller: Agent) -> str | None:
    """Use a clean session checkout as evidence of the work available to push."""
    ws = db.get_workspace(caller.workspace_id)
    if ws is None:
        return None
    try:
        return None if git.dirty_files(ws.path) else git.head(ws.path)
    except git.GitError:
        return None


def complete_plan_card(db: DB, caller: Agent, plan_id: str, worker_id: str, version: int,
                       summary: str) -> dict:
    version = plans._version_number(version)
    if not isinstance(summary, str) or not summary.strip():
        raise ServiceError("invalid", "Describe the work you completed on this card.", 400)
    summary = redact.mask(summary.strip())
    result = {"plan_id": plan_id, "version": version, "worker_id": worker_id, "summary": summary}

    # Serialize with assignment's plan_tasks insert, including the checks on both sides.
    with db.tx() as c:
        p = plans.get(db, plan_id)
        if p["root_id"] != caller.id:
            raise ServiceError("not_found", "no such plan in this session", 404)
        v = plans._latest_of(c, p, version)
        if p["state"] != "approved" or v["state"] != plans.V_BUILDING or v["rev"] != p["rev"]:
            raise ServiceError("not_building", "This plan version is not being built.", 409)
        if not any(card["id"] == worker_id for card in p["split"]):
            raise ServiceError("not_found", "no such card on this plan", 404)
        if c.execute("SELECT 1 FROM plan_tasks p JOIN tasks t ON t.id=p.task_id "
                     "WHERE p.plan_id=? AND p.worker_id=? AND t.state!='cancelled'",
                     (plan_id, worker_id)).fetchone():
            raise ServiceError("linked", "This card is already linked to a task.", 409)
        if worker_id in plan_ownership.inherited_done(db, plan_id, p["split"]):
            raise ServiceError("inherited", "A previous builder already completed this card.", 409)

        previous = plans.direct_completions(db, plan_id).get(worker_id)
        if previous is not None:
            if previous != summary:
                raise ServiceError("already_completed", "This card has a different completion summary.", 409)
            return result
        c.execute("INSERT INTO plan_card_completions (plan_id, version, worker_id, summary, completed_at, landed) "
                  "VALUES (?,?,?,?,?,?)", (plan_id, version, worker_id, summary, time.time(), _landed_commit(db, caller)))

    plan_docs._changed(db, p, p["rev"])
    return result
