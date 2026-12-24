"""Give a plan whose session stopped a running one, so the person's Send back reaches a supervisor."""
from __future__ import annotations

import os

from brindle import plan_find, plan_ownership, plans, sessions, visuals
from brindle.db import Agent, DB
from brindle.service.errors import ServiceError


def _can_continue(db: DB, root: Agent | None, plan_id: str) -> bool:
    """Whether continuing ``root`` brings this plan back: its worktree is still there, its work
    didn't move to another session, and this is the plan plans.reopen_with_session reopens."""
    if root is None or root.status != "paused" or db.mark(root.id, sessions.TRANSFERRED_TO):
        return False
    ws = db.get_workspace(root.workspace_id)
    newest = db.conn.execute("SELECT id FROM plans WHERE root_id=? ORDER BY created_at DESC LIMIT 1",
                             (root.id,)).fetchone()
    return ws is not None and os.path.isdir(ws.path) and newest is not None and newest["id"] == plan_id


def _new_session(db: DB, plan_id: str, repo_root: str) -> None:
    """Move the plan to a new supervisor, which is stopped again if the plan can't move."""
    if not os.path.isdir(repo_root):
        raise ServiceError("conflict", "This plan's repository is no longer on this machine, so no session can "
                           "revise it.", 409)
    row = next(iter(plan_find._local_rows(db, plan_id=plan_id, ask_library=False)), None)
    if row is None:
        raise ServiceError("not_found", "no such plan", 404)
    root_id = plan_ownership._start_session(db, repo_root)
    try:
        db.update_agent(root_id, task=f"Revise plan {plan_id}: {row['title']}")
        plan_find._adopt(db, row, root_id, repo_root)
    except Exception:
        plan_ownership._stop_builder(db, root_id)
        raise


def for_send_back(db: DB, plan_id: str, body: dict) -> tuple[dict, bool]:
    """Before a Send back is recorded: continue the plan's paused or closed session, or start one
    when it can't be continued. Returns the verdict to record and whether a new session took the
    plan over. A plan that closed takes a whole verdict again (never a follow-up), on a new draft
    if its version was approved. A live session's plan, or a stale screen, is left as it is."""
    from brindle import plan_docs
    from brindle.service import sessions as svc

    visuals.require_enabled()
    with plan_ownership._building(db, plan_id):     # a second press finds the first one's session
        p = plans.get(db, plan_id)
        visuals._unlocked(p["root_id"])
        root = db.get_agent(p["root_id"])
        closed = p["state"] == plans.CLOSED
        paused = p["state"] in ("open", "redirected") and root is not None and root.status == "paused"
        if not (closed or paused) or not p["rev"] or body.get("rev") != p["rev"]:
            return body, False
        plans._check_version_on_screen(db.conn, p, body.get("on_screen_version", plans.NOT_SAID))
        continues = _can_continue(db, root, plan_id)
        if continues:
            svc.continue_(db, db.get_workspace(root.workspace_id), root.id)
        else:
            _new_session(db, plan_id, p["visual"]["repo_root"])
        if not closed:
            return body, not continues
        with db.tx() as c:      # sent back before, to a session that ended: this verdict replaces that one
            c.execute("UPDATE plans SET state='open' WHERE id=? AND rev=? AND state='redirected'", (plan_id, p["rev"]))
        body = {k: v for k, v in body.items() if k not in ("follow_up", "version")}
        if plans.phase(db, plan_id) == plans.P_APPROVED:
            body["rev"] = plans.start_draft(db, plan_id, author=plan_docs.PERSON, rev=p["rev"])["draft_rev"]
        return body, not continues
