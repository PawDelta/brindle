"""Give a plan whose session stopped a running one, so the person's Send back reaches a supervisor."""
from __future__ import annotations

import os

from brindle import plan_find, plan_ownership, plans, sessions, visuals
from brindle.db import Agent, DB
from brindle.service.errors import ServiceError


def _stopped(db: DB, root: Agent | None) -> bool:
    """Whether ``root``'s chat can be continued: paused, or failed with nothing of it running
    (``failed`` also marks a live chat, after an error on one turn)."""
    return root is not None and (root.status == "paused"
                                 or root.status == "failed" and not plan_find._live(db, root))


def _rival(db: DB, root_id: str, plan_id: str) -> bool:
    """Whether session ``root_id`` has, or gets back when continued (plans.reopen_with_session),
    another plan the person hasn't approved: a session holds one at a time."""
    rows = db.conn.execute("SELECT id, state FROM plans WHERE root_id=? ORDER BY created_at DESC", (root_id,)).fetchall()
    return any(r["id"] != plan_id and (r["state"] in plans.HOLDING or i == 0 and r["state"] == plans.CLOSED)
               for i, r in enumerate(rows))


def _owner(db: DB, root: Agent | None, plan_id: str) -> str:
    """Which session takes the plan: its own, still ``running`` or to be ``continued``, or a
    ``new`` one. Refused, with nothing started, when its own runs but can't take it."""
    if root is None:
        return "new"
    moved = db.mark(root.id, sessions.TRANSFERRED_TO) is not None
    free = not moved and not _rival(db, root.id, plan_id)
    if _stopped(db, root):
        ws = db.get_workspace(root.workspace_id)
        return "continued" if free and ws is not None and os.path.isdir(ws.path) else "new"
    if not plan_find._live(db, root):
        return "new"
    if free and root.dismissed_at is None and root.status != "done":
        return "running"
    raise ServiceError("plan_live", "This plan's session is still running and can't take it back now: it has another "
                       "open plan, or is closing. Finish that plan or close the session, then send this back.", 409)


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
    with db.tx() as c:      # queued with the move, not with the verdict: a verdict that fails after it can't lose it
        plans._queue_message(c, root_id, f"You are taking over plan {plan_id} (\"{row['title']}\"): the session that "
                             "had it has ended. Read it with read_plan. What the person wants changed follows.", plan_id=plan_id)


def for_send_back(db: DB, plan_id: str, body: dict) -> tuple[dict, bool]:
    """Before a Send back is recorded: continue the plan's stopped session, or start one when it
    can't be continued. Returns the verdict to record and whether it was sent back before, to a
    session that stopped without revising it (plans.decide's ``again``). The plan takes a whole
    verdict again, never a follow-up, on a new draft if its version was approved or shipped. Whatever would
    refuse the verdict is checked first, so a refused one starts and moves nothing. A live
    session's plan, or a stale screen, is left as it is, for the verdict's own checks."""
    from brindle import plan_docs
    from brindle.pro import shared_docs
    from brindle.service import sessions as svc

    visuals.require_enabled()
    with plan_ownership._building(db, plan_id):     # a second press finds the first one's session
        p = plans.get(db, plan_id)
        visuals._unlocked(p["root_id"])
        root = db.get_agent(p["root_id"])
        follow_up = bool(body.get("follow_up"))
        if p["state"] != plans.CLOSED:
            # A window showing another state than the plan's is out of date: its verdict is refused.
            if p["state"] != ("redirected" if follow_up else "open"):
                return body, False
            if not _stopped(db, root):
                if follow_up and root is not None and root.status == "failed" and not plan_docs.pending(db, p)[2]:
                    # The app offers Send back on any failed chat: say so, rather than seem to have sent it.
                    raise ServiceError("nothing_new", "Its session is still running and has this feedback already. "
                                       "Add a comment to send more.", 409)
                return body, False
        if not p["rev"] or (body.get("rev") != p["rev"]
                            and not plans.came_in_as(db, p, plans._version(body.get("version")))):
            return body, False
        if follow_up and p["owner"] != (shared_docs.account() or ""):
            return body, False      # plan_followup refuses it
        plans._check_version_on_screen(db.conn, p, body.get("on_screen_version", plans.NOT_SAID))
        before = p["decision"] or {}
        again = before.get("approved") is False
        if again:       # the comments on the doc come from plan_docs.pending
            body = {**body, "note": "\n\n".join(n for n in (before.get("note"), body.get("note")) if n) or None,
                    "comments": [*(before.get("comments") or []), *(body.get("comments") or [])]}
        plans._feedback(db, p, body.get("picks"), body.get("comments"), body.get("note"))
        plan_docs._attachments(db, p, body.get("attachments"))
        owner = _owner(db, root, plan_id)
        if owner == "continued":
            svc.continue_(db, db.get_workspace(root.workspace_id), root.id)
        elif owner == "new":
            _new_session(db, plan_id, p["visual"]["repo_root"])
        rev = p["rev"]
        # This plan, whichever one continuing the session reopened; a verdict sent before is replaced by this one.
        with db.tx() as c:
            c.execute("UPDATE plans SET state='open' WHERE id=? AND rev=? AND state IN ('redirected',?)",
                      (plan_id, rev, plans.CLOSED))
        if plans.phase(db, plan_id) in (plans.P_APPROVED, plans.P_SHIPPED):      # shipped before its Build
            rev = plans.start_draft(db, plan_id, author=plan_docs.PERSON, rev=rev)["draft_rev"]
        return {**{k: v for k, v in body.items() if k not in ("follow_up", "version")}, "rev": rev}, again
