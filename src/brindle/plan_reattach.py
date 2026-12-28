"""Give a plan whose session stopped a running one, so what the person asks for (Send back, Compare)
reaches a supervisor."""
from __future__ import annotations

import os
from typing import NamedTuple

from brindle import agents, disk, git, plan_find, plan_ownership, plans, session_sync, sessions, visuals
from brindle.db import Agent, DB
from brindle.service.errors import ServiceError

# Which session takes the plan (_owner): its own, at work or to be continued, or a new one.
RUNNING, CONTINUED, NEW = "running", "continued", "new"


class Working(NamedTuple):
    root_id: str
    how: str


def builder_of(db: DB, p: dict) -> str:
    """The session working on plan ``p``: the one place that says which it is."""
    return p["root_id"]


def working_session(db: DB, plan_id: str, *, task: str, reopens: bool) -> Working:
    """The session working on the plan (:func:`builder_of`), running: continued if it stopped, or
    replaced by a new one that takes the plan over, as :func:`_owner` decides. Call it holding
    ``plan_ownership._building(db, plan_id)``, once the action it is for has been checked. It
    starts no draft and leaves an approved plan's state and versions alone. ``task``: what a new
    session is named for ("Revise", "Compare"). ``reopens``: see :func:`_owner`. A new session starts
    from the plan's code (:func:`_code_start`); with no record of it, Send back starts from the
    default branch, while Compare, which records the commit it reads as built, is refused (``no_code``)."""
    p = plans.get(db, plan_id)
    root = db.get_agent(builder_of(db, p))
    how = _owner(db, root, plan_id, reopens=reopens)
    if how == CONTINUED:
        _continue(db, root)
    elif how == NEW:
        repo_root = p["visual"]["repo_root"]
        start = _code_start(db, root, plan_id, repo_root) if os.path.isdir(repo_root) else None
        if start is None and not reopens and os.path.isdir(repo_root):
            raise ServiceError("no_code", "The session that built this plan is gone, and brindle has no record of the "
                               "branch its code is on, so it can't tell which code to compare. In a session on that "
                               "branch, ask the supervisor to find this plan; then compare again.", 409)
        return Working(_new_session(db, plan_id, repo_root, task=task, start=start), how)
    return Working(root.id, how)


def running(db: DB, p: dict) -> bool:
    """Whether :func:`working_session` would leave plan ``p`` with its own session, at work, when
    nothing reopens the plan. Starts and changes nothing, and never raises, so reading a plan can't
    fail on it: a session :func:`_owner` can't answer for (tmux can't be asked) or refuses to move
    the plan from (it is still live) is not stopped."""
    try:
        return _owner(db, db.get_agent(builder_of(db, p)), p["id"], reopens=False) == RUNNING
    except ServiceError:
        return True


def _stopped(db: DB, root: Agent | None) -> bool:
    """Whether ``root``'s chat can be continued: paused, or not closed and nothing of it running.
    Its status alone doesn't say: ``failed`` also marks a live chat, after an error on one turn,
    and a window that just closed is recorded only later (view._stopped_root)."""
    return root is not None and (root.status == "paused" or root.dismissed_at is None and root.status != "done"
                                 and not plan_find._live(db, root))


def _continue(db: DB, root: Agent) -> None:
    """Continue the stopped session ``root``, recorded as stopped first if nothing has yet: read
    again under the lock every resume takes, so one that is starting up now is left alone."""
    from brindle import view
    from brindle.service import sessions as svc

    with agents.resume_lock(root.id):
        now = db.get_agent(root.id)
        if now.status not in ("paused", "failed"):
            if plan_find._live(db, now):
                return
            # Workers in windows of their own can outlive the chat; ones that ran inside it can't.
            view.record_stopped(db, [m for m in agents.tree(db, root.id) if m.id == root.id
                                     or not (agents.runs_process(m) and plan_find._live(db, m))])
        svc.continue_(db, db.get_workspace(root.workspace_id), root.id)


def _rival(db: DB, root_id: str, plan_id: str) -> bool:
    """Whether session ``root_id`` has, or gets back when continued (plans.reopen_with_session),
    another plan the person hasn't approved, and plan ``plan_id`` isn't one of those with it: a
    plan left closed isn't put back beside them."""
    mine = {r["id"] for r in plans.closed_with_session(db.conn, root_id)} | {r["id"] for r in db.conn.execute(
        f"SELECT id FROM plans WHERE root_id=? AND state IN ({','.join('?' * len(plans.HOLDING))})",
        (root_id, *plans.HOLDING))}
    return bool(mine) and plan_id not in mine


def _owner(db: DB, root: Agent | None, plan_id: str, *, reopens: bool) -> str:
    """Which session takes the plan: its own, still ``RUNNING`` or to be ``CONTINUED``, or a
    ``NEW`` one. Refused, with nothing started, when its own runs but can't take it.
    ``reopens``: the plan becomes unapproved again (Send back), which :func:`_rival` can rule
    out. Comparing leaves the plan approved: another open plan doesn't matter."""
    if root is None:
        return NEW
    moved = db.mark(root.id, sessions.TRANSFERRED_TO) is not None
    free = not moved and not (reopens and _rival(db, root.id, plan_id))
    if _stopped(db, root):
        ws = db.get_workspace(root.workspace_id)
        return CONTINUED if free and ws is not None and os.path.isdir(ws.path) else NEW
    if free and root.dismissed_at is None and root.status != "done":
        return RUNNING
    if not plan_find._live(db, root):
        return NEW
    raise ServiceError("plan_live", "This plan's session is still running and can't take it back now: it has another "
                       "open plan, or is closing. Finish that plan or close the session, then try again.", 409)


def _code_start(db: DB, root: Agent | None, plan_id: str, repo_root: str) -> str | None:
    """The commit that has the code of a plan whose session ``root`` can't go on: the default branch
    once the session's work is all there, else the last commit of the session's own branch, read
    from its worktree's record or the one kept when it was removed. None when neither says."""
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is not None:
        tip = disk.kept_tip(repo_root, ws.branch)
    else:
        kept = db.conn.execute("SELECT tip FROM retained_plan_refs WHERE plan_id=?", (plan_id,)).fetchone()
        tip = kept["tip"] if kept else None
    if tip is None or not git.ok(["cat-file", "-e", f"{tip}^{{commit}}"], repo_root):
        return None
    default = session_sync.fresh_start(repo_root)
    # Only git says so: a merged PR's record doesn't name the branch it was merged into.
    merged = git.ok(["merge-base", "--is-ancestor", tip, default], repo_root) or disk.applied(repo_root, tip, default)
    return default if merged else tip


def _new_session(db: DB, plan_id: str, repo_root: str, *, task: str, start: str | None) -> str:
    """Move the plan to a new supervisor on commit ``start`` (None: the default branch), which is
    stopped again if the plan can't move. Its id."""
    if not os.path.isdir(repo_root):
        raise ServiceError("conflict", "This plan's repository is no longer on this machine, so no session can "
                           "take it.", 409)
    row = next(iter(plan_find._local_rows(db, plan_id=plan_id, ask_library=False)), None)
    if row is None:
        raise ServiceError("not_found", "no such plan", 404)
    root_id = plan_ownership._start_session(db, repo_root, **({"start": start} if start else {}))
    try:
        db.update_agent(root_id, task=f"{task} plan {plan_id}: {row['title']}")
        plan_find._adopt(db, row, root_id, repo_root)
    except Exception:
        plan_ownership._stop_builder(db, root_id)
        raise
    with db.tx() as c:      # queued with the move, not with the verdict: a verdict that fails after it can't lose it
        plans._queue_message(c, root_id, f"You are taking over plan {plan_id} (\"{row['title']}\"): the session that "
                             "had it has ended. Read it with read_plan. What the person asks for follows.", plan_id=plan_id)
    return root_id


def for_send_back(db: DB, plan_id: str, body: dict) -> dict:
    """Before a Send back is recorded: continue the plan's stopped session, or start one when it
    can't be continued. Returns the verdict to record. The plan takes a whole verdict again, never a
    follow-up, on a new draft if its version was approved or shipped; what it was sent back with before and
    nobody acted on stays on it, and plans.decide carries it. Whatever would
    refuse the verdict is checked first, so a refused one starts and moves nothing. A live
    session's plan, or a stale screen, is left as it is, for the verdict's own checks."""
    from brindle import plan_docs
    from brindle.pro import shared_docs

    visuals.require_enabled()
    # A second press finds the first one's session, and another plan of that session finds this one open.
    with (plan_ownership._building(db, plan_id),
          plan_ownership._building(db, plans.get(db, plan_id)["root_id"])):
        p = plans.get(db, plan_id)
        visuals._unlocked(p["root_id"])
        root = db.get_agent(p["root_id"])
        follow_up = bool(body.get("follow_up"))
        if p["state"] != plans.CLOSED:
            # A window showing another state than the plan's is out of date: its verdict is refused.
            if p["state"] != ("redirected" if follow_up else "open"):
                return body
            if not _stopped(db, root):
                if follow_up and root is not None and root.status == "failed" and not plan_docs.pending(db, p)[2]:
                    # The app offers Send back on any failed chat: say so, rather than seem to have sent it.
                    raise ServiceError("nothing_new", "Its session is still running and has this feedback already. "
                                       "Add a comment to send more.", 409)
                return body
        if not p["rev"] or type(body.get("rev")) is not int or (
                body["rev"] != p["rev"] and not plans.came_in_as(db, p, plans._version(body.get("version")))):
            return body
        if follow_up and p["owner"] != (shared_docs.account() or ""):
            return body      # plan_followup refuses it
        plans._check_version_on_screen(db.conn, p, body.get("on_screen_version", plans.NOT_SAID))
        plans._feedback(db, p, body.get("picks"), body.get("comments"), body.get("note"))
        plan_docs._attachments(db, p, body.get("attachments"))
        working_session(db, plan_id, task="Revise", reopens=True)
        rev = p["rev"]
        # This plan, whichever one continuing the session reopened.
        with db.tx() as c:
            c.execute("UPDATE plans SET state='open' WHERE id=? AND rev=? AND state IN ('redirected',?)",
                      (plan_id, rev, plans.CLOSED))
        if plans.phase(db, plan_id) in (plans.P_APPROVED, plans.P_SHIPPED):      # shipped before its Build
            rev = plans.start_draft(db, plan_id, author=plan_docs.PERSON, rev=rev)["draft_rev"]
        return {**{k: v for k, v in body.items() if k not in ("follow_up", "version")}, "rev": rev}
