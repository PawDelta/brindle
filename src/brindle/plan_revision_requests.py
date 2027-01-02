"""A builder asks, while it builds a plan's version, to revise that plan; the person answers in the session.

**What stays true.** A request writes its own row and an event, nothing else: the plan, its versions,
its queued work and its Library document are as they were until the person accepts. Only
``approval_sources.PERSON_IN_APP`` answers, handed over by the daemon's guarded route; the builder has
no tool that accepts. Accepting approves nothing: it opens the next draft and sends the builder the
feedback. The next version is asked for, signed off, approved and built as any other.

**The view** (a plain dict, as visual_offers returns; no DTO)::

    {"id", "plan_id", "title", "version", "rev", "reason", "state": "open" | "accepting", "note", "requested_at"}

**Pins.** A row names the plan, the session that asked, the version building and ``plans.rev`` then. An
``open`` request counts only while all four still hold and that version is building. An ``accepting``
one has been answered: it follows its plan to another session. Until its draft is open here
(``draft_rev`` NULL) it counts while the pinned version and revision are still the plan's, then while
the draft it opened (``draft_rev``) is the plan's draft: the pinned version is still the latest, the
newest ``draft:<rev>`` event in plan_history_events is ``draft:<draft_rev>``, and ``plans.rev >= draft_rev``.
(A discard takes ``plans.rev`` back below it, and a draft started later has a newer event.) Nor does it
count once the plan is cancelled or taken. A row that no longer counts is not shown, is refused as
``stale``, and becomes ``expired`` at the next :func:`request` or :func:`recover`.

**Accepting** records the answer and its note first, then takes two steps, each recorded in the
transaction of its own effect. Stopping anywhere after the answer leaves an ``accepting`` request that
:func:`recover` or a second press finishes with the first press's note::

    open --the answer--> accepting --start_draft's transaction--> draft_rev set --decide's--> accepted

1. The answer is committed before the Library is asked for anything, because the Library can open its
   draft and the reply be lost, or brindle stop. ``plans.start_draft(author=PERSON, rev=<pinned>,
   on_screen_version=<pinned>, preserve_signoffs=True)`` then opens the Library's draft (one already open
   there is taken as it is, so asking again opens no second one) and, in the transaction that opens
   the draft here, :func:`opened` records its ``draft_rev``. A draft another window opens meanwhile is
   taken the same way. Until then the plan's queued work waits (:func:`unopened`, plans.holding), and
   no as-built version replaces the pinned one.
   Only when the Library's draft is known not to be open (:func:`_never_opened`) does the request go
   back to ``open``, note kept, for the person to answer again; an unknown outcome stays ``accepting``.
   The plan's revision guard is held from the answer until the draft is open, and a decline or going
   back takes it exclusively: neither can cross an opening in flight.
2. A shared plan is synced *after* the draft opens and before the verdict, which brings in comments
   teammates wrote since the last pass; a sync that fails sends nothing and leaves the request
   ``accepting``. Then ``plans.decide(rev=<plans.rev now>, approved=False, note=<the row's>,
   approval=PERSON_IN_APP, on_screen_version=<pinned>)`` sends the note and every open comment in one
   message, and lets the builder revise. decide writes no plan text, so words written in the draft
   meanwhile stay. In that transaction, once it has claimed the redirect, it calls :func:`finish`. Two
   finishers at once: decide lets one through, and the other finds the row ``accepted`` and reports success.

**The builder's text on a shared plan.** After start_draft, ``plan_shares.local_rev`` still names the
frozen version. ``plan_docs.draft`` recognizes the unwritten draft opened on that version so the
builder's first edit reaches the live Library draft before the next version is frozen.

Errors (ServiceError): ``invalid`` 400, ``forbidden`` 403, ``not_found`` 404, ``not_building`` 409,
``already_requested`` 409, ``stale`` 409, ``library_refused`` 503; ``draft_unsupported`` 409 when the
Library is too old to open a draft and keep the sign-offs, ``unsent`` 409 when it lacks this version;
``not_sharer`` 409 under another account than the one that shared the plan; ``locked`` 403 under another
sign-in; ``plan_busy`` and ``restore_in_progress`` 409 while the plan is being changed or synced (try again).

Events, both with ``visual`` (the plan) and ``request``: ``visual.plan_revision_requested`` and
``visual.plan_revision_resolved``. The app reads the request again on either.

"""

from __future__ import annotations

import logging
import secrets
import time
from sqlite3 import Connection, Row
from typing import Any

from brindle import approval_sources, bus, paths, plan_docs, plans, visuals
from brindle.db import DB, PERSON_SENDER, Agent
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

# plan_revision_requests.state
OPEN = "open"               # waiting for the person
ACCEPTING = "accepting"     # accepted; its draft isn't open yet, or the builder hasn't been sent the feedback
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
    # Marked shipped meanwhile, the answer still stands.
    f" OR (r.state='{ACCEPTING}' AND r.draft_rev IS NULL AND p.rev=r.rev AND latest.rev=r.rev"
    f" AND p.state='approved' AND latest.state IN ('{plans.V_BUILDING}','{plans.V_SHIPPED}'))"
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
    return {**{k: row[k] for k in ("id", "plan_id", "title", "version", "rev", "reason", "state", "note")},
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
        previous = _counting(c, "r.plan_id=?", plan_id)
        if previous is not None:
            if previous["state"] == ACCEPTING:
                raise ServiceError("already_requested", "the person accepted your request. Feedback is on its way.", 409)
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


def _listed(db: DB, where: str, *args: Any) -> list[dict]:
    """Every request that still counts and matches ``where``, oldest first, as views with their session's
    ``root_id``, but a kept plan's that isn't this account's. Writes nothing."""
    if not visuals.enabled():
        return []
    rows = db.conn.execute(f"SELECT r.*, p.root_id AS plan_root, v.title{_COUNTS} AND {where}"
                           " ORDER BY r.created_at", args).fetchall()
    hidden = plans.hidden_kept_plans(db, [r["plan_id"] for r in rows]) if rows else set()
    return [{**_view(r), "root_id": r["plan_root"]} for r in rows if r["plan_id"] not in hidden]


def current(db: DB, root_id: str) -> list[dict]:
    """The session's requests that still count, ``open`` or ``accepting``: one for each plan that asks.
    ``locked`` under another sign-in."""
    if visuals.enabled():
        visuals._unlocked(root_id)
    return _listed(db, "p.root_id=?", root_id)


def waiting(db: DB, repo_root: str | None) -> list[dict]:
    """Every session's requests the person hasn't answered, for the Inbox. ``repo_root`` None: every repo's."""
    if repo_root is None:
        return _listed(db, "r.state=?", OPEN)
    return _listed(db, f"r.state=? AND {paths.sql_same('v.repo_root')}", OPEN, paths.sql_arg(repo_root))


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
    if asked["draft_rev"] is None:
        _open_draft(db, asked, note, answered=True)
    done = _send_feedback(db, request_id, approval)
    return {"accepted": True, "plan_id": plan_id, "version": version, "draft_rev": done["draft_rev"]}


def unopened(c: Connection, *, root_id: str | None = None, plan_id: str | None = None) -> list[str]:
    """The plans (session ``root_id``'s, or ``plan_id``) whose accepted request has no draft here yet, oldest
    request first. The Library may have opened it already, so none can go on as if nobody had accepted."""
    return [r["plan_id"] for r in c.execute(
        f"SELECT r.plan_id{_COUNTS} AND r.state='{ACCEPTING}' AND r.draft_rev IS NULL AND (p.root_id=? OR p.id=?)"
        " ORDER BY r.created_at", (root_id, plan_id))]


def opened(c: Connection, plan_id: str, draft_rev: int) -> None:
    """In plans.start_draft's transaction, before it changes the plan: the draft it opens is the one the
    plan's accepted request was waiting for."""
    c.execute("UPDATE plan_revision_requests SET draft_rev=?, changed_at=? WHERE plan_id=? AND state=?"
              f" AND draft_rev IS NULL AND id IN {_COUNTING_IDS}", (draft_rev, time.time(), plan_id, ACCEPTING))


def _open_draft(db: DB, asked: Row, note: str | None = None, *, answered: bool) -> None:
    """Accepting's first step: record the answer, then open the draft. ``answered``: the person is
    pressing Accept, with ``note``; otherwise only an answer already recorded is carried on. Each attempt
    stamps the row, so one that learns the draft isn't open can't undo a later attempt, and counts itself
    ``unsure`` until it shows that it opened nothing."""
    request_id, plan_id, at, counted = asked["id"], asked["plan_id"], time.time(), False
    try:
        with plan_docs.revision_guard(db, plan_id):
            with db.tx() as c:
                if answered:
                    c.execute("UPDATE plan_revision_requests SET state=?, note=?"
                              f" WHERE id=? AND state=? AND id IN {_COUNTING_IDS}",
                              (ACCEPTING, note, request_id, OPEN))
                if not c.execute(
                        "UPDATE plan_revision_requests SET changed_at=?, unsure=unsure+1 WHERE id=? AND state=?"
                        f" AND draft_rev IS NULL AND id IN {_COUNTING_IDS}", (at, request_id, ACCEPTING)).rowcount:
                    raise _stale()
            counted = True
            plans.start_draft(db, plan_id, author=plan_docs.PERSON, rev=asked["rev"],
                              on_screen_version=asked["version"], preserve_signoffs=True)
    except ServiceError as e:
        # Another press, or another window's draft, got there first: this one finishes it with the first note.
        if _stored(db, request_id)["draft_rev"] is not None:
            return
        if counted:
            _attempt_failed(db, asked, at, e)
        _publish(db, "requested", plan_id, request_id)      # accepted, or back to be answered: read it again
        raise


def _attempt_failed(db: DB, asked: Row, at: float, e: ServiceError) -> None:
    """Record what attempt ``at``'s failure shows, before trying to put the request back: a plan busy
    now is put back by a later attempt, which must still know that no earlier one opened the draft.
    A refusal that shows no draft is open clears every attempt (while ``at`` is still the latest);
    having sent nothing clears only this one."""
    closed = _never_opened(e, first=False)
    if not (closed or _never_opened(e, first=True)):
        return
    with db.tx() as c:
        row = c.execute("UPDATE plan_revision_requests SET unsure=CASE WHEN ? AND changed_at=? THEN 0"
                        " ELSE unsure-1 END WHERE id=? AND state=? AND draft_rev IS NULL RETURNING unsure",
                        (closed, at, asked["id"], ACCEPTING)).fetchall()
    if row and row[0]["unsure"] == 0:
        _ask_again(db, asked, at)


def _never_opened(e: ServiceError, first: bool) -> bool:
    """Whether a failed attempt shows that the Library's draft isn't open. shared_docs.open_draft reads the
    draft and finds it frozen before it refuses or posts, so its own refusals and a 4xx to the post show
    it. So does the Library's own ``not_found``: a document that is gone has no draft. ``first``: ask only
    about this attempt, for which it is enough that it sent no post, as when the sign-in or its
    entitlement stopped it (analysis_docs.require_entitlement raises before anything is sent)."""
    from brindle.pro import analysis_docs, auth

    if e.code in ("draft_unsupported", "unsent", "stale"):
        return True
    cause = e.__cause__
    if isinstance(cause, analysis_docs.Refused):
        return (cause.status, cause.code) == (404, "not_found") or (
            400 <= cause.status < 500 and cause.status not in (408, 425, 429)
            and (first or cause.request_bytes is not None))
    unsent = (isinstance(cause, (analysis_docs.NotEntitled, analysis_docs.SignInBusy))
              or getattr(cause, "unsent", False) or (isinstance(cause, auth.AuthError) and cause.revoked))
    return first and (e.code == "not_sharer" or unsent)


def _ask_again(db: DB, asked: Row, at: float) -> None:
    """Put an accepted request back to ``open``, its note kept, if attempt ``at`` is still the latest, and
    let the work it held go on. While another attempt is in flight it stays ``accepting``."""
    try:
        with plan_docs.revision_guard(db, asked["plan_id"], withdrawing=True), db.tx() as c:
            back = c.execute("UPDATE plan_revision_requests SET state=?, changed_at=? WHERE id=? AND state=?"
                             " AND draft_rev IS NULL AND changed_at=?",
                             (OPEN, time.time(), asked["id"], ACCEPTING, at)).rowcount
    except ServiceError:        # plan_busy: the next pass learns it again
        return
    if back:
        plans._dispatch_approved_tasks(db, asked["plan_root"])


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
    here: the comments were pulled before the text was sent (as plans._check_with_library). Nor is a
    document deleted there: the plan becomes a personal doc (shared_docs.release_deleted), as when it
    is deleted from here, and is revised with the note kept."""
    from brindle.pro import analysis_docs, shared_docs

    share = shared_docs.link(db, plan_id)
    if share is None or share["doc_id"] is None:
        return
    try:
        shared_docs.sync(db, plan_id)
    except Exception as e:  # noqa: BLE001 - only looked at: anything else is raised again
        if isinstance(e, analysis_docs.Refused) and (e.status, e.code) == (404, "not_found"):
            shared_docs.release_deleted(db, [share["doc_id"]])
        elif not getattr(e, "refused_text", False):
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
    """The daemon's pass: finish each ``accepting`` request that still counts, opening its draft first if it
    isn't open yet, and expire those that no longer count. One on a plan closed with its session waits for it
    to reopen. One failure is logged and left for the next pass. Returns how many it finished."""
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
            waiting = _counting(db.conn, "r.id=? AND r.state=? AND r.draft_rev IS NULL", row["id"], ACCEPTING)
            if waiting is not None:
                plans.require_kept_owner(db, row["plan_id"])
                _open_draft(db, waiting, answered=False)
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
