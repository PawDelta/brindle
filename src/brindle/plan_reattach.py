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


def _can_continue(db: DB, root: Agent | None, plan_id: str) -> bool:
    """Whether continuing ``root`` brings this plan back: its worktree is still there, its work
    didn't move to another session, and this is the plan plans.reopen_with_session reopens."""
    if not _stopped(db, root) or db.mark(root.id, sessions.TRANSFERRED_TO):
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
    with db.tx() as c:      # queued with the move, not with the verdict: a verdict that fails after it can't lose it
        plans._queue_message(c, root_id, f"You are taking over plan {plan_id} (\"{row['title']}\"): the session that "
                             "had it has ended. Read it with read_plan. What the person wants changed follows.", plan_id=plan_id)


def for_send_back(db: DB, plan_id: str, body: dict) -> tuple[dict, bool]:
    """Before a Send back is recorded: continue the plan's stopped session, or start one when it
    can't be continued. Returns the verdict to record and whether it was sent back before, to a
    session that stopped without revising it (plans.decide's ``again``). The plan takes a whole
    verdict again, never a follow-up, on a new draft if its version was approved. Whatever would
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
        plans._feedback(db, p, body.get("picks"), body.get("comments"), body.get("note"))
        plan_docs._attachments(db, p, body.get("attachments"))
        if _can_continue(db, root, plan_id):
            svc.continue_(db, db.get_workspace(root.workspace_id), root.id)
        else:
            _new_session(db, plan_id, p["visual"]["repo_root"])
        rev = p["rev"]
        if plans.phase(db, plan_id) == plans.P_APPROVED:    # it may ask the Library, and fail: nothing is lost yet
            rev = plans.start_draft(db, plan_id, author=plan_docs.PERSON, rev=rev)["draft_rev"]
        with db.tx() as c:      # sent back before, to a session that stopped: this verdict replaces that one
            c.execute("UPDATE plans SET state='open' WHERE id=? AND rev=? AND state='redirected'", (plan_id, rev))
        body = {**{k: v for k, v in body.items() if k not in ("follow_up", "version")}, "rev": rev}
        before = p["decision"] or {}
        again = before.get("approved") is False
        if again:       # the comments on the doc come from plan_docs.pending
            body |= {k: body.get(k) or before.get(k) for k in ("note", "comments")}
        return body, again
