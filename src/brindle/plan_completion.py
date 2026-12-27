"""Record work a supervisor did directly on a building plan."""

import time

from brindle import git, plan_docs, plan_ownership, plan_parts, plans, redact
from brindle.db import DB, Agent, Workspace
from brindle.service.errors import ServiceError


def _completion_head(ws: Workspace | None) -> str:
    if ws is None:
        raise ServiceError("not_found", "The session checkout is unavailable.", 404)
    try:
        head = git.head(ws.path)
        if git.dirty_files(ws.path):
            raise ServiceError("dirty_checkout", "Commit your changes in the session checkout before "
                               "completing this card.", 409)
        if git.current_branch(ws.path) != ws.branch or git.head(ws.path) != head:
            raise ServiceError("checkout_changed", "The session checkout changed during completion.", 409)
        return head
    except git.GitError as e:
        raise ServiceError("checkout_unavailable", "Could not verify the session checkout's commit.", 409) from e


def complete_plan_card(db: DB, caller: Agent, plan_id: str, worker_id: str, version: int,
                       summary: str) -> dict:
    version = plans._version_number(version)
    if not isinstance(summary, str) or not summary.strip():
        raise ServiceError("invalid", "Describe the work you completed on this card.", 400)
    summary = redact.mask(summary.strip())
    result = {"plan_id": plan_id, "version": version, "worker_id": worker_id, "summary": summary}
    ws = db.get_workspace(caller.workspace_id)
    landed = _completion_head(ws)

    # Serialize with assignment's plan_tasks insert, including the checks on both sides.
    with git.checkout_lock(ws.path), db.tx() as c:
        p = plans.get(db, plan_id)
        if p["root_id"] != caller.id:
            raise ServiceError("not_found", "no such plan in this session", 404)
        v = plans._latest_of(c, p, version)
        phase = plans.phase_of(p, db.plan_versions(plan_id))
        if phase == plans.P_SHIPPED and plans.direct_completions(db, plan_id).get(worker_id) == summary:
            return result
        # A plan marked shipped by hand still takes the work its build had left, if it was being built.
        building = phase == plans.P_BUILDING or phase == plans.P_SHIPPED and plan_ownership._unshipped(
            db, plan_id, db.latest_plan_version(plan_id)) != plans.V_APPROVED
        if p["state"] != "approved" or not building or v["rev"] != p["rev"]:
            raise ServiceError("not_building", "This plan version is not being built.", 409)
        if not any(card["id"] == worker_id for card in p["split"]):
            raise ServiceError("not_found", "no such card on this plan", 404)
        if plans.assigned_task_id(db, plan_id, worker_id):
            raise ServiceError("linked", "This card is already linked to a task.", 409)
        if why := plan_parts.refusal(db, plan_id, worker_id):
            raise ServiceError("not_yours", why, 409)
        if worker_id in plan_ownership.inherited_done(db, plan_id, p["split"]):
            raise ServiceError("inherited", "A previous builder already completed this card.", 409)

        previous = plans.direct_completions(db, plan_id).get(worker_id)
        if previous is not None:
            if previous != summary:
                raise ServiceError("already_completed", "This card has a different completion summary.", 409)
            return result
        if db.get_workspace(caller.workspace_id) != ws or _completion_head(ws) != landed:
            raise ServiceError("checkout_changed", "The session checkout changed during completion.", 409)
        c.execute("INSERT INTO plan_card_completions (plan_id, version, worker_id, summary, completed_at, landed) "
                  "VALUES (?,?,?,?,?,?)", (plan_id, version, worker_id, summary, time.time(), landed))

    plan_docs._changed(db, p, p["rev"])
    return result
