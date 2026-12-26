"""Deliver additional feedback on an existing redirect without casting another verdict."""

import logging

from brindle import agents, approval_sources, bus, plan_docs, plans, visuals
from brindle.db import DB, PERSON_SENDER
from brindle.pro import shared_docs
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)


def _header(plan_id: str) -> str:
    return f"Additional feedback on redirected plan {plan_id} "


def drop_unread(c, plan_id: str) -> None:
    """In the transaction of a verdict that carries all the feedback sent before: take back
    the messages with it that nobody has read, so it arrives once."""
    for header in (_header(plan_id), plans._verdict_header(plan_id, False)):
        c.execute("DELETE FROM inbox WHERE delivered_at IS NULL AND id IN (SELECT message_id FROM plan_messages"
                  " WHERE plan_id=?) AND substr(body, 1, ?)=?", (plan_id, len(header), header))


def send(db: DB, plan_id: str, body: dict, *, approval) -> dict:
    plans._person_only(plan_id, approval, "sends follow-up feedback")
    sender_id = PERSON_SENDER if approval_sources.from_person(approval) else None
    rev = body.get("rev")
    if type(rev) is not int or rev < 1:
        raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    if (body.get("approved") is not False or body.get("version") is not None
            or body.get("picks") not in (None, {}) or body.get("comments") not in (None, [])
            or body.get("note") not in (None, "") or body.get("attachments") not in (None, [])):
        raise ServiceError("invalid", "a follow-up sends only comments already on the plan", 400)

    with plan_docs.revision_guard(db, plan_id), db.tx() as c:
        p = plans.get(db, plan_id)
        visuals._unlocked(p["root_id"])
        # Signed-out plans store "". A legacy NULL proves no ownership, even when signed out.
        if p["owner"] != (shared_docs.account() or ""):
            raise ServiceError("forbidden", "only the plan owner can send feedback", 403)
        if rev != p["rev"]:
            raise ServiceError("stale", "read the current plan revision", 409, rev=p["rev"])
        verdict = p["decision"] or {}
        if p["state"] != "redirected" or verdict.get("approved") is not False or verdict.get("rev") != rev:
            raise ServiceError("decided", "this revision has no redirect to follow up on", 409)

        lines, _, threads = plan_docs.pending(db, p)
        if not threads:
            return p
        # pending emits one line per thread or reply, then the edits already sent with the verdict.
        header = f"{_header(plan_id)}(r{rev})."
        text = "\n".join([header, *lines[:len(threads)]])
        queued = plans._queue_message(c, p["root_id"], text, plan_id=plan_id, sender_id=sender_id)
        plan_docs.mark_sent(c, threads, rev)

    bus.publish_agent(db, "message.queued", p["root_id"], message_id=queued, sender_id=sender_id)
    try:
        agents.flush(db, p["root_id"])
    except Exception:  # noqa: BLE001 - the inbox retains the message for the next turn
        log.warning("Couldn't push follow-up for plan %s, it stays queued", plan_id, exc_info=True)
    plan_docs._changed(db, p, rev)
    return plans.get(db, plan_id)
