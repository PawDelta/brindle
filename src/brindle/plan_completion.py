"""Record work a supervisor did directly on a building plan."""

import time
from sqlite3 import Row

from brindle import git, plan_docs, plan_ownership, plans, redact
from brindle.db import DB, Agent, Workspace
from brindle.service.errors import ServiceError


def _landed_commit(ws: Workspace | None) -> str | None:
    """Use a clean session checkout as evidence of the work available to push."""
    if ws is None:
        return None
    try:
        return None if git.dirty_files(ws.path) else git.head(ws.path)
    except git.GitError:
        return None


def resolve_landed(db: DB, ws: Workspace, plan_id: str,
                   completions: dict[str, Row]) -> dict[str, str | None]:
    """Fill missing commits for the direct completions being handed over."""
    landed = {wid: row["landed"] for wid, row in completions.items()}
    pending = [wid for wid, sha in landed.items() if sha is None]
    if pending and (head := _landed_commit(ws)):
        with db.tx() as c:
            for wid in pending:
                source = completions[wid]
                row = c.execute(
                    "UPDATE plan_card_completions SET landed=COALESCE(landed, ?) "
                    "WHERE plan_id=? AND version=? AND worker_id=? RETURNING landed",
                    (head, plan_id, source["version"], source["worker_id"])).fetchone()
                if row is not None:
                    landed[wid] = row["landed"]
    return landed


def complete_plan_card(db: DB, caller: Agent, plan_id: str, worker_id: str, version: int,
                       summary: str) -> dict:
    version = plans._version_number(version)
    if not isinstance(summary, str) or not summary.strip():
        raise ServiceError("invalid", "Describe the work you completed on this card.", 400)
    summary = redact.mask(summary.strip())
    result = {"plan_id": plan_id, "version": version, "worker_id": worker_id, "summary": summary}
    landed = _landed_commit(db.get_workspace(caller.workspace_id))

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
                  "VALUES (?,?,?,?,?,?)", (plan_id, version, worker_id, summary, time.time(), landed))

    plan_docs._changed(db, p, p["rev"])
    return result
