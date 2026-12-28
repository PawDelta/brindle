"""A builder asks, while it builds a plan's version, to revise that plan; the person answers in the session.

The backend below is built. The app and the shared plan's live draft (parts 2 and 3) each drop their own
test's expected failure.

**What stays true.** A request writes its own row and an event, nothing else: the plan, its versions,
its queued work and its Library document are as they were until the person accepts. Only
``approval_sources.PERSON_IN_APP`` answers, handed over by the daemon's guarded route; the builder has
no tool that accepts. Accepting approves nothing: it opens the next draft and sends the builder the
feedback. The next version is asked for, signed off, approved and built as any other.

**The view** (a plain dict, as visual_offers returns; no DTO)::

    {"id", "plan_id", "title", "version", "rev", "reason", "state": "open" | "accepting", "requested_at"}

**Pins.** A row names the plan, the session that asked, the version building and ``plans.rev`` then. An
``open`` request counts only while all four still hold and that version is building. An ``accepting``
one has been answered: it follows its plan to another session, and counts while the draft it opened
(``draft_rev``) is the plan's draft: the pinned version is still the latest, the newest
``draft:<rev>`` event in plan_history_events is ``draft:<draft_rev>``, and ``plans.rev >= draft_rev``.
(A discard takes ``plans.rev`` back below it, and a draft started later has a newer event.) Nor does it
count once the plan is cancelled or taken. A row that no longer counts is not shown, is refused as
``stale``, and becomes ``expired`` at the next :func:`request` or :func:`recover`.

**Accepting** takes two steps, each recorded in the transaction of its own effect, so stopping
anywhere leaves either an ``open`` request and an untouched plan, or an ``accepting`` one that
:func:`recover` or a second press finishes::

    open --start_draft's transaction--> accepting --decide's transaction--> accepted

1. ``plans.start_draft(author=PERSON, rev=<pinned>, on_screen_version=<pinned>, claim=...)``. ``claim`` is
   an optional ``(connection, draft_rev)`` callback run in its write transaction once the new
   revision is numbered and before anything is written. It sets state, draft_rev and note while the
   request is ``open`` and still counts, and raises ``stale`` when no row matched, which rolls the draft
   back. start_draft opens the Library's draft first, so an unreachable Library leaves the request open.
   The plan's revision guard is held from the look that finds the request open until the claim, and a
   decline takes it exclusively: a declined request can't open the Library's draft.
2. A shared plan is synced *after* the draft opens and before the verdict, which brings in comments
   teammates wrote since the last pass; a sync that fails sends nothing and leaves the request
   ``accepting``. Then ``plans.decide(rev=<plans.rev now>, approved=False, note=<the row's>,
   approval=PERSON_IN_APP, on_screen_version=<pinned>)`` sends the note and every open comment in one
   message, and lets the builder revise. decide writes no plan text, so words written in the draft
   meanwhile stay. In that transaction, once it has claimed the redirect, it calls :func:`finish`. Two
   finishers at once: decide lets one through, and the other finds the row ``accepted`` and reports success.

**The builder's text on a shared plan.** After start_draft, ``plan_shares.local_rev`` still names the
frozen version, so ``plan_docs.draft`` returns None: the builder's revision would stay on this machine,
come back as suggestions, and the next version would freeze the old words. ``plan_docs.draft`` must
also take a draft nobody has written in here (``shared_docs._unwritten_draft``) as the live one.

Errors (ServiceError): ``invalid`` 400, ``forbidden`` 403, ``not_found`` 404, ``not_building`` 409,
``already_requested`` 409, ``stale`` 409, ``library_refused`` 503; ``locked`` 403 under another sign-in;
``plan_busy`` and ``restore_in_progress`` 409 while the plan is being changed or synced (try again).

Events, both with ``visual`` (the plan) and ``request``: ``visual.plan_revision_requested`` and
``visual.plan_revision_resolved``. The app reads the request again on either.

Parts:

1. Backend: this module, the sync in step 2 included; ``claim`` in ``plans.start_draft``; the
   :func:`finish` call in ``plans.decide``; :func:`recover` in ``daemon/lifecycle._sync_shared_docs``,
   before its Library sync, which raises when signed out; ``mcp_server.request_plan_revision``.
   ``tests/test_plan_revision_request.py``.
2. App: ``PlanRevisionRequest.tsx``, and its mount beside OfferChip in SessionScreen.
   ``PlanRevisionRequest.test.tsx``.
3. Shared plans, after part 1: the ``plan_docs.draft`` condition.
   ``tests/test_shared_plan_docs.py -k building_revision_request``.
"""

from __future__ import annotations

import logging
import secrets
import time
from sqlite3 import Connection, Row
from typing import Any

from brindle import approval_sources, bus, plan_docs, plans, visuals
from brindle.db import DB, PERSON_SENDER, Agent
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

# plan_revision_requests.state
OPEN = "open"               # waiting for the person
ACCEPTING = "accepting"     # accepted, its draft opened; the builder hasn't been sent the feedback yet
ACCEPTED = "accepted"
DECLINED = "declined"
EXPIRED = "expired"         # the plan moved on before it was answered, or its draft was discarded

# The requests that still count (Pins, above), judged in one statement so no answer mixes two moments.
_COUNTS = (
    " FROM plan_revision_requests r JOIN plans p ON p.id=r.plan_id JOIN visuals v ON v.id=p.id"
    " JOIN plan_versions latest ON latest.plan_id=p.id"
    " AND latest.version=(SELECT MAX(version) FROM plan_versions WHERE plan_id=p.id)"
    " WHERE latest.version=r.version AND ("
    f"(r.state='{OPEN}' AND p.root_id=r.root_id AND p.rev=r.rev AND latest.rev=r.rev"
    f" AND p.state='approved' AND latest.state='{plans.V_BUILDING}')"
    f" OR (r.state='{ACCEPTING}' AND p.rev>=r.draft_rev AND p.state IN ('open','redirected','{plans.CLOSED}')"
    " AND r.draft_rev=(SELECT MAX(rev) FROM plan_history_events"
    f" WHERE plan_id=p.id AND event_key GLOB '{plan_docs.DRAFT}:*')))"
)
_COUNTING_IDS = f"(SELECT r.id{_COUNTS})"


def _counting(c: Connection, where: str, *args: Any) -> Row | None:
    """The oldest request that still counts and matches ``where``, with its plan's session, revision and title now."""
    return c.execute(f"SELECT r.*, p.root_id AS plan_root, p.rev AS plan_rev, v.title{_COUNTS}"
                     f" AND {where} ORDER BY r.created_at LIMIT 1", args).fetchone()


def _stored(db: DB, request_id: str) -> Row:
    row = db.conn.execute("SELECT * FROM plan_revision_requests WHERE id=?", (request_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such request", 404)
    return row


def _stale() -> ServiceError:
    return ServiceError("stale", "the plan has moved on since this request, or it was already answered; "
                                 "read the plan again", 409)


def _expire(c: Connection, plan_id: str | None = None) -> list[Row]:
    """Mark the unanswered or unfinished requests that no longer count (plan ``plan_id``'s, or every plan's)."""
    return c.execute("UPDATE plan_revision_requests SET state=?, changed_at=? WHERE state IN (?,?)"
                     f" AND (? IS NULL OR plan_id=?) AND id NOT IN {_COUNTING_IDS} RETURNING id, plan_id",
                     (EXPIRED, time.time(), OPEN, ACCEPTING, plan_id, plan_id)).fetchall()


def _publish(db: DB, kind: str, plan_id: str, request_id: str) -> None:
    row = db.conn.execute("SELECT root_id FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is not None:
        bus.publish_agent(db, f"visual.plan_revision_{kind}", row["root_id"], visual=plan_id, request=request_id)


def _view(row: Row) -> dict:
    return {**{k: row[k] for k in ("id", "plan_id", "title", "version", "rev", "reason", "state")},
            "requested_at": row["created_at"]}


def request(db: DB, caller: Agent | None, plan_id: str, version: Any, rev: Any, reason: Any) -> dict:
    """The plan's own supervisor (``not_found`` for any other caller) asks to revise the version it is
    building. ``version`` and ``rev`` are what it read; ``stale`` if the plan has moved, ``not_building``
    if no version is building, ``already_requested`` while one still counts. ``reason`` is required text,
    refused if it holds a secret. Returns the view."""
    visuals.require_enabled()
    root, _ws = visuals._session(db, caller)
    version = plans._version_number(version)
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "rev (the plan revision you read) is a number", 400)
    reason = visuals._text(reason, "reason", visuals.MAX_NOTE, required=True)
    visuals._refuse_secrets([("your reason", reason)])
    request_id, at = "rr_" + secrets.token_hex(6), time.time()
    with db.tx() as c:
        p = plans._row(db, plan_id)
        if caller.id != root.id or p["root_id"] != root.id:
            raise ServiceError("not_found", "no such plan in this session", 404)
        latest = db.latest_plan_version(plan_id)
        if (p["state"] != "approved" or latest is None or latest["state"] != plans.V_BUILDING
                or plans._draft_open(p, latest)):
            raise ServiceError("not_building", "no version of this plan is building; revise it with propose_plan", 409)
        if (version, rev) != (latest["version"], p["rev"]):
            raise ServiceError("stale", f"version {latest['version']} (r{p['rev']}) is building now; read the plan "
                               "again", 409, rev=p["rev"])
        expired = _expire(c, plan_id)
        if _counting(c, "r.plan_id=?", plan_id) is not None:
            raise ServiceError("already_requested", "the person hasn't answered your last request to revise this "
                               "plan yet", 409)
        c.execute("INSERT INTO plan_revision_requests (id, plan_id, root_id, version, rev, reason, state, created_at,"
                  " changed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (request_id, plan_id, root.id, version, rev, reason, OPEN, at, at))
        view = _view(_counting(c, "r.id=?", request_id))
    for old in expired:
        _publish(db, "resolved", plan_id, old["id"])
    _publish(db, "requested", plan_id, request_id)
    return view


def current(db: DB, root_id: str) -> dict | None:
    """The session's request that still counts, ``open`` or ``accepting``, as the view. Writes nothing.
    ``locked`` under another sign-in; None for a kept plan that isn't this account's."""
    if not visuals.enabled():
        return None
    visuals._unlocked(root_id)
    row = _counting(db.conn, "p.root_id=?", root_id)
    if row is None or plans.hidden_kept_plans(db, [row["plan_id"]]):
        return None
    return _view(row)


def resolve(db: DB, root_id: str, request_id: str, version: Any, rev: Any, accept: bool, note: Any = None, *,
            approval: Any) -> dict:
    """The person's answer to the request on screen, for the version and revision shown with it. Returns
    ``{"accepted", "plan_id", "version", "draft_rev"}`` (``draft_rev`` None when declined).

    Declining an ``open`` request records it and queues the builder's message, with the note, in one
    transaction. Accepting an ``accepting`` one finishes it with the note kept from the first press;
    declining it is ``stale``."""
    plan_id = _stored(db, request_id)["plan_id"]
    plans._person_only(plan_id, approval, "answers a request to revise a plan")
    visuals._unlocked(root_id)
    plans.require_kept_owner(db, plan_id)
    # Checked before the draft opens: decide would refuse it only once the build is paused.
    note = visuals._text(note, "note", visuals.MAX_NOTE)
    visuals._refuse_secrets([("your note", note)])
    asked = _counting(db.conn, "r.id=? AND p.root_id=? AND r.version=? AND r.rev=?", request_id, root_id, version, rev)
    if asked is None:
        raise _stale()
    if not accept:
        _decline(db, asked, note)
        return {"accepted": False, "plan_id": plan_id, "version": version, "draft_rev": None}
    if asked["state"] == OPEN:
        def claim(c: Connection, draft_rev: int) -> None:
            if not c.execute("UPDATE plan_revision_requests SET state=?, draft_rev=?, note=?, changed_at=?"
                             f" WHERE id=? AND state=? AND id IN {_COUNTING_IDS}",
                             (ACCEPTING, draft_rev, note, time.time(), request_id, OPEN)).rowcount:
                raise _stale()

        try:
            # Held from this look until the claim: start_draft opens the Library's draft before it claims, and a
            # decline landing between the two would leave that draft open.
            with plan_docs.revision_guard(db, plan_id):
                if _counting(db.conn, "r.id=? AND r.state=?", request_id, OPEN) is None:
                    raise _stale()
                plans.start_draft(db, plan_id, author=plan_docs.PERSON, rev=rev, on_screen_version=version,
                                  claim=claim)
        except ServiceError:
            # Another press of the same Accept got there first: this one finishes it with that one's note.
            if _stored(db, request_id)["state"] not in (ACCEPTING, ACCEPTED):
                raise
    done = _send_feedback(db, request_id, approval)
    return {"accepted": True, "plan_id": plan_id, "version": version, "draft_rev": done["draft_rev"]}


def _decline(db: DB, asked: Row, note: str | None) -> None:
    lines = [f"The person declined your request to revise plan {asked['plan_id']}. Keep building Version "
             f"{asked['version']} as approved."]
    if note:
        lines.append(f"Their note: {note}")
    # Exclusive: refused (``plan_busy``) while an accept is opening the draft.
    with plan_docs.revision_guard(db, asked["plan_id"], withdrawing=True), db.tx() as c:
        if not c.execute("UPDATE plan_revision_requests SET state=?, note=?, changed_at=?"
                         f" WHERE id=? AND state=? AND id IN {_COUNTING_IDS}",
                         (DECLINED, note, time.time(), asked["id"], OPEN)).rowcount:
            raise _stale()
        queued = plans._queue_message(c, asked["plan_root"], "\n".join(lines), plan_id=asked["plan_id"],
                                      sender_id=PERSON_SENDER)
    plans.push_queued(db, asked["plan_root"], queued, sender_id=PERSON_SENDER)
    _publish(db, "resolved", asked["plan_id"], asked["id"])


def _accepting(db: DB, request_id: str) -> Row:
    row = _counting(db.conn, "r.id=? AND r.state=?", request_id, ACCEPTING)
    if row is None:
        raise _stale()
    return row


def _send_feedback(db: DB, request_id: str, approval: Any) -> Row:
    """Accepting's second step: bring in teammates' comments, then send the plan back. Returns the
    request's row, ``accepted`` by this call or by another finisher meanwhile."""
    try:
        plan_id = _accepting(db, request_id)["plan_id"]
        plans._in_library("bring in this plan's newest comments", lambda: _sync(db, plan_id))
        asked = _accepting(db, request_id)      # again: the sync can bring in text, or a version frozen there
        plans.decide(db, plan_id, asked["plan_rev"], False, note=asked["note"], approval=approval,
                     on_screen_version=asked["version"])
    except ServiceError:
        if _stored(db, request_id)["state"] != ACCEPTED:
            raise
    return _stored(db, request_id)


def _sync(db: DB, plan_id: str) -> None:
    """Sync the plan if the Library has it. The Library refusing only the plan's text is no failure
    here: the comments were pulled before the text was sent (as plans._check_with_library)."""
    from brindle.pro import shared_docs

    share = shared_docs.link(db, plan_id)
    if share is None or share["doc_id"] is None:
        return
    try:
        shared_docs.sync(db, plan_id)
    except Exception as e:  # noqa: BLE001 - only looked at: anything else is raised again
        if not getattr(e, "refused_text", False):
            raise


def finish(c: Connection, plan_id: str, note: str | None) -> list[str]:
    """In the transaction of any verdict that sends the plan back: mark its ``accepting`` request
    ``accepted`` and return the lines the builder's message opens with, saying its request was accepted
    and giving the kept note unless ``note``, the verdict's own, is the same. ``[]`` with none. So the
    person's own Request changes, made before recovery ran, finishes it too."""
    rows = c.execute("UPDATE plan_revision_requests SET state=?, changed_at=? WHERE plan_id=? AND state=?"
                     f" AND id IN {_COUNTING_IDS} RETURNING version, note",
                     (ACCEPTED, time.time(), plan_id, ACCEPTING)).fetchall()
    lines = [f"They accepted your request to revise it: building Version {r['version']} is paused until the next "
             "version is approved and built." for r in rows]
    return lines + [f"Their note on your request: {r['note']}" for r in rows if r["note"] and r["note"] != note]


def finished(db: DB, plan_id: str) -> None:
    """After the transaction in which :func:`finish` accepted plan ``plan_id``'s request: tell the app."""
    row = db.conn.execute("SELECT id FROM plan_revision_requests WHERE plan_id=? AND state=?"
                          " ORDER BY changed_at DESC LIMIT 1", (plan_id, ACCEPTED)).fetchone()
    if row is not None:
        _publish(db, "resolved", plan_id, row["id"])


def recover(db: DB) -> int:
    """The daemon's pass: finish each ``accepting`` request that still counts and whose plan is ``open``,
    and expire those that no longer count. One on a plan closed with its session waits for it to reopen.
    One failure is logged and left for the next pass. Returns how many it finished."""
    if not visuals.enabled() or db.conn.execute("SELECT 1 FROM plan_revision_requests WHERE state IN (?,?)",
                                                (OPEN, ACCEPTING)).fetchone() is None:
        return 0
    with db.tx() as c:
        expired = _expire(c)
    for row in expired:
        _publish(db, "resolved", row["plan_id"], row["id"])
    done = 0
    for row in db.conn.execute("SELECT id, plan_id FROM plan_revision_requests WHERE state=? ORDER BY created_at",
                               (ACCEPTING,)).fetchall():
        try:
            if plans._row(db, row["plan_id"])["state"] == "open":
                # Only the person's own accept, through the guarded route, makes a request ``accepting``.
                _send_feedback(db, row["id"], approval_sources.PERSON_IN_APP)
                done += 1
        except ServiceError as e:       # the Library can't be reached, say
            log.info("brindle: the accepted request to revise plan %s isn't finished yet (%s); the next pass tries "
                     "again", row["plan_id"], e.code)     # not its message, which can name another account
        except Exception:  # noqa: BLE001 - it stays accepting: the next pass finishes it
            log.warning("brindle: couldn't finish the accepted request to revise plan %s", row["plan_id"],
                        exc_info=True)
    return done
